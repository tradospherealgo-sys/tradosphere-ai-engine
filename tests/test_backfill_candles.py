"""Tests for the historical candle backfill script (Task 26B)."""

from __future__ import annotations

import asyncio
import importlib.util
from dataclasses import dataclass
from pathlib import Path

import pytest

# The script lives outside `app/`, so import it via spec.
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_candles.py"
_spec = importlib.util.spec_from_file_location("backfill_candles", _SCRIPT)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
import sys as _sys
_sys.modules["backfill_candles"] = backfill
_spec.loader.exec_module(backfill)

from app.exchange.schemas import RawCandle  # noqa: E402


def mk(t: int, o: float = 100, h: float = 101, l: float = 99, c: float = 100, v: float = 1.0) -> RawCandle:
    return RawCandle(time=t, open=o, high=h, low=l, close=c, volume=v)


# ---------------------------------------------------------------------------
# validate_candles
# ---------------------------------------------------------------------------


def test_validate_drops_duplicates_and_sorts():
    raw = [mk(300), mk(100), mk(200), mk(100)]
    out, dup, bad = backfill.validate_candles(raw)
    assert [c.time for c in out] == [100, 200, 300]
    assert dup == 1
    assert bad == 0


def test_validate_drops_invalid_ohlc_from_raw_dicts():
    """Belt-and-suspenders: construct RawCandles via model_construct()
    (skipping validators) and ensure the backfill validator catches
    OHLC-invariant violations the exchange schema cannot."""
    bad1 = RawCandle.model_construct(time=100, open=100, high=99, low=99, close=100, volume=1)  # h<o
    bad2 = RawCandle.model_construct(time=200, open=100, high=101, low=99, close=100, volume=-1)  # v<0
    good = RawCandle(time=300, open=100, high=101, low=99, close=100, volume=1)
    out, dup, bad = backfill.validate_candles([bad1, bad2, good])
    assert [c.time for c in out] == [300]
    assert bad == 2
    assert dup == 0


def test_find_gaps_identifies_missing_intervals():
    times = [100, 200, 300, 500, 600]
    gaps = backfill.find_gaps(times, step=100)
    assert gaps == [(300, 500)]


def test_find_gaps_contiguous_has_none():
    assert backfill.find_gaps([100, 200, 300], step=100) == []


# ---------------------------------------------------------------------------
# fetch_range — pagination with a fake client
# ---------------------------------------------------------------------------


@dataclass
class _FakeClient:
    """Captures calls and returns deterministic candle pages."""

    step: int
    fail_first: int = 0
    calls: list[tuple[int, int]] = None  # type: ignore[assignment]

    def __post_init__(self):
        self.calls = []

    async def get_historical_candles(self, *, symbol, resolution, start, end):
        self.calls.append((start, end))
        if self.fail_first > 0:
            self.fail_first -= 1
            from app.exchange.delta_rest import DeltaTransportError
            raise DeltaTransportError("transient")
        out = []
        t = start
        while t <= end:
            out.append(mk(t))
            t += self.step
        return out


BASE_TS = 1_700_000_000  # positive unix seconds — RawCandle requires > 0


@pytest.mark.asyncio
async def test_fetch_range_paginates_and_covers_window(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 5)
    step = 60
    client = _FakeClient(step=step)
    out = await backfill.fetch_range(
        client, symbol="X", resolution="1m",
        start=BASE_TS, end=BASE_TS + step * 9,
    )
    assert [c.time for c in out] == [BASE_TS + i * step for i in range(10)]
    assert len(client.calls) >= 2


@pytest.mark.asyncio
async def test_fetch_range_retries_on_transient_error(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 100)
    async def _nosleep(_):
        return None
    monkeypatch.setattr(backfill.asyncio, "sleep", _nosleep)
    client = _FakeClient(step=60, fail_first=2)
    out = await backfill.fetch_range(
        client, symbol="X", resolution="1m",
        start=BASE_TS, end=BASE_TS + 120,
    )
    assert len(out) == 3
    assert len(client.calls) == 3


