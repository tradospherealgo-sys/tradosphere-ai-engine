import { useQuery } from "@tanstack/react-query";
import { apiClient } from "./client";
import type { SupportedResolution } from "./types";

export const queryKeys = {
  apiLiveness: ["health", "api"] as const,
  databaseHealth: ["health", "database"] as const,
  marketDataHealth: ["health", "market-data"] as const,
  bufferedCandles: (
    symbol: string,
    resolution: SupportedResolution,
    includeProvisional: boolean,
  ) =>
    ["market-data", "buffered", symbol, resolution, includeProvisional] as const,
  dailyPivots: (symbol: string) =>
    ["market-data", "daily-pivots", symbol] as const,
  chartAnalysis: (
    symbol: string,
    resolution: SupportedResolution,
    includeProvisional: boolean,
  ) => ["market-data", "chart-analysis", symbol, resolution, includeProvisional] as const,
  strategySignals: (symbol?: string, limit = 25, offset = 0) =>
    ["strategy", "signals", symbol ?? "all", limit, offset] as const,
  tradeJournal: (
    symbol?: string,
    limit = 25,
    offset = 0,
    outcome?: string,
    executionMode?: string,
  ) =>
    [
      "journal",
      "entries",
      symbol ?? "all",
      limit,
      offset,
      outcome ?? "all",
      executionMode ?? "all",
    ] as const,
  historicalCandles: (symbol: string, resolution: string, limit = 50, offset = 0) =>
    ["market-data", "history", symbol, resolution, limit, offset] as const,
  backtestRuns: (symbol?: string, limit = 20, offset = 0) =>
    ["backtests", "runs", symbol ?? "all", limit, offset] as const,
  aiStatus: ["ai", "status"] as const,
  aiReports: (symbol?: string, limit = 10, offset = 0) =>
    ["ai", "reports", symbol ?? "all", limit, offset] as const,
  ragDocuments: (limit = 50, offset = 0) =>
    ["rag", "documents", limit, offset] as const,
  optionUnderlyings: ["options", "underlyings"] as const,
  optionsChain: (
    underlying: string,
    expiry?: string,
    optionType?: "call" | "put" | "all",
    eligibleOnly?: boolean,
  ) =>
    [
      "options",
      "chain",
      underlying,
      expiry ?? "nearest",
      optionType ?? "all",
      Boolean(eligibleOnly),
    ] as const,
  aiProviders: ["ai", "providers"] as const,
  paperAccount: ["paper", "account"] as const,
  paperPositions: (status?: string, symbol?: string) =>
    ["paper", "positions", status ?? "all", symbol ?? "all"] as const,
  paperOrders: (symbol?: string, limit = 50, offset = 0, status?: string) =>
    ["paper", "orders", symbol ?? "all", status ?? "all", limit, offset] as const,
  paperFills: (limit = 50, offset = 0) => ["paper", "fills", limit, offset] as const,
  riskConfig: ["risk", "config"] as const,
  riskEvents: (symbol?: string, limit = 50, offset = 0) =>
    ["risk", "events", symbol ?? "all", limit, offset] as const,
  performanceSummary: (mode: string, symbol?: string) =>
    ["performance", "summary", mode, symbol ?? "all"] as const,
  alerts: (status?: string, category?: string) =>
    ["alerts", status ?? "all", category ?? "all"] as const,
  monitoringStatus: ["monitoring", "status"] as const,
  systemResources: ["health", "system"] as const,
  soakSummary: ["monitoring", "soak"] as const,
};

export function useApiLivenessQuery() {
  return useQuery({
    queryKey: queryKeys.apiLiveness,
    queryFn: ({ signal }) => apiClient.getApiLiveness(signal),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });
}

export function useDatabaseHealthQuery() {
  return useQuery({
    queryKey: queryKeys.databaseHealth,
    queryFn: ({ signal }) => apiClient.getDatabaseHealth(signal),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });
}

export function useMarketDataHealthQuery(refetchIntervalMs: number | false = 15_000) {
  return useQuery({
    queryKey: queryKeys.marketDataHealth,
    queryFn: ({ signal }) => apiClient.getMarketDataHealth(signal),
    refetchInterval: refetchIntervalMs,
    refetchIntervalInBackground: false,
  });
}

