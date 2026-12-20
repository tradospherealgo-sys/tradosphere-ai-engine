/**
 * Typed contracts matching Tradosphere AI FastAPI backend endpoints.
 * Public telemetry and historical read schemas only — never store or expect credentials.
 */

export type SupportedResolution = "5m" | "15m" | "1h" | "4h";
export type HistoryResolution = SupportedResolution | "1d";

export interface ApiLivenessResponse {
  status: string;
}

export interface RootStatusResponse {
  status: string;
  project: string;
}

export interface DatabaseStatus {
  enabled: boolean;
  connected: boolean;
  status: "disabled" | "connected" | "unavailable" | "not_initialized";
  dialect: string | null;
  last_checked_at: string | null;
  last_error: string | null;
}

export interface ExchangeConnectivityStatus {
  status: "connected" | "degraded" | "disconnected" | "disabled" | "not_started";
  rest_discovery_ok: boolean | null;
  last_discovery_at: string | null;
  last_discovery_error: string | null;
  last_backfill_at: string | null;
  last_backfill_ok: boolean | null;
  last_backfill_error: string | null;
  discovered_total_products: number;
  eligible_perpetual_count: number;
  subscribed_symbols: string[];
  subscribed_resolutions: string[];
}

export interface WebSocketTransportStatus {
  status: "connected" | "reconnecting" | "stopped" | "error" | "disabled";
  is_connected: boolean;
  is_running: boolean;
  reconnect_count: number;
  desired_subscriptions: Record<string, string[]>;
  acknowledged_subscriptions: Record<string, string[]>;
  last_pong_at_monotonic: number | null;
  last_candle_at_monotonic: number | null;
  last_ack_at: string | null;
  last_error: string | null;
}

export interface FeedStreamHealth {
  symbol: string;
  resolution: SupportedResolution;
  subscribed_at_monotonic: number | null;
  last_candle_at_monotonic: number | null;
  is_quiet: boolean;
  is_stale: boolean;
  buffered_candles: number;
  confirmed_candles: number;
  provisional_candles: number;
  duplicate_updates: number;
  out_of_order_updates: number;
  evicted_unconfirmed: number;
  evicted_missing: number;
}

export interface CandleIntegrityStreamSummary {
  symbol: string;
  resolution: SupportedResolution;
  pending_confirmation: string[];
  missing_timestamps: string[];
}

export interface CandleIntegrityStatus {
  total_pending_confirmation: number;
  total_missing_intervals: number;
  streams: CandleIntegrityStreamSummary[];
}

export interface DailyDataHealthStatus {
  status: "ready" | "degraded" | "missing" | "disabled" | "not_started";
  expected_completed_session_date: string | null;
  last_refresh_at: string | null;
  last_error: string | null;
  symbols_ready: string[];
  missing_sessions: Record<string, string[]>;
}

export interface PersistenceHealthStatus {
  enabled: boolean;
  connected: boolean;
  status: "disabled" | "connected" | "unavailable" | "not_initialized" | "degraded";
  last_write_at: string | null;
  last_write_ok: boolean | null;
  last_error: string | null;
  successful_writes: number;
  failed_writes: number;
  queue_depth?: number;
  queue_capacity?: number;
  dropped_events?: number;
  coalesced_updates?: number;
  skipped_unchanged?: number;
  total_batches?: number;
  last_batch_size?: number;
  last_flush_latency_ms?: number | null;
  max_flush_latency_ms?: number;
}

export interface WorkerHealthStatus {
  ws_consumer_running: boolean;
  ws_persist_worker_running?: boolean;
  backfill_worker_running: boolean;
  daily_worker_running: boolean;
  strategy_monitor_running?: boolean;
  backfill_worker_error: string | null;
  daily_worker_error: string | null;
  ws_consumer_error?: string | null;
  ws_persist_worker_error?: string | null;
  strategy_monitor_error?: string | null;
  worker_restarts?: Record<string, number>;
}

export interface MarketDataHealthStatus {
  api_liveness: { status: "healthy" };
  exchange_connectivity: ExchangeConnectivityStatus;
  websocket_transport: WebSocketTransportStatus;
  feed_statuses: FeedStreamHealth[];
  candle_integrity: CandleIntegrityStatus;
  daily_data: DailyDataHealthStatus;
  persistence: PersistenceHealthStatus;
  workers?: WorkerHealthStatus;
}

export interface NormalizedCandle {
  symbol: string;
  resolution: SupportedResolution;
  timestamp: string;
  close_time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  is_complete: boolean;
  is_future: boolean;
}