# ---------------------------------------------------------------------------
# run_one — atomic write + resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_one_writes_file_and_resumes(monkeypatch, tmp_path):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 1000)
    async def _nosleep(_):
        return None
    monkeypatch.setattr(backfill.asyncio, "sleep", _nosleep)

    fmt, pd = backfill._import_storage()
    if pd is None:
        pytest.skip("pandas not installed")

    step = backfill.RESOLUTION_SECONDS["5m"]
    now = (int(__import__("time").time()) // step) * step
    start = now - step * 10
    end = now - step  # last fully closed bar

    client = _FakeClient(step=step)
    data_root = tmp_path / "candles"
    entry = await backfill.run_one(
        client, symbol="BTCUSD", resolution="5m",
        start=start, end=end, data_root=data_root, fmt=fmt, pd=pd,
    )
    assert entry.status in ("ok", "partial")
    assert entry.row_count >= 1
    path = Path(entry.path)
    assert path.exists()
    size_before = path.stat().st_size

    # Second run: cursor should start past last existing time; the fake
    # client returns rows >= start, so this should be a no-op re-call that
    # either finds no new bars or merges them without corruption.
    client2 = _FakeClient(step=step)
    entry2 = await backfill.run_one(
        client2, symbol="BTCUSD", resolution="5m",
        start=start, end=end, data_root=data_root, fmt=fmt, pd=pd,
    )
    # No duplicate rows: row count must not exceed the window.
    expected = (end - start) // step + 1
    assert entry2.row_count <= expected
    assert path.exists()  # file still there, not clobbered


@pytest.mark.asyncio
async def test_run_one_reports_failed_on_empty_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 1000)

    class _EmptyClient:
        async def get_historical_candles(self, **_):
            return []

    fmt, pd = backfill._import_storage()
    if pd is None:
        pytest.skip("pandas not installed")
    entry = await backfill.run_one(
        _EmptyClient(), symbol="X", resolution="5m",
        start=0, end=300 * 10, data_root=tmp_path, fmt=fmt, pd=pd,
    )
    assert entry.status == "failed"
    assert entry.error == "no_valid_candles_returned"


# ---------------------------------------------------------------------------
# Atomic write: tmp file is removed on success, original preserved on failure
# ---------------------------------------------------------------------------


def test_write_rows_is_atomic_and_deterministic(tmp_path):
    fmt, pd = backfill._import_storage()
    if pd is None:
        pytest.skip("pandas not installed")
    path = tmp_path / "out" / f"5m.{ 'parquet' if fmt == 'parquet' else 'csv.gz' }"
    rows = [mk(300), mk(100), mk(200)]
    size = backfill.write_rows(path, rows, fmt, pd)
    assert size > 0
    assert path.exists()
    # Tmp marker must not linger.
    assert not path.with_suffix(path.suffix + ".tmp").exists()

    # Re-read and confirm chronological order.
    df = pd.read_parquet(path) if fmt == "parquet" else pd.read_csv(path)
    assert list(df["time"]) == [100, 200, 300]


# ---------------------------------------------------------------------------
# Task 26B-HF — pagination boundary regression tests
# ---------------------------------------------------------------------------


async def _legacy_fetch_range(client, *, symbol: str, resolution: str, start: int, end: int):
    """Verbatim pre-fix pagination logic used to prove regressions catch the bug."""
    step = backfill.RESOLUTION_SECONDS[resolution]
    chunk_span = step * backfill.MAX_ROWS_PER_PAGE
    out = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + chunk_span - step)
        batch = await client.get_historical_candles(
            symbol=symbol, resolution=resolution, start=cursor, end=chunk_end
        )
        out.extend(batch)
        if not batch:
            cursor = chunk_end + step
            continue
        got_max = max(c.time for c in batch)
        cursor = max(cursor + chunk_span, got_max + step)
    return out


