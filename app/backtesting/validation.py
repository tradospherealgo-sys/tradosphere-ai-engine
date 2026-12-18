"""Chronological train/test separation, out-of-sample evaluation, and overfitting checks."""

from __future__ import annotations

from datetime import datetime

from app.backtesting.engine import SignalEvaluator, compute_config_hash, run_backtest
from app.backtesting.schemas import (
    BacktestConfig,
    BacktestResult,
    HistoricalDataset,
    OverfittingDiagnostics,
    TrainTestBacktestResult,
    TrainTestSplitInfo,
)
from app.market_data.normalizer import (
    NormalizedCandleSeries,
    RESOLUTION_SECONDS,
    SupportedResolution,
)
from app.strategy.data_quality import coerce_utc_datetime


def slice_dataset_through(
    dataset: HistoricalDataset,
    *,
    cutoff_time: datetime,
) -> HistoricalDataset:
    """Return a copy of dataset strictly truncated at close_time <= cutoff_time."""
    cutoff_utc = coerce_utc_datetime(cutoff_time)
    sliced_series: dict[SupportedResolution, NormalizedCandleSeries] = {}

    for res, series in dataset.series_by_resolution.items():
        interval_s = RESOLUTION_SECONDS[res]
        candles = [c for c in series.candles if c.close_time <= cutoff_utc]
        missing = [
            ts
            for ts in series.missing_timestamps
            if int(ts.timestamp()) + interval_s <= int(cutoff_utc.timestamp())
        ]
        sliced_series[res] = NormalizedCandleSeries(
            symbol=series.symbol,
            resolution=series.resolution,
            candles=candles,
            missing_timestamps=missing,
        )

    daily = [d for d in dataset.daily_candles if d.close_time <= cutoff_utc]
    missing_daily = [
        d
        for d in dataset.missing_daily_timestamps
        if int(d.timestamp()) + 86400 <= int(cutoff_utc.timestamp())
    ]

    return HistoricalDataset(
        symbol=dataset.symbol,
        market_type=dataset.market_type,
        start_time=dataset.start_time,
        end_time=min(dataset.end_time, cutoff_utc),
        series_by_resolution=sliced_series,
        daily_candles=daily,
        missing_daily_timestamps=missing_daily,
    )


def compute_chronological_split(
    dataset: HistoricalDataset,
    *,
    trigger_timeframe: SupportedResolution = "15m",
    split_timestamp: datetime | None = None,
    train_ratio: float = 0.7,
) -> TrainTestSplitInfo:
    """Determine strictly non-overlapping chronological in-sample and OOS windows."""
    if not 0.1 <= train_ratio <= 0.9:
        raise ValueError("train_ratio must be between 0.1 and 0.9")

    series = dataset.series_by_resolution.get(trigger_timeframe)
    if series is None or not series.candles:
        raise ValueError(
            f"Cannot split dataset without trigger candles for {trigger_timeframe!r}"
        )

    completed = sorted(
        (c for c in series.candles if c.is_complete and not c.is_future),
        key=lambda c: c.timestamp,
    )
    if len(completed) < 3:
        raise ValueError("At least 3 completed trigger candles are required for train/test split")

    if split_timestamp is None:
        split_idx = max(1, min(len(completed) - 1, int(len(completed) * train_ratio)))
        split_utc = completed[split_idx].close_time
    else:
        split_utc = coerce_utc_datetime(split_timestamp)

    train_bars = [c for c in completed if c.close_time < split_utc]
    test_bars = [c for c in completed if c.close_time >= split_utc]
    if not train_bars or not test_bars:
        raise ValueError(
            "split_timestamp must leave at least 1 completed trigger candle in both train and test windows"
        )

    effective_ratio = len(train_bars) / len(completed)
    return TrainTestSplitInfo(
        split_timestamp=split_utc,
        train_ratio=effective_ratio,
        train_evaluation_start=train_bars[0].close_time,
        train_evaluation_end=train_bars[-1].close_time,
        test_evaluation_start=test_bars[0].close_time,
        test_evaluation_end=test_bars[-1].close_time,
    )


