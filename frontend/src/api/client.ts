import type {
  ApiLivenessResponse,
  BacktestRunDetailResponse,
  ChartAnalysisResponse,
  DailyPivotsResponse,
  DatabaseStatus,
  IntelligenceReport,
  MarketDataCandlesResponse,
  MarketDataHealthStatus,
  PaginatedBacktestRunsResponse,
  PaginatedJournalResponse,
  PaginatedSignalsResponse,
  SupportedResolution,
  AiConfigStatusResponse,
  AiIntelligenceReport,
  AiProvidersListResponse,
  AiProviderStatusItem,
  IngestDocumentResult,
  OptionContractAnalysis,
  OptionsChainResponse,
  PaginatedAiReportsResponse,
  PaginatedKnowledgeDocumentsResponse,
  PaperAccountSummary,
  PaperExecutionOutcome,
  PaperFillItem,
  PaperOrderItem,
  PaperPositionItem,
  PaperTradingConfig,
  PerformanceSummaryResponse,
  ProcessResourceSample,
  RagDocType,
  RagRetrieveResponse,
  RiskAndPaperConfigResponse,
  RiskConfig,
  RiskEventItem,
  SoakSummaryResponse,
  StrategyMonitorStatus,
  SystemAlertItem,
  UnderlyingsListResponse,
} from "./types";

export type ApiErrorCode = "HTTP_ERROR" | "NETWORK_ERROR" | "TIMEOUT" | "PARSE_ERROR";

export class ApiError extends Error {
  readonly status: number | null;
  readonly code: ApiErrorCode;
  readonly detail: string;

  constructor(
    message: string,
    options: { status?: number | null; code: ApiErrorCode; detail?: string },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = options.status ?? null;
    this.code = options.code;
    this.detail = options.detail ?? message;
  }

  get isDisconnected(): boolean {
    return this.code === "NETWORK_ERROR" || this.code === "TIMEOUT";
  }

  get isServiceUnavailable(): boolean {
    return this.status === 503;
  }
}

export function resolveApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL;
  if (typeof configured === "string" && configured.trim().length > 0) {
    return configured.trim().replace(/\/+$/, "");
  }
  return "/api";
}

export const API_BASE_URL = resolveApiBaseUrl();

function buildQuery(
  params?: Record<string, string | number | boolean | undefined | null>,
): string {
  if (!params) {
    return "";
  }
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

async function requestJson<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PUT";
    body?: unknown;
    params?: Record<string, string | number | boolean | undefined | null>;
    signal?: AbortSignal;
    timeoutMs?: number;
  } = {},
): Promise<T> {
  const url = `${API_BASE_URL}${path}${buildQuery(options.params)}`;
  const controller = new AbortController();
  const timeoutMs = options.timeoutMs ?? 8000;

  let timedOut = false;
  const timer = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  const onParentAbort = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) {
      window.clearTimeout(timer);
      controller.abort();
    } else {
      options.signal.addEventListener("abort", onParentAbort, { once: true });
    }
  }

  try {
    const headers: Record<string, string> = { Accept: "application/json" };
    const localToken = import.meta.env.VITE_LOCAL_API_TOKEN;
    if (typeof localToken === "string" && localToken.trim().length > 0) {
      headers["X-Tradosphere-Token"] = localToken.trim();
    }
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const response = await fetch(url, {
      method: options.method ?? "GET",
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });

    const contentType = response.headers.get("content-type") ?? "";
    let payload: unknown = null;
    if (contentType.includes("application/json")) {
      try {
        payload = await response.json();
      } catch {
        throw new ApiError("Invalid JSON response from server", {
          status: response.status,
          code: "PARSE_ERROR",
        });
      }
    }

    if (!response.ok) {
      const detail =
        typeof payload === "object" &&
        payload !== null &&
        "detail" in payload &&
        typeof (payload as { detail: unknown }).detail === "string"
          ? (payload as { detail: string }).detail
          : `Request failed with HTTP ${response.status}`;
      throw new ApiError(detail, {
        status: response.status,
        code: "HTTP_ERROR",
        detail,
      });
    }

    return payload as T;
  } catch (err) {
    if (err instanceof ApiError) {
      throw err;
    }
    if (timedOut) {
      throw new ApiError("Backend request timed out", {
        code: "TIMEOUT",
      });
    }
    throw new ApiError(
      err instanceof Error ? err.message : "Unable to reach Tradosphere API",
      { code: "NETWORK_ERROR" },
    );
  } finally {
    window.clearTimeout(timer);
    options.signal?.removeEventListener("abort", onParentAbort);
  }
}