class _GridDeltaClient:
    """Simulates Delta Exchange India's candle endpoint over a fixed bar grid.

    Supports descending return order, inclusive or exclusive ``end``,
    optional server-side row caps (truncation), missing bars, and injected
    duplicates/overlaps.
    """

    def __init__(
        self,
        bar_times: list[int],
        *,
        descending: bool = True,
        exclusive_end: bool = False,
        server_cap: int | None = None,
        duplicate_first: bool = False,
        extra_overlap_bar: int | None = None,
    ):
        self.bar_times = sorted(bar_times)
        self.descending = descending
        self.exclusive_end = exclusive_end
        self.server_cap = server_cap
        self.duplicate_first = duplicate_first
        self.extra_overlap_bar = extra_overlap_bar
        self.calls: list[tuple[int, int]] = []

    async def get_historical_candles(self, *, symbol, resolution, start, end):
        self.calls.append((start, end))
        if self.exclusive_end:
            rows = [t for t in self.bar_times if start <= t < end]
        else:
            rows = [t for t in self.bar_times if start <= t <= end]
        if self.server_cap is not None and len(rows) > self.server_cap:
            rows = rows[: self.server_cap]
        if self.extra_overlap_bar is not None and self.extra_overlap_bar not in rows:
            if start <= self.extra_overlap_bar <= end:
                rows.append(self.extra_overlap_bar)
        if self.descending:
            rows = list(reversed(rows))
        candles = [mk(t) for t in rows]
        if self.duplicate_first and candles:
            candles.append(candles[0])
        return candles


@pytest.mark.asyncio
async def test_legacy_reproduces_1800_bar_unaligned_gap_and_fix_eliminates_it(monkeypatch):
    """Exact reproduction of the BTCUSD 5m defect: unaligned start=1766141169
    with MAX_ROWS_PER_PAGE=1800 dropped bar 1766681100 on every page boundary."""
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 1800)
    step = 300
    first_bar = 1766141400
    expected = [first_bar + i * step for i in range(3700)]
    start = 1766141169  # original unaligned start (+69s past 1766141100)
    end = expected[-1] + 123

    legacy_client = _GridDeltaClient(expected, descending=True)
    legacy_out = await _legacy_fetch_range(
        legacy_client, symbol="BTCUSD", resolution="5m", start=start, end=end
    )
    legacy_times = {c.time for c in legacy_out}
    assert 1766681100 not in legacy_times
    assert 1766681100 + 1800 * step not in legacy_times
    assert len(expected) - len(legacy_times) == 2

    fixed_client = _GridDeltaClient(expected, descending=True)
    fixed_out = await backfill.fetch_range(
        fixed_client, symbol="BTCUSD", resolution="5m", start=start, end=end
    )
    assert [c.time for c in fixed_out] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("n_bars", [1799, 1800, 1801, 3600, 3601])
@pytest.mark.parametrize("start_offset", [0, 69])
async def test_fetch_range_boundary_counts_1799_1800_1801_multipage(
    monkeypatch, n_bars, start_offset
):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 1800)
    step = 300
    first_bar = 1766141400
    expected = [first_bar + i * step for i in range(n_bars)]
    start = first_bar - start_offset
    end = expected[-1]
    client = _GridDeltaClient(expected, descending=True)
    out = await backfill.fetch_range(
        client, symbol="BTCUSD", resolution="5m", start=start, end=end
    )
    assert [c.time for c in out] == expected


@pytest.mark.asyncio
async def test_fetch_range_handles_exclusive_end_and_partial_truncated_pages(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 10)
    step = 300
    expected = [1766141400 + i * step for i in range(37)]

    # Exclusive end server (also fails under legacy!). Caller asks up to
    # expected[-1] + step because the server excludes `end` itself.
    c_legacy = _GridDeltaClient(expected, exclusive_end=True)
    legacy_out = await _legacy_fetch_range(
        c_legacy, symbol="X", resolution="5m", start=expected[0], end=expected[-1] + step
    )
    assert len({c.time for c in legacy_out}) < len(expected)

    c_excl = _GridDeltaClient(expected, exclusive_end=True)
    out_excl = await backfill.fetch_range(
        c_excl, symbol="X", resolution="5m", start=expected[0], end=expected[-1] + step
    )
    assert [c.time for c in out_excl] == expected

    # Server silently caps each response at 4 bars (< MAX_ROWS_PER_PAGE=10).
    c_cap = _GridDeltaClient(expected, server_cap=4)
    out_cap = await backfill.fetch_range(
        c_cap, symbol="X", resolution="5m", start=expected[0], end=expected[-1]
    )
    assert [c.time for c in out_cap] == expected


