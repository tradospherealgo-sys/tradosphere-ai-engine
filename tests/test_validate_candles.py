"""Tests for scripts/validate_candles.py (Task 26B-H / Finding 2).

Covers the exact classes of discrepancy the Finding-2 spec called out:
  * gap-event count distinct from missing-candle count,
  * 4h boundary (single-event gap of >1 bar duration),
  * cross-symbol gap classification into
    ``suspected_exchange_wide`` vs ``symbol_specific``,
  * parquet round-trip under the project's declared dependencies.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_candles.py"
_spec = importlib.util.spec_from_file_location("validate_candles", _SCRIPT)
assert _spec and _spec.loader
validate = importlib.util.module_from_spec(_spec)
sys.modules["validate_candles"] = validate
_spec.loader.exec_module(validate)


def _write_parquet(path: Path, times: list[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        {
            "time": times,
            "open": [100.0] * len(times),
            "high": [101.0] * len(times),
            "low": [99.0] * len(times),
            "close": [100.0] * len(times),
            "volume": [1.0] * len(times),
        }
    )
    df.to_parquet(path, index=False)


# ---------------------------------------------------------------------------
# group_runs
# ---------------------------------------------------------------------------


def test_group_runs_isolated_missing_bars_become_single_bar_events():
    """One missing timestamp = one gap event with duration == step."""
    assert validate.group_runs([1000], step=300) == [[1000]]


def test_group_runs_consecutive_missing_bars_collapse_into_one_event():
    """Three consecutive missing bars = one gap event with
    missing_bar_count == 3 and duration == 3 * step."""
    assert validate.group_runs([1000, 1300, 1600], step=300) == [[1000, 1300, 1600]]


def test_group_runs_two_separate_events():
    """Non-contiguous missing bars = two events."""
    assert validate.group_runs([1000, 2000, 2300], step=300) == [[1000], [2000, 2300]]


# ---------------------------------------------------------------------------
# reconcile_one — manifest math
# ---------------------------------------------------------------------------


def test_reconcile_one_detects_single_missing_bar_as_one_event(tmp_path):
    """4h-style case: 1 missing bar must be reported as 1 gap event."""
    step = 14400
    first = 1_700_000_000
    # Build an aligned grid of 5 bars but drop the middle one.
    times = [first, first + step, first + 3 * step, first + 4 * step]
    path = tmp_path / "BTCUSD" / "4h.parquet"
    _write_parquet(path, times)
    rec = validate.reconcile_one(path, "BTCUSD", "4h", step)
    assert rec.row_count == 4
    assert rec.expected_rows == 5
    assert rec.missing_count == 1
    assert rec.gap_event_count == 1
    assert rec.gap_events[0].missing_bar_count == 1
    assert rec.gap_events[0].duration_seconds == step
    assert rec.sorted_chronologically is True
    assert rec.duplicates == 0
    assert rec.out_of_order == 0
    assert rec.invalid_ohlc == 0


def test_reconcile_one_multi_bar_gap_is_one_event(tmp_path):
    """Three consecutive missing bars = one event with missing_bar_count=3."""
    step = 300
    first = 1_700_000_000
    times = [first, first + 4 * step, first + 5 * step]
    path = tmp_path / "BTCUSD" / "5m.parquet"
    _write_parquet(path, times)
    rec = validate.reconcile_one(path, "BTCUSD", "5m", step)
    assert rec.missing_count == 3
    assert rec.gap_event_count == 1
    assert rec.gap_events[0].missing_bar_count == 3


# ---------------------------------------------------------------------------
# classify_gaps — cross-symbol intersection
# ---------------------------------------------------------------------------


def test_classify_gaps_shared_timestamp_is_suspected_exchange_wide(tmp_path):
    step = 300
    first = 1_700_000_000
    times = [first, first + 2 * step, first + 3 * step]  # missing: first+step
    for sym in ("BTCUSD", "ETHUSD", "XRPUSD"):
        _write_parquet(tmp_path / sym / "5m.parquet", times)
    entries = [
        validate.reconcile_one(tmp_path / sym / "5m.parquet", sym, "5m", step)
        for sym in ("BTCUSD", "ETHUSD", "XRPUSD")
    ]
    validate.classify_gaps(entries)
    for e in entries:
        assert e.gap_events[0].classification == "suspected_exchange_wide"
        # Explicit evidence — not a bare "scheduled maintenance" claim.
        assert "no public maintenance-announcement endpoint" in e.gap_events[0].evidence


def test_classify_gaps_unique_timestamp_is_symbol_specific(tmp_path):
    step = 300
    first = 1_700_000_000
    btc_times = [first, first + 2 * step, first + 3 * step]  # missing: first+step
    eth_times = [first, first + step, first + 2 * step, first + 3 * step]  # no gap
    xrp_times = [first, first + step, first + 2 * step, first + 3 * step]
    _write_parquet(tmp_path / "BTCUSD" / "5m.parquet", btc_times)
    _write_parquet(tmp_path / "ETHUSD" / "5m.parquet", eth_times)
    _write_parquet(tmp_path / "XRPUSD" / "5m.parquet", xrp_times)
    entries = [
        validate.reconcile_one(tmp_path / sym / "5m.parquet", sym, "5m", step)
        for sym in ("BTCUSD", "ETHUSD", "XRPUSD")
    ]
    validate.classify_gaps(entries)
    btc = next(e for e in entries if e.symbol == "BTCUSD")
    assert btc.gap_events[0].classification == "symbol_specific"
    # ETH & XRP had no gaps at all → zero events
    for s in ("ETHUSD", "XRPUSD"):
        e = next(e for e in entries if e.symbol == s)
        assert e.gap_event_count == 0


# ---------------------------------------------------------------------------
# Parquet round-trip under the declared project dependencies
# ---------------------------------------------------------------------------


def test_parquet_round_trip(tmp_path):
    """End-to-end sanity: pandas + pyarrow write, pandas + pyarrow read,
    row contents identical."""
    path = tmp_path / "rt.parquet"
    df = pd.DataFrame(
        {
            "time": [1, 2, 3],
            "open": [10.0, 11.0, 12.0],
            "high": [10.5, 11.5, 12.5],
            "low": [9.5, 10.5, 11.5],
            "close": [10.2, 11.2, 12.2],
            "volume": [1.0, 2.0, 3.0],
        }
    )
    df.to_parquet(path, index=False)
    back = pd.read_parquet(path)
    assert list(back["time"]) == [1, 2, 3]
    assert list(back["close"]) == [10.2, 11.2, 12.2]


# ---------------------------------------------------------------------------
# sha256_file determinism
# ---------------------------------------------------------------------------


def test_sha256_is_deterministic_for_identical_bytes(tmp_path):
    a = tmp_path / "a.bin"
    b = tmp_path / "b.bin"
    a.write_bytes(b"\x00\x01\x02hello")
    b.write_bytes(b"\x00\x01\x02hello")
    assert validate.sha256_file(a) == validate.sha256_file(b)