export const apiClient = {
  getApiLiveness(signal?: AbortSignal): Promise<ApiLivenessResponse> {
    return requestJson<ApiLivenessResponse>("/health", { signal });
  },

  async getDatabaseHealth(signal?: AbortSignal): Promise<DatabaseStatus> {
    const url = `${API_BASE_URL}/health/database`;
    const controller = new AbortController();
    let timedOut = false;
    const timer = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 8000);
    const onParentAbort = () => controller.abort();
    if (signal) {
      if (signal.aborted) {
        window.clearTimeout(timer);
        controller.abort();
      } else {
        signal.addEventListener("abort", onParentAbort, { once: true });
      }
    }
    try {
      const response = await fetch(url, {
        method: "GET",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      let data: DatabaseStatus;
      try {
        data = (await response.json()) as DatabaseStatus;
      } catch (parseErr) {
        throw new ApiError("Invalid JSON response checking database readiness", {
          status: response.status,
          code: "PARSE_ERROR",
          detail: parseErr instanceof Error ? parseErr.message : String(parseErr),
        });
      }
      if (!response.ok && response.status !== 503) {
        throw new ApiError(`HTTP ${response.status} checking database readiness`, {
          status: response.status,
          code: "HTTP_ERROR",
        });
      }
      return data;
    } catch (err) {
      if (err instanceof ApiError) {
        throw err;
      }
      if (timedOut) {
        throw new ApiError("Database health request timed out", { code: "TIMEOUT" });
      }
      throw new ApiError(
        err instanceof Error ? err.message : "Unable to reach database health endpoint",
        { code: "NETWORK_ERROR" },
      );
    } finally {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", onParentAbort);
    }
  },

  getMarketDataHealth(signal?: AbortSignal): Promise<MarketDataHealthStatus> {
    return requestJson<MarketDataHealthStatus>("/health/market-data", { signal });
  },

  getBufferedCandles(
    params: {
      symbol: string;
      resolution: SupportedResolution;
      include_provisional?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<MarketDataCandlesResponse> {
    return requestJson<MarketDataCandlesResponse>("/market-data/candles", {
      params,
      signal,
    });
  },

  getHistoricalCandles(
    params: {
      symbol: string;
      resolution: "5m" | "15m" | "1h" | "4h" | "1d";
      include_provisional?: boolean;
      limit?: number;
      offset?: number;
    },
    signal?: AbortSignal,
  ): Promise<{
    items: Array<{
      id: string;
      symbol: string;
      resolution: string;
      open_time: string;
      close_time: string;
      open: string;
      high: string;
      low: string;
      close: string;
      volume: string;
      is_complete: boolean;
      is_future: boolean;
      source: string;
    }>;
    total: number;
    limit: number;
    offset: number;
  }> {
    return requestJson("/market-data/history", { params, signal });
  },

  getIntelligenceReport(
    symbol: string,
    primaryTimeframe: SupportedResolution,
    signal?: AbortSignal,
  ): Promise<IntelligenceReport> {
    return requestJson<IntelligenceReport>("/intelligence/report", {
      params: { symbol, primary_timeframe: primaryTimeframe },
      signal,
    });
  },

  getDailyPivots(
    symbol: string,
    signal?: AbortSignal,
  ): Promise<DailyPivotsResponse> {
    return requestJson<DailyPivotsResponse>("/market-data/daily-pivots", {
      params: { symbol },
      signal,
    });
  },

  getChartAnalysis(
    params: {
      symbol: string;
      resolution: SupportedResolution;
      include_provisional?: boolean;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<ChartAnalysisResponse> {
    return requestJson<ChartAnalysisResponse>("/market-data/chart-analysis", {
      params,
      signal,
    });
  },

  getStrategySignals(
    params: {
      symbol?: string;
      direction?: "LONG" | "SHORT" | "NO_TRADE";
      strategy_name?: string;
      start?: string;
      end?: string;
      limit?: number;
      offset?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<PaginatedSignalsResponse> {
    return requestJson<PaginatedSignalsResponse>("/strategy/signals", {
      params,
      signal,
    });
  },

  getTradeJournal(
    params: {
      symbol?: string;
      direction?: "LONG" | "SHORT" | "NO_TRADE";
      outcome?: "WIN" | "LOSS" | "BREAKEVEN" | "NO_FILL" | "NO_TRADE" | "OPEN";
      execution_mode?: "paper" | "backtest";
      backtest_run_id?: string;
      limit?: number;
      offset?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<PaginatedJournalResponse> {
    return requestJson<PaginatedJournalResponse>("/journal/entries", {
      params,
      signal,
    });
  },

  getBacktestRuns(
    params: { symbol?: string; strategy_name?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<PaginatedBacktestRunsResponse> {
    return requestJson<PaginatedBacktestRunsResponse>("/backtests/runs", {
      params,
      signal,
    });
  },

  getBacktestRunDetail(
    runId: string,
    signal?: AbortSignal,
  ): Promise<BacktestRunDetailResponse> {
    return requestJson<BacktestRunDetailResponse>(
      `/backtests/runs/${encodeURIComponent(runId)}`,
      { signal },
    );
  },

  getAiStatus(signal?: AbortSignal): Promise<AiConfigStatusResponse> {
    return requestJson<AiConfigStatusResponse>("/ai/status", { signal });
  },

  analyzeWithAi(
    payload: {
      symbol: string;
      trigger_timeframe: SupportedResolution;
      question?: string;
      include_ai?: boolean;
      top_k_sources?: number;
    },
    signal?: AbortSignal,
  ): Promise<AiIntelligenceReport> {
    return requestJson<AiIntelligenceReport>("/ai/analyze", {
      method: "POST",
      body: payload,
      timeoutMs: 20_000,
      signal,
    });
  },

  getAiReports(
    params: { symbol?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<PaginatedAiReportsResponse> {
    return requestJson<PaginatedAiReportsResponse>("/ai/reports", {
      params,
      signal,
    });
  },

  getRagDocuments(
    params: { doc_type?: RagDocType; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<PaginatedKnowledgeDocumentsResponse> {
    return requestJson<PaginatedKnowledgeDocumentsResponse>("/rag/documents", {
      params,
      signal,
    });
  },

  ingestRagDocument(
    payload: {
      source_key: string;
      title: string;
      doc_type: RagDocType;
      content: string;
    },
    signal?: AbortSignal,
  ): Promise<IngestDocumentResult> {
    return requestJson<IngestDocumentResult>("/rag/documents", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  retrieveRagChunks(
    payload: { query: string; doc_types?: RagDocType[]; top_k?: number },
    signal?: AbortSignal,
  ): Promise<RagRetrieveResponse> {
    return requestJson<RagRetrieveResponse>("/rag/retrieve", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  getOptionUnderlyings(signal?: AbortSignal): Promise<UnderlyingsListResponse> {
    return requestJson<UnderlyingsListResponse>("/options/underlyings", {
      timeoutMs: 15_000,
      signal,
    });
  },

  getOptionsChain(
    params: {
      underlying_symbol: string;
      expiry?: string;
      option_type?: "call" | "put";
      eligible_only?: boolean;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<OptionsChainResponse> {
    return requestJson<OptionsChainResponse>("/options/chain", {
      params,
      timeoutMs: 15_000,
      signal,
    });
  },

  analyzeOptionContract(
    symbol: string,
    signal?: AbortSignal,
  ): Promise<OptionContractAnalysis> {
    return requestJson<OptionContractAnalysis>("/options/analyze-contract", {
      method: "POST",
      body: { symbol },
      timeoutMs: 15_000,
      signal,
    });
  },

  getAiProviders(signal?: AbortSignal): Promise<AiProvidersListResponse> {
    return requestJson<AiProvidersListResponse>("/ai/providers", { signal });
  },

  selectAiProvider(
    payload: { provider_id: string; model?: string; base_url?: string },
    signal?: AbortSignal,
  ): Promise<AiProvidersListResponse> {
    return requestJson<AiProvidersListResponse>("/ai/providers/select", {
      method: "PUT",
      body: payload,
      signal,
    });
  },

  checkAiProviderHealth(
    providerId: string,
    signal?: AbortSignal,
  ): Promise<AiProviderStatusItem> {
    return requestJson<AiProviderStatusItem>(
      `/ai/providers/${encodeURIComponent(providerId)}/health`,
      { method: "POST", timeoutMs: 20_000, signal },
    );
  },

  uploadRagDocument(
    payload: {
      filename: string;
      source_key: string;
      title: string;
      doc_type: RagDocType;
      content: string;
    },
    signal?: AbortSignal,
  ): Promise<IngestDocumentResult> {
    return requestJson<IngestDocumentResult>("/rag/documents/upload", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  runBacktest(
    payload: {
      symbol: string;
      trigger_timeframe: SupportedResolution;
      lookback_days: number;
      initial_capital: number;
      position_notional: number;
      fee_rate: number;
      slippage_bps: number;
      train_ratio?: number | null;
      fetch_missing_from_exchange?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<BacktestRunDetailResponse> {
    return requestJson<BacktestRunDetailResponse>("/backtests/run", {
      method: "POST",
      body: payload,
      timeoutMs: 30_000,
      signal,
    });
  },

  getPaperAccount(signal?: AbortSignal): Promise<PaperAccountSummary> {
    return requestJson<PaperAccountSummary>("/paper/account", { signal });
  },

  resetPaperAccount(
    startingBalance?: number,
    signal?: AbortSignal,
  ): Promise<PaperAccountSummary> {
    return requestJson<PaperAccountSummary>("/paper/account/reset", {
      method: "POST",
      body: { starting_balance: startingBalance ?? null },
      signal,
    });
  },

  getPaperPositions(
    params: { status?: "OPEN" | "CLOSED"; symbol?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<{ items: PaperPositionItem[]; total: number; limit: number; offset: number }> {
    return requestJson("/paper/positions", { params, signal });
  },

  closePaperPosition(
    positionId: string,
    payload: { exit_price?: number; reason?: string } = {},
    signal?: AbortSignal,
  ): Promise<PaperPositionItem> {
    return requestJson<PaperPositionItem>(
      `/paper/positions/${encodeURIComponent(positionId)}/close`,
      { method: "POST", body: payload, signal },
    );
  },

  submitManualPaperOrder(
    payload: {
      symbol: string;
      direction: "LONG" | "SHORT";
      entry_price: number;
      stop_loss: number;
      targets: number[];
      requested_quantity?: number;
      idempotency_key?: string;
    },
    signal?: AbortSignal,
  ): Promise<PaperExecutionOutcome> {
    return requestJson<PaperExecutionOutcome>("/paper/orders", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  getPaperOrders(
    params: { symbol?: string; status?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<{ items: PaperOrderItem[]; total: number; limit: number; offset: number }> {
    return requestJson("/paper/orders", { params, signal });
  },

  getPaperFills(
    params: { position_id?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<{ items: PaperFillItem[]; total: number; limit: number; offset: number }> {
    return requestJson("/paper/fills", { params, signal });
  },

  getRiskEvents(
    params: { symbol?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<{ items: RiskEventItem[]; total: number; limit: number; offset: number }> {
    return requestJson("/risk/events", { params, signal });
  },

  getRiskConfig(signal?: AbortSignal): Promise<RiskAndPaperConfigResponse> {
    return requestJson<RiskAndPaperConfigResponse>("/risk/config", { signal });
  },

  updateRiskConfig(
    payload: {
      risk_config?: RiskConfig;
      paper_config?: PaperTradingConfig;
    },
    signal?: AbortSignal,
  ): Promise<RiskAndPaperConfigResponse> {
    return requestJson<RiskAndPaperConfigResponse>("/risk/config", {
      method: "PUT",
      body: payload,
      signal,
    });
  },

  getPerformanceSummary(
    params: { execution_mode?: "all" | "paper" | "backtest"; symbol?: string } = {},
    signal?: AbortSignal,
  ): Promise<PerformanceSummaryResponse> {
    return requestJson<PerformanceSummaryResponse>("/performance/summary", {
      params,
      signal,
    });
  },

  getAlerts(
    params: {
      status?: "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED";
      category?: string;
      severity?: string;
      limit?: number;
      offset?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<{ items: SystemAlertItem[]; total: number; limit: number; offset: number }> {
    return requestJson("/alerts", { params, signal });
  },

  acknowledgeAlert(alertId: string, signal?: AbortSignal): Promise<SystemAlertItem> {
    return requestJson<SystemAlertItem>(
      `/alerts/${encodeURIComponent(alertId)}/acknowledge`,
      { method: "POST", signal },
    );
  },

  resolveAlert(alertId: string, signal?: AbortSignal): Promise<SystemAlertItem> {
    return requestJson<SystemAlertItem>(
      `/alerts/${encodeURIComponent(alertId)}/resolve`,
      { method: "POST", signal },
    );
  },

  getMonitoringStatus(signal?: AbortSignal): Promise<StrategyMonitorStatus> {
    return requestJson<StrategyMonitorStatus>("/monitoring/status", { signal });
  },

  triggerMonitoringEvaluate(
    payload: { symbol: string; trigger_timeframe: SupportedResolution; force?: boolean },
    signal?: AbortSignal,
  ): Promise<{ evaluated: boolean; setup: Record<string, unknown> | null }> {
    return requestJson("/monitoring/evaluate", {
      method: "POST",
      body: payload,
      signal,
    });
  },

  getSystemResources(signal?: AbortSignal): Promise<ProcessResourceSample> {
    return requestJson<ProcessResourceSample>("/health/system", { signal });
  },

  getSoakSummary(signal?: AbortSignal): Promise<SoakSummaryResponse> {
    return requestJson<SoakSummaryResponse>("/monitoring/soak", { signal });
  },
};
