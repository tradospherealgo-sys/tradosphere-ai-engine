"""Deterministic technical analysis and trade-setup engine."""

from app.strategy.confluence import evaluate_confluence
from app.strategy.data_quality import (
    derive_strategy_warmup_bars,
    filter_completed_candles_as_of,
    validate_daily_session_candles,
    validate_strategy_inputs,
    validate_timeframe_series,
)
from app.strategy.ema_alignment import evaluate_mtf_ema_alignment
from app.strategy.fibonacci import (
    calculate_previous_day_pivots,
    calculate_swing_fibonacci_retracement,
    select_swing_retracement_anchors,
)
from app.strategy.indicators import calculate_ema_series, calculate_ema_state
from app.strategy.schemas import (
    ConfluenceEvidence,
    DailyCandle,
    DailyPivotLevels,
    DataQualityReport,
    EntryZone,
    FibonacciRetracement,
    LiquiditySweep,
    MultiTimeframeEmaAlignment,
    REQUIRED_EMA_TIMEFRAMES,
    StrategyConfig,
    SwingPoint,
    TargetLevel,
    TimeframeEmaState,
    TimeframeQualityStatus,
    TradeSetup,
)
from app.strategy.setup_generator import evaluate_trade_setup
from app.strategy.swings import detect_confirmed_swings, detect_liquidity_sweeps

__all__ = [
    "ConfluenceEvidence",
    "DailyCandle",
    "DailyPivotLevels",
    "DataQualityReport",
    "EntryZone",
    "FibonacciRetracement",
    "LiquiditySweep",
    "MultiTimeframeEmaAlignment",
    "REQUIRED_EMA_TIMEFRAMES",
    "StrategyConfig",
    "SwingPoint",
    "TargetLevel",
    "TimeframeEmaState",
    "TimeframeQualityStatus",
    "TradeSetup",
    "calculate_ema_series",
    "calculate_ema_state",
    "calculate_previous_day_pivots",
    "calculate_swing_fibonacci_retracement",
    "derive_strategy_warmup_bars",
    "detect_confirmed_swings",
    "detect_liquidity_sweeps",
    "evaluate_confluence",
    "evaluate_mtf_ema_alignment",
    "evaluate_trade_setup",
    "filter_completed_candles_as_of",
    "select_swing_retracement_anchors",
    "validate_daily_session_candles",
    "validate_strategy_inputs",
    "validate_timeframe_series",
]
