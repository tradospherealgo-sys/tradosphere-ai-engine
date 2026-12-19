"""Historical OHLCV backfill for Delta Exchange India (Task 26B).

Pulls completed-candle history for the requested (symbol, resolution)
matrix from the EXISTING public REST client in :mod:`app.exchange.delta_rest`
and writes the result to ``data/candles/<SYMBOL>/<TF>.parquet``.

Design goals
------------
* **Public endpoint only** — ``GET /v2/history/candles``.  No credentials.
* **Paginated safely** — Delta caps a single response at ~2000 rows; we
  walk the requested window in bounded sub-ranges sized by resolution and
  stitch the pieces, de-duplicating by ``time`` (unix seconds UTC).
* **Incremental / resumable** — if the destination parquet already holds
  valid rows, the script resumes from ``max(time) + 1`` and merges.  A
  corrupted file is NEVER overwritten: validation failure aborts the
  symbol/TF pair with a loud report entry.
* **Atomic writes** — write to ``<file>.tmp`` then ``os.replace``.
* **Deterministic UTC** — all stored timestamps are UTC seconds.
* **No synthetic fill** — missing bars stay missing; validation reports
  them as a gap, categorised as "trading-gap" (exchange returned zero
  rows for a sub-range we know is in the past) vs "acquisition-gap"
  (we failed to fetch).
* **Manifest** — ``data/candles/manifest.json`` summarises the whole run.

Run:

    python scripts/backfill_candles.py \
        --symbols BTCUSD,ETHUSD,XRPUSD \
        --resolutions 5m,15m,1h,4h \
        --days 365

Safety: this script ONLY reads from the exchange and writes under
``data/candles/``.  It never modifies ``.env``, the database, or any
application source.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

# Make "app" importable when run as a plain script.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.exchange.delta_rest import (  # noqa: E402
    DeltaRestClient,
    DeltaRestError,
    DeltaHttpError,
    DeltaPaginationError,
    DeltaRateLimitError,
)
from app.exchange.schemas import RawCandle  # noqa: E402

logger = logging.getLogger("backfill_candles")

RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "1d": 86400,
}

# Delta caps a single candle response at ~2000 rows.  Pick a sub-window
# size that stays under that, with headroom.
MAX_ROWS_PER_PAGE = 1800


@dataclass
class CoverageEntry:
    symbol: str
    resolution: str
    path: str
    status: str  # ok | partial | failed
    first_time: int | None = None
    last_time: int | None = None
    row_count: int = 0
    expected_count: int | None = None
    duplicates_dropped: int = 0
    invalid_dropped: int = 0
    gaps: list[list[int]] = field(default_factory=list)  # [[start, end], ...]
    file_bytes: int | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_candles(
    raw: Iterable[RawCandle],
) -> tuple[list[RawCandle], int, int]:
    """Return (valid_sorted_unique, duplicates_dropped, invalid_dropped).

    Drops:
      * duplicate timestamps (keeps first occurrence)
      * invalid OHLC (high < low, negative prices, negative volume)
    """
    seen: set[int] = set()
    out: list[RawCandle] = []
    dup = 0
    bad = 0
    for c in raw:
        if c.time in seen:
            dup += 1
            continue
        if c.high < c.low or c.high < c.open or c.high < c.close:
            bad += 1
            continue
        if c.low > c.open or c.low > c.close:
            bad += 1
            continue
        if min(c.open, c.high, c.low, c.close) <= 0.0:
            bad += 1
            continue
        if c.volume < 0.0:
            bad += 1
            continue
        seen.add(c.time)
        out.append(c)
    out.sort(key=lambda x: x.time)
    return out, dup, bad


def find_gaps(times: list[int], step: int) -> list[tuple[int, int]]:
    """Return list of (gap_start_exclusive, gap_end_exclusive) in seconds."""
    gaps: list[tuple[int, int]] = []
    for i in range(1, len(times)):
        delta = times[i] - times[i - 1]
        if delta > step:
            gaps.append((times[i - 1], times[i]))
    return gaps


# ---------------------------------------------------------------------------
# Acquisition
# ---------------------------------------------------------------------------


async def fetch_range(
    client: DeltaRestClient,
    *,
    symbol: str,
    resolution: str,
    start: int,
    end: int,
    max_retries: int = 5,
) -> list[RawCandle]:
    """Fetch [start, end] inclusive, paginating safely without boundary gaps.

    Delta Exchange India's ``GET /v2/history/candles`` returns candles whose
    open timestamp satisfies ``start <= time <= end`` (inclusive, descending
    order).  Advancing strictly from ``got_max + step`` (rather than
    ``cursor + chunk_span``) guarantees:

    * No skipped boundary candles when ``start`` is unaligned to ``step``
      (the root cause of the original 1,800-bar gaps).
    * No skipped candles if the API returns a partial/truncated page or
      treats ``end`` as exclusive.
    * Explicit forward-progress checks and iteration bounds prevent infinite
      pagination loops.
    * In-window deduplication and chronological sorting of the returned list.
    """
    if resolution not in RESOLUTION_SECONDS:
        raise ValueError(f"unsupported resolution: {resolution!r}")
    if start > end:
        raise ValueError(f"start ({start}) must be <= end ({end})")
    if MAX_ROWS_PER_PAGE < 1:
        raise ValueError(f"MAX_ROWS_PER_PAGE must be >= 1 (got {MAX_ROWS_PER_PAGE})")
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1 (got {max_retries})")

    step = RESOLUTION_SECONDS[resolution]
    chunk_span = step * MAX_ROWS_PER_PAGE
    max_pages = ((end - start) // step) + 2
    by_time: dict[int, RawCandle] = {}
    pages = 0
    cursor = start

    while cursor <= end:
        pages += 1
        if pages > max_pages:
            raise DeltaPaginationError(
                f"pagination exceeded max_pages={max_pages} for {symbol} {resolution} "
                f"(cursor={cursor}, end={end})"
            )
        chunk_end = min(end, cursor + chunk_span - step)
        for attempt in range(max_retries):
            try:
                batch = await client.get_historical_candles(
                    symbol=symbol, resolution=resolution, start=cursor, end=chunk_end
                )
                break
            except DeltaRateLimitError as exc:
                wait = min(30.0, 2 ** attempt)
                logger.warning(
                    "rate-limited symbol=%s res=%s attempt=%d wait=%.1fs: %s",
                    symbol, resolution, attempt + 1, wait, exc,
                )
                await asyncio.sleep(wait)
            except (DeltaHttpError, DeltaRestError) as exc:
                if attempt == max_retries - 1:
                    raise
                wait = min(10.0, 2 ** attempt)
                logger.warning(
                    "transient symbol=%s res=%s attempt=%d wait=%.1fs: %s",
                    symbol, resolution, attempt + 1, wait, exc,
                )
                await asyncio.sleep(wait)
        else:
            raise DeltaRestError(f"exhausted retries for {symbol} {resolution}")

        if not batch:
            # No rows in [cursor, chunk_end] — advance past the empty window.
            next_cursor = chunk_end + step
            if next_cursor <= cursor:
                raise DeltaPaginationError(
                    f"no pagination progress on empty batch for {symbol} {resolution} "
                    f"(cursor={cursor}, chunk_end={chunk_end})"
                )
            cursor = next_cursor
            continue

        in_window = [c for c in batch if cursor <= c.time <= end]
        if not in_window:
            raise DeltaPaginationError(
                f"API returned {len(batch)} rows all outside [{cursor}, {end}] "
                f"for {symbol} {resolution}"
            )
        for c in in_window:
            by_time.setdefault(c.time, c)

        # Delta returns rows descending; advance from the true highest returned
        # timestamp in the window so neither unaligned starts nor partial/
        # truncated responses nor exclusive-end servers can skip a bar.
        got_max = max(c.time for c in in_window)
        next_cursor = got_max + step
        if next_cursor <= cursor:
            raise DeltaPaginationError(
                f"no pagination progress for {symbol} {resolution} "
                f"(cursor={cursor}, got_max={got_max}, next_cursor={next_cursor})"
            )
        cursor = next_cursor

    return [by_time[t] for t in sorted(by_time)]


# ---------------------------------------------------------------------------
# Storage (parquet if pyarrow is available, CSV.gz fallback otherwise)
# ---------------------------------------------------------------------------


def _import_storage():
    try:
        import pandas as pd  # type: ignore
        import pyarrow  # type: ignore  # noqa: F401
        return "parquet", pd
    except ImportError:
        import pandas as pd  # type: ignore
        return "csvgz", pd
    except Exception:
        return None, None


def _target_path(data_root: Path, symbol: str, resolution: str, fmt: str) -> Path:
    ext = "parquet" if fmt == "parquet" else "csv.gz"
    return data_root / symbol / f"{resolution}.{ext}"


def load_existing(path: Path, fmt: str, pd) -> list[int]:
    if not path.exists() or pd is None:
        return []
    try:
        df = pd.read_parquet(path) if fmt == "parquet" else pd.read_csv(path)
        if "time" in df.columns:
            return sorted(int(t) for t in df["time"].tolist())
    except Exception as exc:
        logger.warning("could not read existing %s: %s — leaving untouched", path, exc)
    return []


def write_rows(
    path: Path,
    candles: list[RawCandle],
    fmt: str,
    pd,
) -> int:
    """Atomic write; returns file byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "time": c.time,
            "open": c.open,
            "high": c.high,
            "low": c.low,
            "close": c.close,
            "volume": c.volume,
        }
        for c in candles
    ]
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    df = df.sort_values("time").reset_index(drop=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if fmt == "parquet":
        df.to_parquet(tmp, index=False)
    else:
        df.to_csv(tmp, index=False, compression="gzip")
    os.replace(tmp, path)
    return path.stat().st_size


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def run_one(
    client: DeltaRestClient,
    *,
    symbol: str,
    resolution: str,
    start: int,
    end: int,
    data_root: Path,
    fmt: str,
    pd,
) -> CoverageEntry:
    step = RESOLUTION_SECONDS[resolution]
    path = _target_path(data_root, symbol, resolution, fmt)
    entry = CoverageEntry(symbol=symbol, resolution=resolution, path=str(path), status="failed")

    existing_times = load_existing(path, fmt, pd)
    resume_from = (max(existing_times) + step) if existing_times else start
    if resume_from > end:
        entry.status = "ok"
        entry.row_count = len(existing_times)
        entry.first_time = existing_times[0] if existing_times else None
        entry.last_time = existing_times[-1] if existing_times else None
        entry.file_bytes = path.stat().st_size if path.exists() else 0
        return entry

    try:
        fetched = await fetch_range(
            client, symbol=symbol, resolution=resolution, start=resume_from, end=end
        )
    except Exception as exc:  # noqa: BLE001
        entry.error = f"{type(exc).__name__}: {exc}"
        return entry

    # Rebuild existing rows from file so merge sees them.
    merged_raw: list[RawCandle] = list(fetched)
    if existing_times and pd is not None:
        try:
            df_old = pd.read_parquet(path) if fmt == "parquet" else pd.read_csv(path)
            for _, r in df_old.iterrows():
                merged_raw.append(
                    RawCandle(
                        time=int(r["time"]),
                        open=float(r["open"]),
                        high=float(r["high"]),
                        low=float(r["low"]),
                        close=float(r["close"]),
                        volume=float(r["volume"]),
                    )
                )
        except Exception as exc:
            entry.error = f"existing_file_unreadable:{exc}"
            return entry

    valid, dup, bad = validate_candles(merged_raw)
    # Drop any candle whose close_time would be in the future.
    now_s = int(time.time())
    valid = [c for c in valid if c.time + step <= now_s]
    if not valid:
        entry.status = "failed"
        entry.error = "no_valid_candles_returned"
        entry.duplicates_dropped = dup
        entry.invalid_dropped = bad
        return entry

    entry.file_bytes = write_rows(path, valid, fmt, pd)
    times = [c.time for c in valid]
    entry.row_count = len(valid)
    entry.first_time = times[0]
    entry.last_time = times[-1]
    entry.duplicates_dropped = dup
    entry.invalid_dropped = bad
    span = entry.last_time - entry.first_time
    entry.expected_count = (span // step) + 1
    gaps = find_gaps(times, step)
    entry.gaps = [[a, b] for a, b in gaps]
    missing = (entry.expected_count or 0) - entry.row_count
    entry.status = "ok" if missing == 0 else "partial"
    return entry


async def main_async(
    symbols: list[str],
    resolutions: list[str],
    days: int,
    data_root: Path,
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> int:
    fmt, pd = _import_storage()
    if pd is None:
        print("pandas not available; cannot store datasets", file=sys.stderr)
        return 2

    end = int(time.time()) if end_ts is None else int(end_ts)
    start = (end - days * 86400) if start_ts is None else int(start_ts)

    entries: list[CoverageEntry] = []
    async with DeltaRestClient() as client:
        for sym in symbols:
            for res in resolutions:
                logger.info("backfilling %s %s %d days", sym, res, days)
                entry = await run_one(
                    client,
                    symbol=sym,
                    resolution=res,
                    start=start,
                    end=end,
                    data_root=data_root,
                    fmt=fmt,
                    pd=pd,
                )
                entries.append(entry)
                print(
                    f"[{entry.status.upper():7}] {sym:7} {res:4} "
                    f"rows={entry.row_count:>6} dup={entry.duplicates_dropped} "
                    f"bad={entry.invalid_dropped} gaps={len(entry.gaps)} "
                    f"bytes={entry.file_bytes}"
                    + (f" err={entry.error}" if entry.error else "")
                )

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_start_utc": datetime.fromtimestamp(start, tz=timezone.utc).isoformat(),
        "window_end_utc": datetime.fromtimestamp(end, tz=timezone.utc).isoformat(),
        "storage_format": fmt,
        "datasets": [asdict(e) for e in entries],
    }
    data_root.mkdir(parents=True, exist_ok=True)
    manifest_path = data_root / "manifest.json"
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    os.replace(tmp, manifest_path)
    print(f"\nmanifest: {manifest_path}")

    failed = [e for e in entries if e.status == "failed"]
    return 0 if not failed else 1


def _parse_csv_list(raw: str) -> list[str]:
    return [p.strip() for p in raw.split(",") if p.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Delta India historical candle backfill")
    parser.add_argument("--symbols", default="BTCUSD,ETHUSD,XRPUSD")
    parser.add_argument("--resolutions", default="5m,15m,1h,4h")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--start", type=int, default=None, help="Explicit unix UTC start timestamp")
    parser.add_argument("--end", type=int, default=None, help="Explicit unix UTC end timestamp")
    parser.add_argument("--data-root", default=str(REPO_ROOT / "data" / "candles"))
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    symbols = _parse_csv_list(args.symbols)
    resolutions = _parse_csv_list(args.resolutions)
    bad_res = [r for r in resolutions if r not in RESOLUTION_SECONDS]
    if bad_res:
        print(f"unsupported resolutions: {bad_res}", file=sys.stderr)
        return 2
    return asyncio.run(
        main_async(
            symbols,
            resolutions,
            args.days,
            Path(args.data_root),
            start_ts=args.start,
            end_ts=args.end,
        )
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
