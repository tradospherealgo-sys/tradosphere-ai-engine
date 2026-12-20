import { useMemo, useState } from "react";
import { AlertTriangle, Clock, RefreshCw } from "lucide-react";
import {
  useApiLivenessQuery,
  useBacktestRunsQuery,
  useBufferedCandlesQuery,
  useDailyPivotsQuery,
  useDatabaseHealthQuery,
  useMarketDataHealthQuery,
  useStrategySignalsQuery,
  useTradeJournalQuery,
} from "@/api/hooks";
import type { SupportedResolution } from "@/api/types";
import {
  deriveMarketSnapshot,
  extractSignalEvidence,
} from "@/lib/marketDerived";
import {
  formatDisplayTimestamp,
  formatNumeric,
  formatPriceAdaptive,
  type TimezoneDisplay,
} from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace";
import { IntelligencePanel } from "@/components/IntelligencePanel";
import { PageContainer } from "@/components/layout/PageContainer";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import {
  EmptyState,
  ErrorState,
  PersistenceUnavailableState,
  SkeletonCard,
  SkeletonTable,
} from "@/components/ui/state-panel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

const RESOLUTIONS: readonly SupportedResolution[] = ["5m", "15m", "1h", "4h"];

function statusBadgeVariant(status: string | undefined) {
  if (
    status === "healthy" ||
    status === "connected" ||
    status === "ready" ||
    status === "available"
  ) {
    return "bullish" as const;
  }
  if (
    status === "disconnected" ||
    status === "unavailable" ||
    status === "error" ||
    status === "stale"
  ) {
    return "bearish" as const;
  }
  if (
    status === "degraded" ||
    status === "missing" ||
    status === "reconnecting" ||
    status === "incomplete"
  ) {
    return "warning" as const;
  }
  return "neutral" as const;
}

