from datetime import datetime, timezone

import pytest

from app.exchange.schemas import RawCandle
from app.market_data.normalizer import (
    DuplicateCandleError,
    FutureCandleError,
    MalformedCandleError,
    MissingCandlesError,
    normalize_rest_candles,
)


def _candle(
    ts: int,
    o: float = 1.0,
    h: float = 1.2,
    l: float = 0.9,
    c: float = 1.1,
    v: float = 100.0,
) -> dict:
    return {"time": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


def test_normalizes_ordering_to_oldest_first_and_utc_timestamps() -> None:
    raw = [
        RawCandle.model_validate(
            _candle(1797343200, o=0.7561, h=0.7566, l=0.7553, c=0.7563, v=3246.0)
        ),
        _candle(1797342900, o=0.7560, h=0.7565, l=0.7556, c=0.7565, v=8098.0),
        _candle(1797342600, o=0.7544, h=0.7554, l=0.7537, c=0.7552, v=26785.0),
    ]
    as_of = datetime.fromtimestamp(1797343281, tz=timezone.utc)

    series = normalize_rest_candles(
        raw, symbol="XRPUSD", resolution="5m", as_of=as_of
    )

    assert [int(c.timestamp.timestamp()) for c in series.candles] == [
        1797342600,
        1797342900,
        1797343200,
    ]
    assert all(c.timestamp.tzinfo == timezone.utc for c in series.candles)
    assert all(c.close_time.tzinfo == timezone.utc for c in series.candles)
    assert series.missing_timestamps == []

    assert [c.is_complete for c in series.candles] == [True, True, False]
    assert len(series.completed_candles) == 2
    assert len(series.incomplete_candles) == 1
    assert series.future_candles == []
    assert series.incomplete_candle is not None
    assert int(series.incomplete_candle.timestamp.timestamp()) == 1797343200


@pytest.mark.parametrize(
    ("resolution", "step"),
    [("5m", 300), ("15m", 900), ("1h", 3600), ("4h", 14400)],
)
def test_supports_all_required_resolutions(resolution: str, step: int) -> None:
    base = 1797336000
    assert base % step == 0
    raw = [_candle(base + step), _candle(base)]
    series = normalize_rest_candles(
        raw,
        symbol="BTCUSD",
        resolution=resolution,  # type: ignore[arg-type]
        as_of=base + (step * 2),
    )
    assert [int(c.timestamp.timestamp()) for c in series.candles] == [base, base + step]
    assert all(c.is_complete for c in series.candles)


def test_accepts_legitimate_flat_zero_volume_candles() -> None:
    raw = [
        _candle(1797342600, o=1.25, h=1.25, l=1.25, c=1.25, v=0.0),
        _candle(1797342900, o=1.25, h=1.26, l=1.24, c=1.26, v=50.0),
    ]
    series = normalize_rest_candles(
        raw,
        symbol="ILLIQUID-PERP",
        resolution="5m",
        as_of=1797343200,
        expected_start=1797342600,
        expected_end=1797342900,
    )
    assert len(series.candles) == 2
    assert series.candles[0].volume == 0.0
    assert series.missing_timestamps == []


def test_detects_leading_internal_trailing_and_empty_window_gaps() -> None:
    raw = [
        _candle(1797342300),
        _candle(1797342900),
    ]
    series = normalize_rest_candles(
        raw,
        symbol="XRPUSD",
        resolution="5m",
        as_of=1797343500,
        expected_start=1797342000,
        expected_end=1797343200,
    )
    assert [int(ts.timestamp()) for ts in series.missing_timestamps] == [
        1797342000,  # leading
        1797342600,  # internal
        1797343200,  # trailing
    ]

    empty_no_window = normalize_rest_candles([], symbol="XRPUSD", resolution="5m")
    assert empty_no_window.candles == []
    assert empty_no_window.missing_timestamps == []

    empty_with_window = normalize_rest_candles(
        [],
        symbol="XRPUSD",
        resolution="5m",
        expected_start=1797342000,
        expected_end=1797342600,
    )
    assert [int(ts.timestamp()) for ts in empty_with_window.missing_timestamps] == [
        1797342000,
        1797342300,
        1797342600,
    ]

    with pytest.raises(MissingCandlesError):
        normalize_rest_candles(
            [],
            symbol="XRPUSD",
            resolution="5m",
            expected_start=1797342000,
            expected_end=1797342300,
            raise_on_missing=True,
        )


def test_future_dated_candles_rejected_by_default_and_exposed_when_allowed() -> None:
    raw = [
        _candle(1797342600),  # complete
        _candle(1797342900),  # incomplete (open <= as_of < close)
        _candle(1797343200),  # future (open > as_of)
    ]
    as_of = 1797343000

    with pytest.raises(FutureCandleError, match="in the future"):
        normalize_rest_candles(raw, symbol="XRPUSD", resolution="5m", as_of=as_of)

    series = normalize_rest_candles(
        raw,
        symbol="XRPUSD",
        resolution="5m",
        as_of=as_of,
        allow_future_candles=True,
    )
    assert len(series.completed_candles) == 1
    assert len(series.incomplete_candles) == 1
    assert len(series.future_candles) == 1
    assert int(series.future_candles[0].timestamp.timestamp()) == 1797343200
    assert series.future_candles[0].is_future is True
    assert series.future_candles[0].is_complete is False


def test_rejects_millisecond_microsecond_and_overflow_timestamps() -> None:
    ms_candle = _candle(1797343200000)
    us_candle = _candle(1797343200000000)
    far_future_candle = _candle(5_000_000_000)

    with pytest.raises(MalformedCandleError, match="milliseconds"):
        normalize_rest_candles([ms_candle], symbol="XRPUSD", resolution="5m")

    with pytest.raises(MalformedCandleError, match="microseconds"):
        normalize_rest_candles([us_candle], symbol="XRPUSD", resolution="5m")

    with pytest.raises(MalformedCandleError, match="exceeds maximum"):
        normalize_rest_candles([far_future_candle], symbol="XRPUSD", resolution="5m")


def test_rejects_duplicate_candles() -> None:
    raw = [_candle(1797342900), _candle(1797342900)]
    with pytest.raises(DuplicateCandleError, match="Duplicate candle timestamp"):
        normalize_rest_candles(raw, symbol="XRPUSD", resolution="5m")


@pytest.mark.parametrize(
    "bad_candle",
    [
        {"time": 1797342900, "open": 1.0, "high": 0.8, "low": 0.9, "close": 1.0, "volume": 10.0},
        {"time": 1797342900, "open": 1.0, "high": 1.2, "low": 1.1, "close": 1.15, "volume": 10.0},
        {"time": 1797342900, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": -1.0},
        {"time": 1797342900, "open": 0.0, "high": 1.2, "low": 0.0, "close": 1.1, "volume": 10.0},
        {"time": 1797342901, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10.0},
        {"time": 1797342900, "open": "1.0", "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10.0},
        {"time": True, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10.0},
        {"time": 1797342900, "open": float("nan"), "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10.0},
        {"time": 1797342900, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1},
    ],
)
def test_rejects_malformed_candles_without_silent_coercion(bad_candle: dict) -> None:
    with pytest.raises(MalformedCandleError):
        normalize_rest_candles([bad_candle], symbol="XRPUSD", resolution="5m")