export function useBufferedCandlesQuery(
  symbol: string,
  resolution: SupportedResolution,
  includeProvisional = true,
  refetchIntervalMs: number | false = false,
) {
  return useQuery({
    queryKey: queryKeys.bufferedCandles(symbol, resolution, includeProvisional),
    queryFn: ({ signal }) =>
      apiClient.getBufferedCandles(
        { symbol, resolution, include_provisional: includeProvisional },
        signal,
      ),
    enabled: symbol.trim().length > 0,
    refetchInterval: refetchIntervalMs,
    refetchIntervalInBackground: false,
  });
}

export function useIntelligenceReportQuery(
  symbol: string,
  primaryTimeframe: SupportedResolution,
) {
  return useQuery({
    queryKey: ["intelligence-report", symbol, primaryTimeframe],
    queryFn: ({ signal }) =>
      apiClient.getIntelligenceReport(symbol, primaryTimeframe, signal),
    enabled: symbol.trim().length > 0,
    staleTime: 15_000,
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
    retry: false,
  });
}

export function useDailyPivotsQuery(symbol: string) {
  return useQuery({
    queryKey: queryKeys.dailyPivots(symbol),
    queryFn: ({ signal }) => apiClient.getDailyPivots(symbol, signal),
    enabled: symbol.trim().length > 0,
    staleTime: 60_000,
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
  });
}

export function useChartAnalysisQuery(
  symbol: string,
  resolution: SupportedResolution,
  includeProvisional = true,
  refetchIntervalMs: number | false = false,
) {
  return useQuery({
    queryKey: queryKeys.chartAnalysis(symbol, resolution, includeProvisional),
    queryFn: ({ signal }) =>
      apiClient.getChartAnalysis(
        { symbol, resolution, include_provisional: includeProvisional, limit: 300 },
        signal,
      ),
    enabled: symbol.trim().length > 0,
    refetchInterval: refetchIntervalMs,
    refetchIntervalInBackground: false,
  });
}

export function useStrategySignalsQuery(
  symbol?: string,
  limit = 25,
  offset = 0,
  enabled = true,
) {
  return useQuery({
    queryKey: queryKeys.strategySignals(symbol, limit, offset),
    queryFn: ({ signal }) =>
      apiClient.getStrategySignals({ symbol, limit, offset }, signal),
    enabled,
  });
}

export function useTradeJournalQuery(
  symbol?: string,
  limit = 25,
  offset = 0,
  enabled = true,
  outcome?: "WIN" | "LOSS" | "BREAKEVEN" | "NO_FILL" | "NO_TRADE" | "OPEN",
  executionMode?: "paper" | "backtest",
) {
  return useQuery({
    queryKey: queryKeys.tradeJournal(symbol, limit, offset, outcome, executionMode),
    queryFn: ({ signal }) =>
      apiClient.getTradeJournal(
        { symbol, outcome, execution_mode: executionMode, limit, offset },
        signal,
      ),
    enabled,
  });
}

export function useHistoricalCandlesQuery(
  symbol: string,
  resolution: "5m" | "15m" | "1h" | "4h" | "1d",
  limit = 50,
  offset = 0,
  enabled = true,
) {
  return useQuery({
    queryKey: queryKeys.historicalCandles(symbol, resolution, limit, offset),
    queryFn: ({ signal }) =>
      apiClient.getHistoricalCandles({ symbol, resolution, limit, offset }, signal),
    enabled: enabled && symbol.trim().length > 0,
  });
}

export function useBacktestRunsQuery(
  symbol?: string,
  limit = 20,
  offset = 0,
  enabled = true,
) {
  return useQuery({
    queryKey: queryKeys.backtestRuns(symbol, limit, offset),
    queryFn: ({ signal }) =>
      apiClient.getBacktestRuns({ symbol, limit, offset }, signal),
    enabled,
  });
}

export function useAiStatusQuery() {
  return useQuery({
    queryKey: queryKeys.aiStatus,
    queryFn: ({ signal }) => apiClient.getAiStatus(signal),
  });
}

export function useAiReportsQuery(symbol?: string, limit = 10, offset = 0) {
  return useQuery({
    queryKey: queryKeys.aiReports(symbol, limit, offset),
    queryFn: ({ signal }) => apiClient.getAiReports({ symbol, limit, offset }, signal),
  });
}

export function useRagDocumentsQuery(limit = 50, offset = 0) {
  return useQuery({
    queryKey: queryKeys.ragDocuments(limit, offset),
    queryFn: ({ signal }) => apiClient.getRagDocuments({ limit, offset }, signal),
  });
}

export function useOptionUnderlyingsQuery() {
  return useQuery({
    queryKey: queryKeys.optionUnderlyings,
    queryFn: ({ signal }) => apiClient.getOptionUnderlyings(signal),
  });
}