export interface MarketDataCandlesResponse {
  symbol: string;
  resolution: SupportedResolution;
  confirmed_candles: NormalizedCandle[];
  provisional_candles: NormalizedCandle[];
  pending_confirmation: string[];
  missing_timestamps: string[];
}

export interface HistoricalCandleItem {
  open_time: string;
  close_time: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
  is_complete: boolean;
  is_provisional: boolean;
  is_future: boolean;
  source: string;
}

export interface PaginatedCandlesResponse {
  symbol: string;
  resolution: string;
  total: number;
  limit: number;
  offset: number;
  items: HistoricalCandleItem[];
}

export interface StrategySignalItem {
  id: string;
  symbol: string;
  strategy_name: string;
  strategy_config_hash: string;
  trigger_timeframe: string;
  evaluation_time: string;
  direction: "LONG" | "SHORT" | "NO_TRADE";
  is_underlying_only: boolean;
  entry_zone_low: string | null;
  entry_zone_high: string | null;
  stop_loss: string | null;
  planned_risk_reward: string | null;
  targets: Array<Record<string, unknown>> | null;
  evidence: Record<string, unknown> | null;
  rejection_reasons: string[];
}

export interface PaginatedSignalsResponse {
  total: number;
  limit: number;
  offset: number;
  items: StrategySignalItem[];
}

export interface TradeFillItem {
  fill_role: string;
  side: string;
  fill_timestamp: string;
  base_price: string | null;
  fill_price: string;
  quantity: string;
  fee_amount: string;
  slippage_amount: string;
  reason: string | null;
}

export interface TradeJournalItem {
  id: string;
  backtest_run_id: string | null;
  journal_code: string;
  symbol: string;
  strategy_name: string;
  execution_mode: string;
  timeframe: string;
  signal_timestamp: string;
  direction: "LONG" | "SHORT" | "NO_TRADE";
  execution_status: string;
  outcome: string;
  planned_entry_price: string | null;
  stop_loss: string | null;
  selected_target_label: string | null;
  selected_target_price: string | null;
  planned_risk_reward: string | null;
  entry_fill_timestamp: string | null;
  entry_fill_price: string | null;
  exit_timestamp: string | null;
  exit_price: string | null;
  exit_reason: string | null;
  both_sl_tp_touched: boolean;
  bars_held: number;
  quantity: string;
  fees: string;
  slippage_cost: string;
  gross_pnl: string;
  net_pnl: string;
  realized_r: string | null;
  fills: TradeFillItem[];
  evidence: Record<string, unknown> | null;
  rejection_reasons: string[];
}

export interface PaginatedJournalResponse {
  total: number;
  limit: number;
  offset: number;
  items: TradeJournalItem[];
}

export interface BacktestRunSummary {
  id: string;
  run_key: string;
  symbol: string;
  strategy_name: string;
  strategy_version: string;
  backtest_config_hash: string;
  trigger_timeframe: string;
  evaluation_start: string;
  evaluation_end: string;
  initial_capital: string;
  final_equity: string;
  total_evaluations: number;
  total_signals: number;
  executed_trades: number;
  rejected_evaluations: number;
  net_pnl: string;
  win_rate: string | null;
  profit_factor: string | null;
  max_drawdown: string;
  average_realized_r: string | null;
  created_at: string;
}

export interface PaginatedBacktestRunsResponse {
  total: number;
  limit: number;
  offset: number;
  items: BacktestRunSummary[];
}

export interface DailyCandle {
  symbol: string;
  timestamp: string;
  close_time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  is_complete: boolean;
  is_future: boolean;
}

export interface DailyPivotLevels {
  session_date: string;
  session_start: string;
  session_end: string;
  prev_high: number;
  prev_low: number;
  prev_close: number;
  pp: number;
  r1: number;
  r2: number;
  r3: number;
  s1: number;
  s2: number;
  s3: number;
}

export interface DailyPivotsResponse {
  symbol: string;
  status: "available" | "missing" | "unavailable" | "disabled";
  reason: string | null;
  daily_candle: DailyCandle | null;
  pivots: DailyPivotLevels | null;
}

export interface ChartEmaPoint {
  timestamp: string;
  value: number;
}

export interface SwingPoint {
  kind: "high" | "low";
  price: number;
  timestamp: string;
  confirmed_at: string;
  bar_index: number;
}