def evaluate_overfitting_risk(
    in_sample: BacktestResult,
    out_of_sample: BacktestResult,
) -> OverfittingDiagnostics:
    """Compare in-sample and out-of-sample results for degradation and sample risks."""
    is_m = in_sample.metrics
    oos_m = out_of_sample.metrics
    warnings: list[str] = []

    if in_sample.config_hash != out_of_sample.config_hash:
        warnings.append(
            "In-sample and out-of-sample config hashes differ; potential test-set tuning detected."
        )

    min_sample = out_of_sample.config.min_reliable_sample_size
    if is_m.executed_trades < min_sample:
        warnings.append(
            f"In-sample executed trades ({is_m.executed_trades}) below reliable threshold ({min_sample})."
        )
    if oos_m.executed_trades < min_sample:
        warnings.append(
            f"Out-of-sample executed trades ({oos_m.executed_trades}) below reliable threshold ({min_sample})."
        )

    win_rate_delta: float | None = None
    if is_m.win_rate is not None and oos_m.win_rate is not None:
        win_rate_delta = oos_m.win_rate - is_m.win_rate
        if win_rate_delta < -0.15:
            warnings.append(
                f"Out-of-sample win rate dropped by {abs(win_rate_delta) * 100:.1f} percentage points."
            )

    avg_r_delta: float | None = None
    if is_m.average_realized_r is not None and oos_m.average_realized_r is not None:
        avg_r_delta = oos_m.average_realized_r - is_m.average_realized_r
        if avg_r_delta < -0.5:
            warnings.append(
                f"Out-of-sample average realized R deteriorated by {abs(avg_r_delta):.2f}R."
            )

    pf_ratio: float | None = None
    if (
        is_m.profit_factor is not None
        and oos_m.profit_factor is not None
        and is_m.profit_factor > 0.0
    ):
        pf_ratio = oos_m.profit_factor / is_m.profit_factor
        if pf_ratio < 0.7:
            warnings.append(
                f"Out-of-sample profit factor fell to {pf_ratio:.2f}x of in-sample."
            )
    elif (
        is_m.executed_trades > 0
        and is_m.profit_factor is None
        and oos_m.profit_factor is not None
        and oos_m.profit_factor < 1.0
    ):
        warnings.append(
            "In-sample had zero losing trades while out-of-sample profit factor fell below 1.0 (overfitting risk)."
        )

    if is_m.net_pnl > 0.0 and oos_m.net_pnl < 0.0:
        warnings.append(
            "Strategy was profitable in-sample but net negative out-of-sample (overfitting risk)."
        )

    return OverfittingDiagnostics(
        in_sample_executed_trades=is_m.executed_trades,
        out_of_sample_executed_trades=oos_m.executed_trades,
        win_rate_delta=win_rate_delta,
        average_r_delta=avg_r_delta,
        profit_factor_ratio=pf_ratio,
        risk_warnings=warnings,
    )


def run_train_test_backtest(
    dataset: HistoricalDataset,
    *,
    config: BacktestConfig | None = None,
    split_timestamp: datetime | None = None,
    train_ratio: float = 0.7,
    is_tradable: bool = True,
    signal_evaluator: SignalEvaluator | None = None,
) -> TrainTestBacktestResult:
    """Run reproducible in-sample and out-of-sample evaluations with locked config.

    In-sample receives a dataset strictly truncated prior to split_timestamp so no
    test candles can leak into in-sample analysis. Out-of-sample reuses the locked
    BacktestConfig without re-tuning and starts with fresh capital/flat state at
    test_evaluation_start while keeping causal historical warmup prior to the split.
    """
    cfg = config or BacktestConfig()
    split_info = compute_chronological_split(
        dataset,
        trigger_timeframe=cfg.trigger_timeframe,
        split_timestamp=split_timestamp,
        train_ratio=train_ratio,
    )

    in_sample_dataset = slice_dataset_through(
        dataset, cutoff_time=split_info.train_evaluation_end
    )
    in_sample_result = run_backtest(
        in_sample_dataset,
        config=cfg,
        evaluation_start=split_info.train_evaluation_start,
        evaluation_end=split_info.train_evaluation_end,
        is_tradable=is_tradable,
        signal_evaluator=signal_evaluator,
    )

    out_of_sample_result = run_backtest(
        dataset,
        config=cfg,
        evaluation_start=split_info.test_evaluation_start,
        evaluation_end=split_info.test_evaluation_end,
        is_tradable=is_tradable,
        signal_evaluator=signal_evaluator,
    )

    diagnostics = evaluate_overfitting_risk(in_sample_result, out_of_sample_result)
    return TrainTestBacktestResult(
        symbol=dataset.symbol,
        config_hash=compute_config_hash(cfg),
        split_info=split_info,
        in_sample=in_sample_result,
        out_of_sample=out_of_sample_result,
        diagnostics=diagnostics,
    )