export function useOptionsChainQuery(
  underlyingSymbol: string,
  expiry?: string,
  optionType?: "call" | "put",
  eligibleOnly = false,
) {
  return useQuery({
    queryKey: queryKeys.optionsChain(underlyingSymbol, expiry, optionType, eligibleOnly),
    queryFn: ({ signal }) =>
      apiClient.getOptionsChain(
        {
          underlying_symbol: underlyingSymbol,
          expiry,
          option_type: optionType,
          eligible_only: eligibleOnly,
        },
        signal,
      ),
    enabled: underlyingSymbol.trim().length > 0,
  });
}

export function useAiProvidersQuery() {
  return useQuery({
    queryKey: queryKeys.aiProviders,
    queryFn: ({ signal }) => apiClient.getAiProviders(signal),
  });
}

export function usePaperAccountQuery(refetchIntervalMs: number | false = 15_000) {
  return useQuery({
    queryKey: queryKeys.paperAccount,
    queryFn: ({ signal }) => apiClient.getPaperAccount(signal),
    refetchInterval: refetchIntervalMs,
    refetchIntervalInBackground: false,
  });
}

export function usePaperPositionsQuery(
  status?: "OPEN" | "CLOSED",
  symbol?: string,
  refetchIntervalMs: number | false = 15_000,
) {
  return useQuery({
    queryKey: queryKeys.paperPositions(status, symbol),
    queryFn: ({ signal }) => apiClient.getPaperPositions({ status, symbol }, signal),
    refetchInterval: refetchIntervalMs,
    refetchIntervalInBackground: false,
  });
}

export function usePaperOrdersQuery(
  symbol?: string,
  limit = 50,
  offset = 0,
  status?: string,
) {
  return useQuery({
    queryKey: queryKeys.paperOrders(symbol, limit, offset, status),
    queryFn: ({ signal }) =>
      apiClient.getPaperOrders({ symbol, status, limit, offset }, signal),
    refetchInterval: 20_000,
    refetchIntervalInBackground: false,
  });
}

export function usePaperFillsQuery(limit = 50, offset = 0) {
  return useQuery({
    queryKey: queryKeys.paperFills(limit, offset),
    queryFn: ({ signal }) => apiClient.getPaperFills({ limit, offset }, signal),
    refetchInterval: 20_000,
    refetchIntervalInBackground: false,
  });
}

export function useRiskEventsQuery(symbol?: string, limit = 50, offset = 0) {
  return useQuery({
    queryKey: queryKeys.riskEvents(symbol, limit, offset),
    queryFn: ({ signal }) => apiClient.getRiskEvents({ symbol, limit, offset }, signal),
    refetchInterval: 20_000,
    refetchIntervalInBackground: false,
  });
}

export function useRiskConfigQuery() {
  return useQuery({
    queryKey: queryKeys.riskConfig,
    queryFn: ({ signal }) => apiClient.getRiskConfig(signal),
  });
}

export function usePerformanceSummaryQuery(
  executionMode: "all" | "paper" | "backtest" = "all",
  symbol?: string,
) {
  return useQuery({
    queryKey: queryKeys.performanceSummary(executionMode, symbol),
    queryFn: ({ signal }) =>
      apiClient.getPerformanceSummary({ execution_mode: executionMode, symbol }, signal),
  });
}

export function useAlertsQuery(
  status?: "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED",
  category?: string,
) {
  return useQuery({
    queryKey: queryKeys.alerts(status, category),
    queryFn: ({ signal }) => apiClient.getAlerts({ status, category, limit: 50 }, signal),
    refetchInterval: 15_000,
    refetchIntervalInBackground: false,
  });
}

export function useMonitoringStatusQuery() {
  return useQuery({
    queryKey: queryKeys.monitoringStatus,
    queryFn: ({ signal }) => apiClient.getMonitoringStatus(signal),
    refetchInterval: 15_000,
    refetchIntervalInBackground: false,
  });
}

export function useSystemResourcesQuery() {
  return useQuery({
    queryKey: queryKeys.systemResources,
    queryFn: ({ signal }) => apiClient.getSystemResources(signal),
    refetchInterval: 15_000,
    refetchIntervalInBackground: false,
  });
}

export function useSoakSummaryQuery() {
  return useQuery({
    queryKey: queryKeys.soakSummary,
    queryFn: ({ signal }) => apiClient.getSoakSummary(signal),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });
}