export interface LiquiditySweep {
  direction: "bullish" | "bearish";
  timeframe: SupportedResolution;
  swept_swing: SwingPoint;
  sweep_candle_timestamp: string;
  sweep_candle_close_time: string;
  sweep_extreme_price: number;
  reclaim_close_price: number;
  penetration_pct: number;
}

export interface FibonacciRetracement {
  direction: "bullish" | "bearish";
  anchor_low: SwingPoint;
  anchor_high: SwingPoint;
  levels: Record<string, number>;
}

export interface ChartSetupSummary {
  id: string;
  symbol: string;
  trigger_timeframe: string;
  evaluation_time: string;
  direction: "LONG" | "SHORT" | "NO_TRADE";
  is_underlying_only: boolean;
  entry_zone_low: number | null;
  entry_zone_high: number | null;
  stop_loss: number | null;
  planned_risk_reward: number | null;
  targets: Array<{ label?: string; price?: number; risk_reward?: number }>;
  rejection_reasons: string[];
}

export interface ChartAnalysisResponse {
  symbol: string;
  resolution: SupportedResolution;
  evaluation_time: string;
  is_stale: boolean;
  is_quiet: boolean;
  confirmed_candles: NormalizedCandle[];
  provisional_candles: NormalizedCandle[];
  pending_confirmation: string[];
  missing_timestamps: string[];

  ema_period: number;
  ema_warmup_required: number;
  ema_ready: boolean;
  ema_reason: string | null;
  ema_points: ChartEmaPoint[];

  swings: SwingPoint[];
  sweeps: LiquiditySweep[];
  swing_retracement: FibonacciRetracement | null;
  latest_setup: ChartSetupSummary | null;
}

export interface BacktestValidationReport {
  is_valid?: boolean;
  symbol?: string;
  timeframe_counts?: Record<string, number>;
  missing_candles_by_timeframe?: Record<string, string[]>;
  issues?: string[];
}

export interface BacktestSplitInfo {
  split_timestamp: string;
  train_ratio: number;
  train_evaluation_start: string;
  train_evaluation_end: string;
  test_evaluation_start: string;
  test_evaluation_end: string;
}

export interface BacktestOverfittingDiagnostics {
  in_sample_executed_trades: number;
  out_of_sample_executed_trades: number;
  win_rate_delta: number | null;
  average_r_delta: number | null;
  profit_factor_ratio: number | null;
  risk_warnings: string[];
}

export interface BacktestRunDetailResponse extends BacktestRunSummary {
  backtest_config: Record<string, unknown>;
  dataset_metadata: Record<string, unknown>;
  validation_report: BacktestValidationReport;
  metrics: Record<string, unknown>;
  split_info: BacktestSplitInfo | null;
  overfitting_diagnostics: BacktestOverfittingDiagnostics | null;
}

export interface AiConfigStatusResponse {
  ai_enabled: boolean;
  ai_provider: string;
  ai_model: string;
  api_key_configured: boolean;
  options_max_quote_age_seconds: number;
  options_max_spread_pct: number;
  options_min_oi_contracts: number;
}

export interface AiStructuredInterpretation {
  summary: string;
  bull_case_notes: string[];
  bear_case_notes: string[];
  risk_considerations: string[];
  uncertainty_statement: string;
}

export interface VerifiedFactItem {
  label: string;
  value: string;
  source: string;
  timestamp: string | null;
}

export interface DeterministicCalculationSummary {
  direction: "LONG" | "SHORT" | "NO_TRADE";
  trigger_timeframe: SupportedResolution;
  is_underlying_only: boolean;
  entry_zone_low: number | null;
  entry_zone_high: number | null;
  stop_loss: number | null;
  planned_risk_reward: number | null;
  target_labels_and_prices: Array<{ label?: string; price?: number; risk_reward?: number }>;
  ema_alignment: string | null;
  matched_levels: string[];
  liquidity_sweeps_count: number;
  rejection_reasons: string[];
  daily_pivots_summary: Record<string, number> | null;
}

export interface CitedKnowledgeSource {
  document_id: string;
  source_key: string;
  title: string;
  version: number;
  doc_type: string;
  chunk_index: number;
  excerpt: string;
  score: number;
}

