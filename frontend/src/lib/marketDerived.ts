import type {
  FeedStreamHealth,
  MarketDataCandlesResponse,
  NormalizedCandle,
  StrategySignalItem,
} from "@/api/types";

export type StreamFreshnessState =
  | "healthy"
  | "quiet"
  | "incomplete"
  | "stale"
  | "unavailable";

export interface DerivedMarketSnapshot {
  latestConfirmed: NormalizedCandle | null;
  previousConfirmed: NormalizedCandle | null;
  latestProvisional: NormalizedCandle | null;
  priceChangeAbs: number | null;
  priceChangePct: number | null;
  pendingCount: number;
  missingCount: number;
  freshness: StreamFreshnessState;
  warnings: string[];
}

export function deriveMarketSnapshot(
  candlesData: MarketDataCandlesResponse | undefined,
  feedStatus: FeedStreamHealth | undefined,
): DerivedMarketSnapshot {
  const confirmed = candlesData?.confirmed_candles ?? [];
  const provisional = candlesData?.provisional_candles ?? [];
  const pendingCount = candlesData?.pending_confirmation?.length ?? 0;
  const missingCount = candlesData?.missing_timestamps?.length ?? 0;

  const latestConfirmed =
    confirmed.length > 0 ? confirmed[confirmed.length - 1] : null;
  const previousConfirmed =
    confirmed.length > 1 ? confirmed[confirmed.length - 2] : null;
  const latestProvisional =
    provisional.length > 0 ? provisional[provisional.length - 1] : null;

  let priceChangeAbs: number | null = null;
  let priceChangePct: number | null = null;
  if (latestConfirmed !== null && previousConfirmed !== null) {
    priceChangeAbs = latestConfirmed.close - previousConfirmed.close;
    priceChangePct =
      previousConfirmed.close > 0
        ? (priceChangeAbs / previousConfirmed.close) * 100
        : null;
  }

  const warnings: string[] = [];
  if (feedStatus?.is_stale) {
    warnings.push("Feed is flagged stale relative to heartbeat/data timeout.");
  }
  if (missingCount > 0) {
    warnings.push(`${missingCount} missing candle interval(s) awaiting REST backfill.`);
  }
  if (pendingCount > 0) {
    warnings.push(`${pendingCount} provisional interval(s) awaiting REST confirmation.`);
  }
  if (latestProvisional !== null && latestConfirmed === null) {
    warnings.push("Only unconfirmed provisional WebSocket data is currently buffered.");
  }

  let freshness: StreamFreshnessState = "unavailable";
  if (feedStatus?.is_stale) {
    freshness = "stale";
  } else if (missingCount > 0 || (pendingCount > 0 && latestConfirmed === null)) {
    freshness = "incomplete";
  } else if (feedStatus?.is_quiet) {
    freshness = "quiet";
  } else if (latestConfirmed !== null || latestProvisional !== null) {
    freshness = "healthy";
  }

  return {
    latestConfirmed,
    previousConfirmed,
    latestProvisional,
    priceChangeAbs,
    priceChangePct,
    pendingCount,
    missingCount,
    freshness,
    warnings,
  };
}

export interface ParsedSignalEvidence {
  condition: string | null;
  matchedLevels: string[];
  bullishFactors: string[];
  bearishFactors: string[];
  conflicts: string[];
  emaAlignment: string | null;
  emaByTimeframe: Record<string, string>;
}

export function extractSignalEvidence(
  signal: StrategySignalItem | null | undefined,
): ParsedSignalEvidence {
  const raw = signal?.evidence;
  if (!raw || typeof raw !== "object") {
    return {
      condition: null,
      matchedLevels: [],
      bullishFactors: [],
      bearishFactors: [],
      conflicts: [],
      emaAlignment: null,
      emaByTimeframe: {},
    };
  }

  const asStringArray = (val: unknown): string[] =>
    Array.isArray(val) ? val.filter((x): x is string => typeof x === "string") : [];

  const emaObj =
    typeof raw.ema_alignment === "object" && raw.ema_alignment !== null
      ? (raw.ema_alignment as Record<string, unknown>)
      : null;

  const emaByTimeframe: Record<string, string> = {};
  if (emaObj && typeof emaObj.timeframes === "object" && emaObj.timeframes !== null) {
    for (const [tf, state] of Object.entries(
      emaObj.timeframes as Record<string, unknown>,
    )) {
      if (typeof state === "object" && state !== null && "bias" in state) {
        const bias = (state as { bias: unknown }).bias;
        if (typeof bias === "string") {
          emaByTimeframe[tf] = bias;
        }
      }
    }
  }

  return {
    condition: typeof raw.condition === "string" ? raw.condition : null,
    matchedLevels: asStringArray(raw.matched_levels),
    bullishFactors: asStringArray(raw.bullish_factors),
    bearishFactors: asStringArray(raw.bearish_factors),
    conflicts: asStringArray(raw.conflicts),
    emaAlignment:
      emaObj && typeof emaObj.alignment === "string" ? emaObj.alignment : null,
    emaByTimeframe,
  };
}