export default function OverviewPage() {
  const { symbol, setSymbol, resolution, setResolution, defaultInstruments } =
    useWorkspace();
  const [tzMode, setTzMode] = useState<TimezoneDisplay>("utc");
  const [signalTab, setSignalTab] = useState<"ALL" | "LONG" | "SHORT" | "NO_TRADE">(
    "ALL",
  );
  const [activityTab, setActivityTab] = useState<"signals" | "journal" | "backtests">(
    "signals",
  );

  const liveness = useApiLivenessQuery();
  const dbHealth = useDatabaseHealthQuery();
  const marketHealth = useMarketDataHealthQuery(15_000);
  const buffered = useBufferedCandlesQuery(symbol, resolution, true, 15_000);
  const dailyPivots = useDailyPivotsQuery(symbol);

  const dbConnected = Boolean(dbHealth.data?.enabled && dbHealth.data?.connected);
  const recentSignals = useStrategySignalsQuery(symbol, 20, 0, dbConnected);
  const recentJournal = useTradeJournalQuery(symbol, 10, 0, dbConnected);
  const recentBacktests = useBacktestRunsQuery(symbol, 10, 0, dbConnected);

  const instrumentOptions = useMemo(() => {
    const subscribed =
      marketHealth.data?.exchange_connectivity?.subscribed_symbols ?? [];
    return Array.from(new Set([...subscribed, ...defaultInstruments]));
  }, [marketHealth.data, defaultInstruments]);

  const activeFeed = useMemo(
    () =>
      marketHealth.data?.feed_statuses?.find(
        (f) => f.symbol === symbol && f.resolution === resolution,
      ),
    [marketHealth.data, symbol, resolution],
  );

  const snapshot = useMemo(
    () => deriveMarketSnapshot(buffered.data, activeFeed),
    [buffered.data, activeFeed],
  );

  const selectedSignal = useMemo(() => {
    const list = recentSignals.data?.items ?? [];
    if (signalTab === "ALL") {
      return list[0] ?? null;
    }
    return list.find((s) => s.direction === signalTab) ?? null;
  }, [recentSignals.data, signalTab]);

  const parsedEvidence = useMemo(
    () => extractSignalEvidence(selectedSignal),
    [selectedSignal],
  );

  const handleRefreshAll = () => {
    void liveness.refetch();
    void dbHealth.refetch();
    void marketHealth.refetch();
    void buffered.refetch();
    void dailyPivots.refetch();
    if (dbConnected) {
      void recentSignals.refetch();
      void recentJournal.refetch();
      void recentBacktests.refetch();
    }
  };

  return (
    <PageContainer
      title="Overview Dashboard"
      description="Operational readiness, live confirmed market prices, daily Fibonacci structure, and deterministic strategy intelligence."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setTzMode((m) => (m === "utc" ? "local" : "utc"))}
            aria-label="Toggle timestamp timezone display"
          >
            <Clock className="h-3.5 w-3.5" />
            {tzMode === "utc" ? "UTC Time" : "Local Time"}
          </Button>
          <Button variant="outline" size="sm" onClick={handleRefreshAll}>
            <RefreshCw className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      }
    >
      {/* A. Market Status Strip */}
      <section
        aria-label="System Health Summary"
        className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5"
      >
        {liveness.isLoading ? (
          <SkeletonCard />
        ) : (
          <Card>
            <CardHeader className="pb-2">
              <CardDescription>Backend API</CardDescription>
              <div className="flex items-center justify-between pt-1">
                <CardTitle>Liveness</CardTitle>
                <Badge variant={statusBadgeVariant(liveness.data?.status)}>
                  {liveness.isError ? "Offline" : (liveness.data?.status ?? "Unknown")}
                </Badge>
              </div>
            </CardHeader>
            <CardContent className="pt-2 text-xs text-[var(--text-secondary)]">
              <span className="font-mono">/health</span> independent probe
            </CardContent>
          </Card>
        )}

        {marketHealth.isLoading ? (
          <>
            <SkeletonCard />
            <SkeletonCard />
            <SkeletonCard />
          </>
        ) : (
          <>
            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Delta India REST</CardDescription>
                <div className="flex items-center justify-between pt-1">
                  <CardTitle>Discovery & Backfill</CardTitle>
                  <Badge
                    variant={statusBadgeVariant(
                      marketHealth.data?.exchange_connectivity?.status,
                    )}
                  >
                    {marketHealth.isError
                      ? "Offline"
                      : (marketHealth.data?.exchange_connectivity?.status ?? "Unknown")}
                  </Badge>
                </div>
              </CardHeader>
              <CardContent className="pt-2 text-xs text-[var(--text-secondary)] tabular-nums">
                {marketHealth.data?.exchange_connectivity?.subscribed_symbols?.length ?? 0}{" "}
                active perpetuals
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardDescription>Delta Public Stream</CardDescription>
                <div className="flex items-center justify-between pt-1">
                  <CardTitle>WebSocket</CardTitle>
                  <Badge
                    variant={statusBadgeVariant(
                      marketHealth.data?.websocket_transport?.status,
                    )}
                  >
                    {marketHealth.isError
                      ? "Offline"
                      : (marketHealth.data?.websocket_transport?.status ?? "Unknown")}
                  </Badge>
                </div>
              </CardHeader>
              <CardContent className="pt-2 text-xs text-[var(--text-secondary)] tabular-nums">
                Reconnects: {marketHealth.data?.websocket_transport?.reconnect_count ?? 0}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-2">
                <CardDescription>UTC 00:00Z Pipeline</CardDescription>
                <div className="flex items-center justify-between pt-1">
                  <CardTitle>Daily 1D Data</CardTitle>
                  <Badge
                    variant={statusBadgeVariant(
                      marketHealth.data?.daily_data?.status,
                    )}
                  >
                    {marketHealth.isError
                      ? "Offline"
                      : (marketHealth.data?.daily_data?.status ?? "Unknown")}
                  </Badge>
                </div>
              </CardHeader>
              <CardContent className="pt-2 text-xs text-[var(--text-secondary)] tabular-nums">
                Session:{" "}
                {marketHealth.data?.daily_data?.expected_completed_session_date ?? "—"}
              </CardContent>
            </Card>
          </>
        )}

        {dbHealth.isLoading ? (
          <SkeletonCard />
        ) : (
          <Card>
            <CardHeader className="pb-2">
              <CardDescription>PostgreSQL Storage</CardDescription>
              <div className="flex items-center justify-between pt-1">
                <CardTitle>Persistence</CardTitle>
                <Badge variant={statusBadgeVariant(dbHealth.data?.status)}>
                  {dbHealth.isError
                    ? "Offline"
                    : (dbHealth.data?.status ?? "Unknown")}
                </Badge>
              </div>
            </CardHeader>
            <CardContent className="pt-2 text-xs text-[var(--text-secondary)]">
              {dbHealth.data?.enabled
                ? `Dialect: ${dbHealth.data.dialect ?? "postgres"}`
                : "Disabled by config"}
            </CardContent>
          </Card>
        )}
      </section>

      {/* B. Market Overview & D. Daily Fibonacci Overview */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        <Card className="xl:col-span-7">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>Market Overview</CardTitle>
                <CardDescription>
                  Derived strictly from finalized candles with explicit provisional separation.
                </CardDescription>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  aria-label="Overview Instrument"
                  value={symbol}
                  onChange={(e) => setSymbol(e.target.value)}
                  className="w-28"
                >
                  {instrumentOptions.map((item) => (
                    <option key={item} value={item}>
                      {item}
                    </option>
                  ))}
                </Select>
                <div
                  role="group"
                  aria-label="Overview Timeframe"
                  className="flex items-center rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-0.5"
                >
                  {RESOLUTIONS.map((tf) => (
                    <Button
                      key={tf}
                      size="sm"
                      variant={resolution === tf ? "default" : "ghost"}
                      onClick={() => setResolution(tf)}
                      className="h-6 px-2 font-mono text-[11px]"
                    >
                      {tf.toUpperCase()}
                    </Button>
                  ))}
                </div>
              </div>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            {buffered.isLoading ? (
              <SkeletonTable rows={3} />
            ) : buffered.isError ? (
              <ErrorState
                error={buffered.error}
                onRetry={() => void buffered.refetch()}
              />
            ) : (
              <>
                {snapshot.warnings.length > 0 ? (
                  <div
                    role="status"
                    className="flex items-start gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--status-warning-soft)] px-3 py-2 text-xs text-[var(--status-warning)]"
                  >
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    <div className="space-y-0.5">
                      {snapshot.warnings.map((w, idx) => (
                        <div key={idx}>{w}</div>
                      ))}
                    </div>
                  </div>
                ) : null}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                    <div className="text-[11px] font-medium text-[var(--text-muted)]">
                      Latest Confirmed Close ({resolution.toUpperCase()})
                    </div>
                    <div
                      data-testid="latest-confirmed-price"
                      className="mt-1 font-mono text-xl font-semibold tabular-nums text-[var(--text-primary)]"
                    >
                      {formatPriceAdaptive(snapshot.latestConfirmed?.close)}
                    </div>
                    <div className="mt-1 text-[11px] text-[var(--text-secondary)]">
                      {snapshot.latestProvisional
                        ? `Provisional WS: ${formatPriceAdaptive(snapshot.latestProvisional.close)} (unconfirmed)`
                        : "No open provisional bar"}
                    </div>
                  </div>

                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                    <div className="text-[11px] font-medium text-[var(--text-muted)]">
                      Confirmed Bar Change
                    </div>
                    <div className="mt-1 flex items-baseline gap-1.5 font-mono text-lg font-semibold tabular-nums">
                      {snapshot.priceChangeAbs === null ? (
                        <span className="text-[var(--text-secondary)]">—</span>
                      ) : (
                        <span
                          className={
                            snapshot.priceChangeAbs > 0
                              ? "text-[var(--market-bullish)]"
                              : snapshot.priceChangeAbs < 0
                                ? "text-[var(--market-bearish)]"
                                : "text-[var(--text-primary)]"
                          }
                        >
                          {snapshot.priceChangeAbs > 0 ? "+" : ""}
                          {formatPriceAdaptive(snapshot.priceChangeAbs)}
                          {snapshot.priceChangePct !== null
                            ? ` (${snapshot.priceChangePct > 0 ? "+" : ""}${snapshot.priceChangePct.toFixed(2)}%)`
                            : ""}
                        </span>
                      )}
                    </div>
                    <div className="mt-1 text-[11px] text-[var(--text-secondary)]">
                      {snapshot.priceChangeAbs === null
                        ? "Requires >= 2 confirmed bars"
                        : "Bar-over-bar close delta"}
                    </div>
                  </div>

                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                    <div className="text-[11px] font-medium text-[var(--text-muted)]">
                      Stream Freshness
                    </div>
                    <div className="mt-1 flex items-center gap-2">
                      <Badge
                        data-testid="overview-freshness-badge"
                        variant={statusBadgeVariant(snapshot.freshness)}
                      >
                        {snapshot.freshness}
                      </Badge>
                    </div>
                    <div className="mt-1.5 font-mono text-[11px] text-[var(--text-secondary)]">
                      Last closed:{" "}
                      {formatDisplayTimestamp(
                        snapshot.latestConfirmed?.close_time,
                        tzMode,
                      )}
                    </div>
                  </div>
                </div>
              </>
            )}
          </CardContent>
        </Card>

        {/* D. Daily Fibonacci Overview */}
        <Card className="xl:col-span-5">
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <div>
                <CardTitle>Daily Fibonacci Overview ({symbol})</CardTitle>
                <CardDescription>
                  Previous completed UTC 00:00Z session pivots (0.382 / 0.618 / 1.000).
                </CardDescription>
              </div>
              <Badge variant={statusBadgeVariant(dailyPivots.data?.status)}>
                {dailyPivots.isLoading
                  ? "Checking"
                  : dailyPivots.isError
                    ? "Error"
                    : (dailyPivots.data?.status ?? "Unavailable")}
              </Badge>
            </div>
          </CardHeader>
          <CardContent>
            {dailyPivots.isLoading ? (
              <SkeletonTable rows={3} />
            ) : dailyPivots.isError ? (
              <ErrorState
                error={dailyPivots.error}
                onRetry={() => void dailyPivots.refetch()}
              />
            ) : dailyPivots.data?.status !== "available" ||
              !dailyPivots.data.pivots ||
              !dailyPivots.data.daily_candle ? (
              <EmptyState
                title={`Daily Pivots: ${dailyPivots.data?.status ?? "unavailable"}`}
                badgeLabel="Forming daily candle excluded"
                description={
                  dailyPivots.data?.reason ??
                  "Completed previous UTC daily session is not available yet."
                }
              />
            ) : (
              <div className="space-y-3 text-xs">
                <div className="grid grid-cols-3 gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5 font-mono tabular-nums">
                  <div>
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Prev High
                    </div>
                    <div className="font-semibold">
                      {formatPriceAdaptive(dailyPivots.data.daily_candle.high)}
                    </div>
                  </div>
                  <div>
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Prev Low
                    </div>
                    <div className="font-semibold">
                      {formatPriceAdaptive(dailyPivots.data.daily_candle.low)}
                    </div>
                  </div>
                  <div>
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Prev Close
                    </div>
                    <div className="font-semibold">
                      {formatPriceAdaptive(dailyPivots.data.daily_candle.close)}
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-2 font-mono tabular-nums">
                  <div className="space-y-1 rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="flex justify-between text-[var(--market-bearish)]">
                      <span>R3 (1.000)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.r3)}</span>
                    </div>
                    <div className="flex justify-between text-[var(--market-bearish)]">
                      <span>R2 (0.618)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.r2)}</span>
                    </div>
                    <div className="flex justify-between text-[var(--market-bearish)]">
                      <span>R1 (0.382)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.r1)}</span>
                    </div>
                  </div>
                  <div className="space-y-1 rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="flex justify-between text-[var(--market-bullish)]">
                      <span>S1 (0.382)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.s1)}</span>
                    </div>
                    <div className="flex justify-between text-[var(--market-bullish)]">
                      <span>S2 (0.618)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.s2)}</span>
                    </div>
                    <div className="flex justify-between text-[var(--market-bullish)]">
                      <span>S3 (1.000)</span>
                      <span>{formatPriceAdaptive(dailyPivots.data.pivots.s3)}</span>
                    </div>
                  </div>
                </div>

                <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] px-3 py-1.5 font-mono tabular-nums">
                  <span className="text-[var(--text-secondary)]">
                    Pivot Point (PP · {dailyPivots.data.pivots.session_date})
                  </span>
                  <span className="font-semibold">
                    {formatPriceAdaptive(dailyPivots.data.pivots.pp)}
                  </span>
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* B2. Market Intelligence (read-only /intelligence/report) */}
      <IntelligencePanel symbol={symbol} resolution={resolution} />

      {/* C. Strategy Intelligence */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>Strategy Intelligence ({symbol})</CardTitle>
              <CardDescription>
                Latest persisted LONG, SHORT, and NO_TRADE evaluations with structural evidence (never represents probability).
              </CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-1 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-0.5">
              {(["ALL", "LONG", "SHORT", "NO_TRADE"] as const).map((tab) => (
                <Button
                  key={tab}
                  size="sm"
                  variant={signalTab === tab ? "default" : "ghost"}
                  onClick={() => setSignalTab(tab)}
                  className="h-7 px-2.5 text-xs"
                >
                  {tab}
                </Button>
              ))}
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {dbHealth.isLoading ? (
            <SkeletonTable rows={3} />
          ) : dbHealth.isError ? (
            <ErrorState error={dbHealth.error} onRetry={() => void dbHealth.refetch()} />
          ) : !dbHealth.data?.enabled || !dbHealth.data?.connected ? (
            <PersistenceUnavailableState
              status={dbHealth.data?.status ?? "unavailable"}
              description={
                dbHealth.data?.enabled
                  ? `PostgreSQL is currently unavailable (${dbHealth.data.last_error ?? dbHealth.data.status}). Persisted evaluations cannot be loaded until connectivity recovers.`
                  : "Enable PostgreSQL persistence to inspect persisted strategy intelligence evaluations."
              }
            />
          ) : recentSignals.isLoading ? (
            <SkeletonTable rows={3} />
          ) : recentSignals.isError ? (
            <ErrorState
              error={recentSignals.error}
              onRetry={() => void recentSignals.refetch()}
            />
          ) : selectedSignal === null ? (
            <EmptyState
              title={`No ${signalTab === "ALL" ? "" : `${signalTab} `}evaluations found for ${symbol}`}
              description="Run strategy evaluations or historical backtests with database persistence enabled to inspect setups and rejection reasons."
            />
          ) : (
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              <div className="space-y-3 lg:col-span-5">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge
                    variant={
                      selectedSignal.direction === "LONG"
                        ? "bullish"
                        : selectedSignal.direction === "SHORT"
                          ? "bearish"
                          : "neutral"
                    }
                  >
                    {selectedSignal.direction}
                  </Badge>
                  <Badge variant="info">
                    {selectedSignal.is_underlying_only
                      ? "Underlying Setup Only (Not Options Advice)"
                      : "Contract-Specific"}
                  </Badge>
                </div>

                <div className="grid grid-cols-2 gap-2 text-xs font-mono tabular-nums">
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Evaluated At
                    </div>
                    <div className="mt-0.5">
                      {formatDisplayTimestamp(
                        selectedSignal.evaluation_time,
                        tzMode,
                      )}
                    </div>
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Trigger TF / R:R
                    </div>
                    <div className="mt-0.5">
                      {selectedSignal.trigger_timeframe} ·{" "}
                      {selectedSignal.planned_risk_reward
                        ? formatNumeric(selectedSignal.planned_risk_reward, 2)
                        : "—"}
                    </div>
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Entry Zone
                    </div>
                    <div className="mt-0.5">
                      {selectedSignal.entry_zone_low &&
                      selectedSignal.entry_zone_high
                        ? `${formatPriceAdaptive(selectedSignal.entry_zone_low)} – ${formatPriceAdaptive(selectedSignal.entry_zone_high)}`
                        : "—"}
                    </div>
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-subtle)] p-2.5">
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Stop Loss
                    </div>
                    <div className="mt-0.5">
                      {formatPriceAdaptive(selectedSignal.stop_loss)}
                    </div>
                  </div>
                </div>
              </div>

              <div className="space-y-2.5 text-xs lg:col-span-7">
                <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3">
                  <div className="font-semibold text-[var(--text-primary)]">
                    Technical Confluence Evidence
                  </div>
                  <div className="mt-1.5 flex flex-wrap gap-2">
                    <Badge variant="neutral">
                      Condition: {parsedEvidence.condition ?? "N/A"}
                    </Badge>
                    <Badge variant="neutral">
                      EMA 9 MTF: {parsedEvidence.emaAlignment ?? "N/A"}
                    </Badge>
                    {parsedEvidence.matchedLevels.map((lvl) => (
                      <Badge key={lvl} variant="info">
                        {lvl}
                      </Badge>
                    ))}
                  </div>
                  {parsedEvidence.bullishFactors.length > 0 ? (
                    <ul className="mt-2 list-disc pl-4 text-[var(--market-bullish)]">
                      {parsedEvidence.bullishFactors.map((f, idx) => (
                        <li key={idx}>{f}</li>
                      ))}
                    </ul>
                  ) : null}
                  {parsedEvidence.bearishFactors.length > 0 ? (
                    <ul className="mt-2 list-disc pl-4 text-[var(--market-bearish)]">
                      {parsedEvidence.bearishFactors.map((f, idx) => (
                        <li key={idx}>{f}</li>
                      ))}
                    </ul>
                  ) : null}
                </div>

                {selectedSignal.rejection_reasons.length > 0 ? (
                  <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] p-3">
                    <div className="font-semibold text-[var(--text-primary)]">
                      Rejection / Gate Reasons
                    </div>
                    <ul className="mt-1 list-disc pl-4 text-[var(--text-secondary)]">
                      {selectedSignal.rejection_reasons.map((r, idx) => (
                        <li key={idx}>{r}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Per-Instrument Feed Health & E. Recent Activity */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-5">
          <CardHeader>
            <CardTitle>Per-Instrument Feed Health</CardTitle>
            <CardDescription>
              Buffered vs confirmed stream states from /health/market-data.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {marketHealth.isLoading ? (
              <SkeletonTable rows={4} />
            ) : marketHealth.isError ? (
              <ErrorState
                error={marketHealth.error}
                onRetry={() => void marketHealth.refetch()}
              />
            ) : !marketHealth.data?.feed_statuses ||
              marketHealth.data.feed_statuses.length === 0 ? (
              <EmptyState
                title="No subscribed feeds"
                description="Feed telemetry appears when MarketDataService subscribes to eligible Delta perpetuals."
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Symbol · TF</TableHead>
                    <TableHead>Health</TableHead>
                    <TableHead className="text-right">Conf / Prov</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {marketHealth.data.feed_statuses.map((feed) => (
                    <TableRow key={`${feed.symbol}-${feed.resolution}`}>
                      <TableCell className="font-mono font-semibold">
                        {feed.symbol} · {feed.resolution}
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={
                            feed.is_stale
                              ? "bearish"
                              : feed.is_quiet
                                ? "neutral"
                                : "bullish"
                          }
                        >
                          {feed.is_stale
                            ? "Stale"
                            : feed.is_quiet
                              ? "Quiet"
                              : "Healthy"}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {feed.confirmed_candles} / {feed.provisional_candles}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>

        <Card className="lg:col-span-7">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>Recent Activity ({symbol})</CardTitle>
                <CardDescription>
                  Persisted evaluations, journal entries, and backtest runs.
                </CardDescription>
              </div>
              <div className="flex items-center gap-1 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-0.5">
                {(["signals", "journal", "backtests"] as const).map((tab) => (
                  <Button
                    key={tab}
                    size="sm"
                    variant={activityTab === tab ? "default" : "ghost"}
                    onClick={() => setActivityTab(tab)}
                    className="h-7 px-2.5 text-xs capitalize"
                  >
                    {tab}
                  </Button>
                ))}
              </div>
            </div>
          </CardHeader>
          <CardContent>
            {dbHealth.isLoading ? (
              <SkeletonTable rows={4} />
            ) : dbHealth.isError ? (
              <ErrorState error={dbHealth.error} onRetry={() => void dbHealth.refetch()} />
            ) : !dbHealth.data?.enabled || !dbHealth.data?.connected ? (
              <PersistenceUnavailableState
                status={dbHealth.data?.status ?? "unavailable"}
                description={
                  dbHealth.data?.enabled
                    ? `PostgreSQL is currently unavailable (${dbHealth.data.last_error ?? dbHealth.data.status}). Persisted signals, journal trades, and backtests are paused.`
                    : "Enable PostgreSQL persistence to display recent evaluations, journal trades, and backtests."
                }
              />
            ) : activityTab === "signals" ? (
              recentSignals.isLoading ? (
                <SkeletonTable rows={4} />
              ) : recentSignals.isError ? (
                <ErrorState
                  error={recentSignals.error}
                  onRetry={() => void recentSignals.refetch()}
                />
              ) : !recentSignals.data || recentSignals.data.items.length === 0 ? (
                <EmptyState
                  title={`No persisted signals for ${symbol}`}
                  description="Strategy evaluations will render here once recorded."
                />
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Time</TableHead>
                      <TableHead>TF</TableHead>
                      <TableHead>Direction</TableHead>
                      <TableHead className="text-right">R:R</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {recentSignals.data.items.slice(0, 6).map((s) => (
                      <TableRow key={s.id}>
                        <TableCell className="font-mono">
                          {formatDisplayTimestamp(s.evaluation_time, tzMode)}
                        </TableCell>
                        <TableCell className="font-mono">
                          {s.trigger_timeframe}
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              s.direction === "LONG"
                                ? "bullish"
                                : s.direction === "SHORT"
                                  ? "bearish"
                                  : "neutral"
                            }
                          >
                            {s.direction}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {s.planned_risk_reward ?? "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )
            ) : activityTab === "journal" ? (
              recentJournal.isLoading ? (
                <SkeletonTable rows={4} />
              ) : recentJournal.isError ? (
                <ErrorState
                  error={recentJournal.error}
                  onRetry={() => void recentJournal.refetch()}
                />
              ) : !recentJournal.data || recentJournal.data.items.length === 0 ? (
                <EmptyState
                  title={`No journal entries for ${symbol}`}
                  description="Persisted simulated trades and rejected entries appear here."
                />
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Signal Time</TableHead>
                      <TableHead>Dir</TableHead>
                      <TableHead>Outcome</TableHead>
                      <TableHead className="text-right">Net P&L</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {recentJournal.data.items.slice(0, 6).map((j) => (
                      <TableRow key={j.id}>
                        <TableCell className="font-mono">
                          {formatDisplayTimestamp(j.signal_timestamp, tzMode)}
                        </TableCell>
                        <TableCell>{j.direction}</TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              j.outcome === "WIN"
                                ? "bullish"
                                : j.outcome === "LOSS"
                                  ? "bearish"
                                  : "neutral"
                            }
                          >
                            {j.outcome}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {j.net_pnl}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )
            ) : recentBacktests.isLoading ? (
              <SkeletonTable rows={4} />
            ) : recentBacktests.isError ? (
              <ErrorState
                error={recentBacktests.error}
                onRetry={() => void recentBacktests.refetch()}
              />
            ) : !recentBacktests.data || recentBacktests.data.items.length === 0 ? (
              <EmptyState
                title={`No backtest runs for ${symbol}`}
                description="Historical backtest runs will render here once stored."
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Run Key</TableHead>
                    <TableHead className="text-right">Trades</TableHead>
                    <TableHead className="text-right">Net P&L</TableHead>
                    <TableHead className="text-right">Max DD</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {recentBacktests.data.items.slice(0, 6).map((r) => (
                    <TableRow key={r.id}>
                      <TableCell className="font-mono font-medium">
                        {r.run_key}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {r.executed_trades}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {r.net_pnl}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {r.max_drawdown}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