export interface AiIntelligenceReport {
  report_id: string | null;
  symbol: string;
  trigger_timeframe: SupportedResolution;
  generated_at: string;
  analysis_mode: "deterministic_only" | "ai_assisted" | "degraded_ai_fallback";
  provider: string | null;
  model: string | null;
  is_reliable: boolean;
  reliability_warnings: string[];
  deterministic_verdict: "LONG" | "SHORT" | "NO_TRADE" | "UNAVAILABLE";
  facts: VerifiedFactItem[];
  calculations: DeterministicCalculationSummary | null;
  retrieved_sources: CitedKnowledgeSource[];
  ai_commentary: AiStructuredInterpretation | null;
  ai_provider_error: string | null;
  ai_error_category?: string | null;
  token_usage: Record<string, number> | null;
  estimated_cost_usd?: number | null;
  safety_notice: string;
}

export interface PaginatedAiReportsResponse {
  items: AiIntelligenceReport[];
  total: number;
  limit: number;
  offset: number;
}

export type RagDocType = "trading_note" | "strategy_doc" | "research";

export interface KnowledgeDocumentSummary {
  id: string;
  source_key: string;
  title: string;
  doc_type: RagDocType;
  version: number;
  content_hash: string;
  chunk_count: number;
  is_active: boolean;
  created_at: string;
}

export interface IngestDocumentResult {
  document_id: string;
  source_key: string;
  title: string;
  doc_type: RagDocType;
  version: number;
  content_hash: string;
  chunk_count: number;
  status: "created" | "new_version" | "duplicate_skipped";
  created_at: string;
}

