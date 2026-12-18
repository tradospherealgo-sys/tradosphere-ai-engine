"""Historical backtesting, trade journaling, analytics, and OOS validation."""

from app.backtesting.analytics import compute_backtest_metrics
from app.backtesting.engine import compute_config_hash, run_backtest
from app.backtesting.historical_data import (
    fetch_historical_dataset,
    normalize_daily_candles,
    validate_historical_dataset,
)
from app.backtesting.schemas import (
    BacktestConfig,
    BacktestMetrics,
    BacktestResult,
    BreakdownMetrics,
    EquityPoint,
    HistoricalDataValidationReport,
    HistoricalDataset,
    OverfittingDiagnostics,
    TradeJournalEntry,
    TrainTestBacktestResult,
    TrainTestSplitInfo,
)
from app.backtesting.validation import (
    compute_chronological_split,
    evaluate_overfitting_risk,
    run_train_test_backtest,
    slice_dataset_through,
)

__all__ = [
    "BacktestConfig",
    "BacktestMetrics",
    "BacktestResult",
    "BreakdownMetrics",
    "EquityPoint",
    "HistoricalDataValidationReport",
    "HistoricalDataset",
    "OverfittingDiagnostics",
    "TradeJournalEntry",
    "TrainTestBacktestResult",
    "TrainTestSplitInfo",
    "compute_backtest_metrics",
    "compute_chronological_split",
    "compute_config_hash",
    "evaluate_overfitting_risk",
    "fetch_historical_dataset",
    "normalize_daily_candles",
    "run_backtest",
    "run_train_test_backtest",
    "slice_dataset_through",
    "validate_historical_dataset",
]
