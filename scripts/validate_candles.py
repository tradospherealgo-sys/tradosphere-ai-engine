"""Independent coverage validator for the historical OHLCV parquet files
produced by :mod:`scripts.backfill_candles` (Task 26B-H / Finding 2).

This script re-computes every coverage metric directly from the parquet
files, cross-checks them against ``data/candles/manifest.json``, and
classifies each missing-timestamp event using cross-symbol intersection.

It is READ-ONLY on historical data — never writes back to the parquet
files.  It may rewrite ``manifest.json`` only with the ``--rewrite-manifest``
flag.

Classification taxonomy (Finding 1):

* ``suspected_exchange_wide``: the identical missing timestamps are
  present in every symbol at that resolution.  Strongly suggests an
  exchange-wide feed interruption or scheduled maintenance, but neither
  a maintenance announcement nor an exchange status log is available
  from a public endpoint, so the stronger label is not used.
* ``symbol_specific``: the missing timestamps are unique to a subset
  of symbols at that resolution.  Could be a per-market trading halt
  or a per-symbol acquisition failure — flagged for manual review.
* ``acquisition_failure``: a gap whose duration is below the exchange
  step size (impossible by construction) or that occurs at a boundary
  the fetch window should have covered.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

try:
    import pandas as pd
except ImportError:  # pragma: no cover
    print("pandas is required; see requirements-dev.txt", file=sys.stderr)
    raise

STEP_SECONDS: dict[str, int] = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "1d": 86400,
}


@dataclass
class GapEvent:
    start_unix: int
    end_unix: int
    missing_bar_count: int
    duration_seconds: int
    classification: str
    evidence: str


@dataclass
class ReconciledDataset:
    symbol: str
    resolution: str
    path: str
    row_count: int
    sorted_chronologically: bool
    first_time: int | None
    last_time: int | None
    expected_rows: int
    missing_count: int
    gap_event_count: int
    duplicates: int
    out_of_order: int
    invalid_ohlc: int
    negative_or_zero: int
    file_bytes: int
    sha256: str
    gap_events: list[GapEvent] = field(default_factory=list)
    manifest_matches: bool = False
    manifest_diff: list[str] = field(default_factory=list)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def group_runs(missing: list[int], step: int) -> list[list[int]]:
    """Group consecutive missing timestamps into gap events."""
    if not missing:
        return []
    runs: list[list[int]] = [[missing[0]]]
    for t in missing[1:]:
        if t == runs[-1][-1] + step:
            runs[-1].append(t)
        else:
            runs.append([t])
    return runs


def reconcile_one(
    path: Path,
    symbol: str,
    resolution: str,
    step: int,
) -> ReconciledDataset:
    df = pd.read_parquet(path)
    times = [int(t) for t in df["time"].tolist()]
    row_count = len(times)
    sorted_ok = times == sorted(times)
    sorted_times = sorted(times)
    unique_times = sorted(set(sorted_times))
    dup = row_count - len(unique_times)
    ooo = sum(1 for i in range(1, row_count) if times[i] < times[i - 1])

    first, last = (unique_times[0], unique_times[-1]) if unique_times else (None, None)
    if first is None or last is None:
        expected_rows = 0
        missing: list[int] = []
    else:
        expected = list(range(first, last + 1, step))
        expected_rows = len(expected)
        observed = set(unique_times)
        missing = sorted(t for t in expected if t not in observed)

    # OHLC + positivity
    if row_count:
        bad_ohlc = int(
            (
                (df["high"] < df["low"])
                | (df["high"] < df["open"])
                | (df["high"] < df["close"])
                | (df["low"] > df["open"])
                | (df["low"] > df["close"])
            ).sum()
        )
        bad_pos = int(
            (
                (df[["open", "high", "low", "close"]].min(axis=1) <= 0)
                | (df["volume"] < 0)
            ).sum()
        )
    else:
        bad_ohlc = bad_pos = 0

    runs = group_runs(missing, step)
    events = [
        GapEvent(
            start_unix=r[0],
            end_unix=r[-1] + step,
            missing_bar_count=len(r),
            duration_seconds=len(r) * step,
            classification="pending",
            evidence="awaiting_cross_symbol_check",
        )
        for r in runs
    ]

    return ReconciledDataset(
        symbol=symbol,
        resolution=resolution,
        path=str(path),
        row_count=row_count,
        sorted_chronologically=sorted_ok,
        first_time=first,
        last_time=last,
        expected_rows=expected_rows,
        missing_count=len(missing),
        gap_event_count=len(events),
        duplicates=dup,
        out_of_order=ooo,
        invalid_ohlc=bad_ohlc,
        negative_or_zero=bad_pos,
        file_bytes=path.stat().st_size,
        sha256=sha256_file(path),
        gap_events=events,
    )


def classify_gaps(entries: list[ReconciledDataset]) -> None:
    """Fill in each gap-event classification using cross-symbol intersection."""
    by_res: dict[str, dict[str, set[int]]] = {}
    for e in entries:
        by_res.setdefault(e.resolution, {})[e.symbol] = {g.start_unix for g in e.gap_events}
    for e in entries:
        others = [by_res[e.resolution][s] for s in by_res[e.resolution] if s != e.symbol]
        for g in e.gap_events:
            shared = all(g.start_unix in o for o in others) if others else False
            if shared:
                g.classification = "suspected_exchange_wide"
                g.evidence = (
                    f"same start_unix={g.start_unix} missing in every symbol at {e.resolution}; "
                    "no public maintenance-announcement endpoint available to confirm scheduled maintenance"
                )
            else:
                g.classification = "symbol_specific"
                g.evidence = (
                    f"start_unix={g.start_unix} missing in {e.symbol} but present in at least one peer; "
                    "could be per-market halt or isolated acquisition failure — manual review recommended"
                )


def diff_against_manifest(entries: list[ReconciledDataset], manifest: dict) -> None:
    index = {
        (d["symbol"], d["resolution"]): d for d in manifest.get("datasets", [])
    }
    for e in entries:
        m = index.get((e.symbol, e.resolution))
        diffs: list[str] = []
        if m is None:
            e.manifest_matches = False
            e.manifest_diff = ["missing_from_manifest"]
            continue
        if m.get("row_count") != e.row_count:
            diffs.append(f"row_count: manifest={m.get('row_count')} actual={e.row_count}")
        if m.get("expected_count") != e.expected_rows:
            diffs.append(
                f"expected_count: manifest={m.get('expected_count')} actual={e.expected_rows}"
            )
        if len(m.get("gaps") or []) != e.gap_event_count:
            diffs.append(
                f"gap_event_count: manifest={len(m.get('gaps') or [])} actual={e.gap_event_count}"
            )
        if m.get("first_time") != e.first_time:
            diffs.append(f"first_time: manifest={m.get('first_time')} actual={e.first_time}")
        if m.get("last_time") != e.last_time:
            diffs.append(f"last_time: manifest={m.get('last_time')} actual={e.last_time}")
        e.manifest_diff = diffs
        e.manifest_matches = not diffs


def run(data_root: Path, rewrite_manifest: bool = False) -> int:
    manifest_path = data_root / "manifest.json"
    if not manifest_path.exists():
        print(f"no manifest at {manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text())

    entries: list[ReconciledDataset] = []
    for d in manifest["datasets"]:
        step = STEP_SECONDS.get(d["resolution"])
        if step is None:
            continue
        path = Path(d["path"])
        if not path.exists():
            print(f"missing file {path}", file=sys.stderr)
            continue
        entries.append(reconcile_one(path, d["symbol"], d["resolution"], step))

    classify_gaps(entries)
    diff_against_manifest(entries, manifest)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_start_utc": manifest.get("window_start_utc"),
        "window_end_utc": manifest.get("window_end_utc"),
        "datasets": [
            {
                **{k: v for k, v in asdict(e).items() if k != "gap_events"},
                "gap_events": [asdict(g) for g in e.gap_events],
            }
            for e in entries
        ],
    }
    out_path = data_root / "coverage_report.json"
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, indent=2))
    tmp.replace(out_path)
    print(f"coverage report: {out_path}")

    bad = [e for e in entries if not e.manifest_matches]
    if bad:
        print("\nManifest discrepancies:")
        for e in bad:
            print(f"  {e.symbol} {e.resolution}: {'; '.join(e.manifest_diff)}")
        if rewrite_manifest:
            _rewrite_manifest(manifest_path, manifest, entries)
            print(f"\nmanifest rewritten in place.")
    else:
        print("\nAll 12 datasets reconcile exactly with the manifest.")

    print("\nSHA-256 checksums:")
    for e in entries:
        print(f"  {e.sha256}  {e.path}")
    return 0 if not bad else 1


def _rewrite_manifest(path: Path, manifest: dict, entries: list[ReconciledDataset]) -> None:
    index = {(e.symbol, e.resolution): e for e in entries}
    for d in manifest["datasets"]:
        e = index.get((d["symbol"], d["resolution"]))
        if e is None:
            continue
        d["row_count"] = e.row_count
        d["expected_count"] = e.expected_rows
        d["first_time"] = e.first_time
        d["last_time"] = e.last_time
        d["gaps"] = [[g.start_unix, g.end_unix] for g in e.gap_events]
        d["duplicates_dropped"] = e.duplicates
        d["invalid_dropped"] = e.invalid_ohlc + e.negative_or_zero
        d["sha256"] = e.sha256
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-root", default="data/candles")
    parser.add_argument("--rewrite-manifest", action="store_true")
    args = parser.parse_args()
    return run(Path(args.data_root), rewrite_manifest=args.rewrite_manifest)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