export interface PaginatedKnowledgeDocumentsResponse {
  items: KnowledgeDocumentSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface RagRetrieveResponse {
  query: string;
  sources: CitedKnowledgeSource[];
}

export interface OptionGreeksSnapshot {
  theoretical_price: number | null;
  delta: number | null;
  gamma: number | null;
  theta_per_day: number | null;
  vega_per_1pct: number | null;
  rho_per_1pct: number | null;
  spot_used: number | null;
  iv_used: number | null;
  risk_free_rate: number | null;
  time_to_expiry_years: number | null;
  calculation_status: "computed" | "insufficient_inputs";
  missing_inputs: string[];
  model_name: string;
}

export interface OptionContractAnalysis {
  symbol: string;
  product_id: number | null;
  underlying_symbol: string;
  option_type: "call" | "put";
  strike_price: number;
  settlement_time: string | null;
  time_to_expiry_hours: number | null;
  contract_value: number | null;
  tick_size: number | null;
  spot_price: number | null;
  mark_price: number | null;
  best_bid: number | null;
  best_ask: number | null;
  bid_size: number | null;
  ask_size: number | null;
  mid_price: number | null;
  spread_abs: number | null;
  spread_pct: number | null;
  mark_iv: number | null;
  mark_iv_status?: "exchange_provided" | "invalid" | "missing";
  model_derived_iv?: number | null;
  model_iv_status?: "solved_from_mid" | "unavailable";
  iv_source_used_for_greeks?: "exchange_mark_iv" | "unavailable";
  bid_iv: number | null;
  ask_iv: number | null;
  volume: number | null;
  open_interest: number | null;
  oi_contracts: number | null;
  oi_value_usd: number | null;
  quote_timestamp: string | null;
  quote_age_seconds: number | null;
  exchange_greeks: Record<string, number | null> | null;
  model_greeks: OptionGreeksSnapshot;
  is_tradable: boolean;
  oi_reduce_only_mode: boolean;
  eligibility_status: "eligible" | "rejected";
  rejection_reasons: string[];
  selection_notes: string[];
  risk_notes: string[];
}

export interface UnderlyingOptionsSummary {
  underlying_symbol: string;
  contract_count: number;
  expiries: string[];
  spot_price: number | null;
}

export interface UnderlyingsListResponse {
  underlyings: UnderlyingOptionsSummary[];
  status: "available" | "error";
  error_message: string | null;
}

export interface OptionsChainResponse {
  underlying_symbol: string;
  generated_at: string;
  selected_expiry: string | null;
  available_expiries: string[];
  spot_price: number | null;
  underlying_strategy_context: {
    instrument?: string;
    market_type?: string;
    is_underlying_only?: boolean;
    direction?: string;
    data_quality_valid?: boolean;
    rejection_reasons?: string[];
    setup_timestamp?: string;
  } | null;
  isolation_notice: string;
  contracts: OptionContractAnalysis[];
  eligible_count: number;
  rejected_count: number;
  data_source_status: "available" | "unavailable" | "error";
  error_message: string | null;
}

export interface AiProviderStatusItem {
  provider_id: string;
  display_name: string;
  adapter_type: string;
  configured: boolean;
  active: boolean;
  requires_api_key: boolean;
  base_url: string;
  model: string;
  last_health_ok: boolean | null;
  last_checked_at: string | null;
  last_latency_ms: number | null;
  last_error: string | null;
  last_error_category?: string | null;
  total_requests: number;
  total_tokens: number;
  total_cost_usd?: number | null;
  supports_structured_json?: boolean;
  supports_streaming?: boolean;
  supports_tools?: boolean;
}

export interface AiProvidersListResponse {
  active_provider: string;
  allow_fallback: boolean;
  fallback_providers: string[];
  providers: AiProviderStatusItem[];
}

export interface PaperAccountSummary {
  id: string;
  account_key: string;
  paper_only: true;
  starting_balance: string;
  cash_balance: string;
  equity: string;
  realized_pnl: string;
  unrealized_pnl: string;
  total_funding_pnl?: string;
  total_fees_paid: string;
  total_slippage_paid: string;
  daily_realized_pnl: string;
  daily_utc_date: string;
  open_positions_count: number;
  last_trade_at: string | null;
  last_loss_at: string | null;
  lockout_until: string | null;
  is_trading_paused: boolean;
  updated_at: string;
}

export interface PaperTargetItem {
  label: string;
  price: string;
  risk_reward: string | null;
  hit: boolean;
}

export interface PaperPositionItem {
  id: string;
  idempotency_key: string;
  symbol: string;
  underlying_symbol: string;
  instrument_kind: string;
  side: "LONG" | "SHORT";
  status: "OPEN" | "CLOSED";
  initial_quantity: string;
  remaining_quantity: string;
  contract_value: string;
  tick_size: string;
  entry_price: string;
  mark_price: string;
  stop_loss: string;
  targets: PaperTargetItem[];
  next_target_index: number;
  initial_risk_amount: string;
  realized_pnl: string;
  unrealized_pnl: string;
  funding_pnl?: string;
  net_pnl: string;
  realized_r: string | null;
  fees_paid: string;
  slippage_paid: string;
  exit_reason: string | null;
  opened_at: string;
  closed_at: string | null;
}

export interface PaperOrderItem {
  id: string;
  idempotency_key: string;
  position_id: string | null;
  evaluation_id: string | null;
  symbol: string;
  side: string;
  order_type: string;
  role: string;
  requested_quantity: string;
  filled_quantity: string;
  limit_price: string | null;
  avg_fill_price: string | null;
  stop_loss: string | null;
  status: string;
  rejection_reason: string | null;
  created_at: string;
}

export interface PaperFillItem {
  id: string;
  order_id: string;
  position_id: string;
  fill_role: string;
  side: string;
  base_price: string;
  fill_price: string;
  quantity: string;
  fee_amount: string;
  slippage_amount: string;
  realized_pnl: string;
  reason: string | null;
  fill_timestamp: string;
}

export interface RiskConfig {
  risk_per_trade_pct: string;
  max_daily_loss_pct: string;
  max_daily_loss_abs: string | null;
  max_open_positions: number;
  max_total_exposure_pct: string;
  max_exposure_per_instrument_pct: string;
  max_exposure_per_underlying_pct: string;
  min_stop_distance_pct: string;
  max_stop_distance_pct: string;
  min_risk_reward: string;
  cooldown_minutes_after_loss: number;
  cooldown_minutes_between_trades: number;
  daily_loss_lockout_enabled: boolean;
  options_max_premium_risk_pct: string;
  options_min_expiry_hours: string;
  options_max_spread_pct: string;
  options_min_oi_contracts: string;
  options_max_quote_age_seconds: number;
}

export interface PaperTradingConfig {
  starting_balance: string;
  fee_rate: string;
  slippage_bps: string;
  partial_exit_ratio: string;
  move_stop_to_breakeven_after_tp1: boolean;
  auto_execute_signals: boolean;
  is_trading_paused: boolean;
}

export interface RiskAndPaperConfigResponse {
  risk_config: RiskConfig;
  paper_config: PaperTradingConfig;
}

export interface RiskCheckItem {
  check_name: string;
  passed: boolean;
  detail: string;
}

export interface RiskDecision {
  approved: boolean;
  symbol: string;
  direction: "LONG" | "SHORT";
  computed_quantity: string;
  effective_entry_price: string | null;
  effective_stop_loss: string | null;
  stop_distance_pct: string | null;
  planned_risk_reward: string | null;
  risk_amount: string;
  notional_exposure: string;
  checks: RiskCheckItem[];
  rejection_reasons: string[];
  trigger_lockout: boolean;
}

export interface PaperExecutionOutcome {
  executed: boolean;
  idempotent_replay: boolean;
  risk_decision: RiskDecision;
  order: PaperOrderItem | null;
  position: PaperPositionItem | null;
  fills: PaperFillItem[];
  message: string;
}

export interface RiskEventItem {
  id: string;
  event_type: string;
  severity: string;
  symbol: string;
  evaluation_id: string | null;
  approved: boolean;
  reason: string;
  details: Record<string, unknown> | null;
  created_at: string;
}

export interface SystemAlertItem {
  id: string;
  alert_key: string;
  category: string;
  severity: "INFO" | "WARNING" | "ERROR" | "CRITICAL";
  symbol: string | null;
  title: string;
  message: string;
  status: "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED";
  occurrence_count: number;
  first_seen_at: string;
  last_seen_at: string;
  resolved_at: string | null;
  metadata: Record<string, unknown> | null;
}

export interface PerformanceBreakdownItem {
  key: string;
  trades: number;
  wins: number;
  losses: number;
  breakevens: number;
  win_rate: string | null;
  gross_pnl: string;
  net_pnl: string;
  total_fees: string;
  total_slippage: string;
  profit_factor: string | null;
  average_r: string | null;
}

export interface DailyPerformancePoint {
  utc_date: string;
  trades: number;
  net_pnl: string;
  cumulative_net_pnl: string;
}

export interface PerformanceSummaryResponse {
  execution_mode_filter: string;
  total_journal_entries: number;
  accepted_signals: number;
  rejected_signals: number;
  executed_trades: number;
  winning_trades: number;
  losing_trades: number;
  breakeven_trades: number;
  win_rate: string | null;
  gross_pnl: string;
  net_pnl: string;
  total_fees: string;
  total_slippage: string;
  profit_factor: string | null;
  average_realized_r: string | null;
  expectancy: string | null;
  by_instrument: PerformanceBreakdownItem[];
  by_strategy: PerformanceBreakdownItem[];
  daily_series: DailyPerformancePoint[];
  disclaimer: string;
}

export interface StrategyMonitorStatus {
  enabled: boolean;
  is_running: boolean;
  auto_execute_paper: boolean;
  evaluations_total: number;
  accepted_signals_total: number;
  rejected_signals_total: number;
  duplicate_evals_skipped: number;
  paper_executions_total: number;
  paper_rejections_total: number;
  last_evaluation_at: string | null;
  last_evaluated_symbol: string | null;
  last_evaluated_timeframe: string | null;
  last_error: string | null;
  tracked_streams: Record<string, string>;
}

export interface ProcessResourceSample {
  rss_mb: number;
  cpu_pct: number;
  pid: number;
}

export interface SoakSummaryResponse {
  started_at: string;
  uptime_seconds: number;
  uptime_hours: number;
  target_hours: number;
  soak_72h_completed: boolean;
  status_note: string;
  current_rss_mb: number;
  peak_rss_mb: number;
  current_cpu_pct: number;
  total_snapshots: number;
  total_ws_reconnects: number;
  total_db_failed_writes: number;
  total_worker_restarts: number;
  last_retention_cleanup_at?: string | null;
  last_retention_result?: Record<string, number> | null;
}

// ---- /intelligence/report (read-only; mirrors app/intelligence/schemas.py) -----------
export interface IntelligenceOrderFlowReport {
  timeframe: SupportedResolution;
  availability: { trade_prints: boolean; book_l2_snapshot: boolean };
  buy_volume: number | null;
  sell_volume: number | null;
  delta: number | null;
  cvd: number | null;
  book_imbalance: number | null;
  aggressive_pressure: "buy" | "sell" | "balanced" | "unknown";
  notes: string[];
}

export interface IntelligenceReport {
  instrument: string;
  primary_timeframe: SupportedResolution;
  generated_at: string;
  regime: string;
  directional_bias: "bullish" | "bearish" | "mixed" | "undetermined";
  order_flow: Partial<Record<SupportedResolution, IntelligenceOrderFlowReport>>;
  bullish_evidence: string[];
  bearish_evidence: string[];
  conflicting_evidence: string[];
  per_timeframe_freshness_seconds: Partial<Record<SupportedResolution, number>>;
  data_quality_ok: boolean;
  data_quality_issues: string[];
  invalidation_conditions: string[];
  no_trade_reasons: string[];
  scores: {
    directional_score: number;
    evidence_strength: number;
    conflict_ratio: number;
    methodology: string;
  };
}