@pytest.mark.asyncio
async def test_fetch_range_dedupes_overlapping_and_duplicate_candles(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 5)
    step = 300
    expected = [1766141400 + i * step for i in range(15)]
    client = _GridDeltaClient(expected, duplicate_first=True)
    out = await backfill.fetch_range(
        client, symbol="X", resolution="5m", start=expected[0] - 50, end=expected[-1]
    )
    assert [c.time for c in out] == expected


@pytest.mark.asyncio
async def test_fetch_range_preserves_genuine_boundary_gap_without_skipping_neighbors(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 5)
    step = 300
    all_bars = [1766141400 + i * step for i in range(15)]
    missing = all_bars[4]  # sits on first chunk boundary
    present = [t for t in all_bars if t != missing]
    client = _GridDeltaClient(present)
    out = await backfill.fetch_range(
        client, symbol="X", resolution="5m", start=all_bars[0], end=all_bars[-1]
    )
    assert [c.time for c in out] == present


@pytest.mark.asyncio
async def test_fetch_range_handles_empty_leading_middle_and_trailing_windows(monkeypatch):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 4)
    step = 300
    base = 1766141400
    present = [base + i * step for i in (6, 7, 14, 15)]
    client = _GridDeltaClient(present)
    out = await backfill.fetch_range(
        client, symbol="X", resolution="5m", start=base, end=base + 22 * step
    )
    assert [c.time for c in out] == present

    empty = _GridDeltaClient([])
    assert await backfill.fetch_range(
        empty, symbol="X", resolution="5m", start=base, end=base + 10 * step
    ) == []


@pytest.mark.asyncio
async def test_fetch_range_raises_on_no_progress_out_of_window_response(monkeypatch):
    from app.exchange.delta_rest import DeltaPaginationError

    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 5)

    class _StuckClient:
        async def get_historical_candles(self, **_):
            return [mk(100)]  # always strictly before cursor

    with pytest.raises(DeltaPaginationError, match="outside"):
        await backfill.fetch_range(
            _StuckClient(), symbol="X", resolution="5m", start=1766141400, end=1766141400 + 3000
        )


@pytest.mark.asyncio
async def test_fetch_range_retries_rate_limit(monkeypatch):
    from app.exchange.delta_rest import DeltaRateLimitError

    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 10)

    async def _nosleep(_):
        return None

    monkeypatch.setattr(backfill.asyncio, "sleep", _nosleep)
    calls = 0

    class _RateLimitedClient:
        async def get_historical_candles(self, *, start, end, **_):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise DeltaRateLimitError("429")
            return [mk(start)]

    out = await backfill.fetch_range(
        _RateLimitedClient(), symbol="X", resolution="5m", start=1766141400, end=1766141400
    )
    assert [c.time for c in out] == [1766141400]
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", list(backfill.RESOLUTION_SECONDS.keys()))
async def test_fetch_range_all_supported_timeframes_unaligned(monkeypatch, resolution):
    monkeypatch.setattr(backfill, "MAX_ROWS_PER_PAGE", 5)
    step = backfill.RESOLUTION_SECONDS[resolution]
    first = (1766141400 // step) * step
    expected = [first + i * step for i in range(13)]
    # Deliberately unaligned start (+17s past previous bar open)
    client = _GridDeltaClient(expected, descending=True)
    out = await backfill.fetch_range(
        client, symbol="BTCUSD", resolution=resolution, start=first - step + 17, end=expected[-1]
    )
    assert [c.time for c in out] == expected


@pytest.mark.asyncio
async def test_fetch_range_validates_bounds_and_resolution():
    client = _GridDeltaClient([])
    with pytest.raises(ValueError, match="unsupported resolution"):
        await backfill.fetch_range(client, symbol="X", resolution="7m", start=100, end=200)
    with pytest.raises(ValueError, match="start"):
        await backfill.fetch_range(client, symbol="X", resolution="5m", start=300, end=200)
