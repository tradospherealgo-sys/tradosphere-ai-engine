import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Play, ShieldCheck, XCircle } from "lucide-react";
import { apiClient } from "@/api/client";
import {
  queryKeys,
  useChartAnalysisQuery,
  useDailyPivotsQuery,
  useDatabaseHealthQuery,
  useHistoricalCandlesQuery,
  useMarketDataHealthQuery,
  useMonitoringStatusQuery,
  usePaperAccountQuery,
  usePaperFillsQuery,
  usePaperOrdersQuery,
  usePaperPositionsQuery,
} from "@/api/hooks";
import type { PaperExecutionOutcome } from "@/api/types";
import {
  DEFAULT_OVERLAY_CONFIG,
  type ChartOverlayConfig,
} from "@/lib/chartAdapters";
import { deriveMarketSnapshot } from "@/lib/marketDerived";
import {
  formatDisplayTimestamp,
  formatPriceAdaptive,
  type TimezoneDisplay,
} from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace";
import { ChartToolbar } from "@/components/chart/ChartToolbar";
import {
  LightweightCandleChart,
  type LightweightCandleChartHandle,
} from "@/components/chart/LightweightCandleChart";
import { OverlayLegend } from "@/components/chart/OverlayLegend";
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
import {
  EmptyState,
  ErrorState,
  LoadingState,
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

export default function TradingTerminalPage() {
  const { symbol, setSymbol, resolution, setResolution, defaultInstruments } =
    useWorkspace();
  const chartRef = useRef<LightweightCandleChartHandle | null>(null);

  const [autoRefresh, setAutoRefresh] = useState(true);
  const [tzMode, setTzMode] = useState<TimezoneDisplay>("utc");
  const [candleTab, setCandleTab] = useState<"confirmed" | "provisional" | "history">(
    "confirmed",
  );
  const [ledgerTab, setLedgerTab] = useState<"open" | "closed" | "orders" | "fills">(
    "open",
  );
  const [orderStatusFilter, setOrderStatusFilter] = useState<"ALL" | "FILLED" | "REJECTED">(
    "ALL",
  );
  const [overlays, setOverlays] = useState<ChartOverlayConfig>(
    DEFAULT_OVERLAY_CONFIG,
  );

  const pollInterval = autoRefresh ? 10_000 : false;
  const queryClient = useQueryClient();
  const dbHealth = useDatabaseHealthQuery();
  const dbConnected = Boolean(dbHealth.data?.enabled && dbHealth.data?.connected);
  const marketHealth = useMarketDataHealthQuery(pollInterval);
  const analysis = useChartAnalysisQuery(
    symbol,
    resolution,
    overlays.includeProvisional,
    pollInterval,
  );
  const historyCandles = useHistoricalCandlesQuery(
    symbol,
    resolution,
    50,
    0,
    dbConnected && candleTab === "history",
  );
  const dailyPivots = useDailyPivotsQuery(symbol);
  const paperAccount = usePaperAccountQuery(pollInterval);
  const openPositions = usePaperPositionsQuery("OPEN", undefined, pollInterval);
  const closedPositions = usePaperPositionsQuery("CLOSED", symbol, false);
  const paperOrders = usePaperOrdersQuery(
    symbol,
    50,
    0,
    orderStatusFilter === "ALL" ? undefined : orderStatusFilter,
  );
  const paperFills = usePaperFillsQuery(50, 0);
  const monitorStatus = useMonitoringStatusQuery();

  const [orderDirection, setOrderDirection] = useState<"LONG" | "SHORT">("LONG");
  const [orderEntry, setOrderEntry] = useState("");
  const [orderStop, setOrderStop] = useState("");
  const [orderTarget, setOrderTarget] = useState("");
  const [orderQty, setOrderQty] = useState("");
  const [orderFeedback, setOrderFeedback] = useState<PaperExecutionOutcome | null>(null);
  const [evaluateMsg, setEvaluateMsg] = useState<string | null>(null);

  const paperOrderMutation = useMutation({
    mutationFn: () =>
      apiClient.submitManualPaperOrder({
        symbol,
        direction: orderDirection,
        entry_price: Number(orderEntry),
        stop_loss: Number(orderStop),
        targets: [Number(orderTarget)],
        requested_quantity: orderQty.trim() ? Number(orderQty) : undefined,
      }),
    onMutate: () => {
      setOrderFeedback(null);
    },
    onSuccess: (res) => {
      setOrderFeedback(res);
      void queryClient.invalidateQueries({ queryKey: queryKeys.paperAccount });
      void queryClient.invalidateQueries({ queryKey: ["paper", "positions"] });
      void queryClient.invalidateQueries({ queryKey: ["paper", "orders"] });
      void queryClient.invalidateQueries({ queryKey: ["paper", "fills"] });
      void queryClient.invalidateQueries({ queryKey: ["risk", "events"] });
    },
  });

  const closePosMutation = useMutation({
    mutationFn: (positionId: string) =>
      apiClient.closePaperPosition(positionId, { reason: "TERMINAL_MANUAL_CLOSE" }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.paperAccount });
      void queryClient.invalidateQueries({ queryKey: ["paper", "positions"] });
      void queryClient.invalidateQueries({ queryKey: ["paper", "orders"] });
      void queryClient.invalidateQueries({ queryKey: ["paper", "fills"] });
    },
  });

  const evaluateNowMutation = useMutation({
    mutationFn: () =>
      apiClient.triggerMonitoringEvaluate({
        symbol,
        trigger_timeframe: resolution,
        force: true,
      }),
    onMutate: () => {
      setEvaluateMsg(null);
    },
    onSuccess: (res) => {
      const setupDir =
        typeof res.setup?.direction === "string" ? res.setup.direction : "NO_TRADE";
      const reasons = Array.isArray(res.setup?.rejection_reasons)
        ? (res.setup.rejection_reasons as string[])
        : [];
      setEvaluateMsg(
        res.evaluated
          ? `Evaluated ${symbol} (${resolution}): ${setupDir}` +
              (reasons.length > 0 ? ` — ${reasons[0]}` : "")
          : `No new confirmed ${resolution} candle to evaluate for ${symbol}.`,
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.monitoringStatus });
      void queryClient.invalidateQueries({ queryKey: queryKeys.paperAccount });
      void queryClient.invalidateQueries({ queryKey: ["paper", "positions"] });
      void queryClient.invalidateQueries({ queryKey: ["paper", "orders"] });
      void queryClient.invalidateQueries({ queryKey: ["market-data", "chart-analysis"] });
      void queryClient.invalidateQueries({ queryKey: ["strategy", "signals"] });
    },
  });

  const resetPaperError = paperOrderMutation.reset;
  const resetEvaluateError = evaluateNowMutation.reset;
  useEffect(() => {
    setOrderEntry("");
    setOrderStop("");
    setOrderTarget("");
    setOrderQty("");
    setOrderFeedback(null);
    setEvaluateMsg(null);
    resetPaperError();
    resetEvaluateError();
  }, [symbol, resetPaperError, resetEvaluateError]);

  function handlePaperOrderSubmit(e: FormEvent) {
    e.preventDefault();
    if (!orderEntry || !orderStop || !orderTarget) return;
    paperOrderMutation.mutate();
  }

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
    () =>
      deriveMarketSnapshot(
        analysis.data
          ? {
              symbol: analysis.data.symbol,
              resolution: analysis.data.resolution,
              confirmed_candles: analysis.data.confirmed_candles,
              provisional_candles: analysis.data.provisional_candles,
              pending_confirmation: analysis.data.pending_confirmation,
              missing_timestamps: analysis.data.missing_timestamps,
            }
          : undefined,
        activeFeed,
      ),
    [analysis.data, activeFeed],
  );

  const toggleOverlay = (key: keyof ChartOverlayConfig) => {
    setOverlays((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const confirmedRows = useMemo(
    () => [...(analysis.data?.confirmed_candles ?? [])].reverse().slice(0, 25),
    [analysis.data],
  );
  const provisionalRows = useMemo(
    () => [...(analysis.data?.provisional_candles ?? [])].reverse(),
    [analysis.data],
  );

  const hasChartBars =
    (analysis.data?.confirmed_candles?.length ?? 0) > 0 ||
    (overlays.includeProvisional &&
      (analysis.data?.provisional_candles?.length ?? 0) > 0);

  return (
    <PageContainer
      title={`Trading Terminal — ${symbol}`}
      description="Interactive candlestick charts with confirmed swings, liquidity sweeps, EMA 9, Fibonacci levels, and persisted setups."
    >
      <ChartToolbar
        symbol={symbol}
        onSymbolChange={setSymbol}
        instrumentOptions={instrumentOptions}
        resolution={resolution}
        onResolutionChange={setResolution}
        overlays={overlays}
        onToggleOverlay={toggleOverlay}
        timezoneMode={tzMode}
        onToggleTimezone={() =>
          setTzMode((m) => (m === "utc" ? "local" : "utc"))
        }
        autoRefresh={autoRefresh}
        onToggleAutoRefresh={() => setAutoRefresh((v) => !v)}
        onResetView={() => chartRef.current?.resetView()}
        onManualSync={() => {
          void marketHealth.refetch();
          void analysis.refetch();
          void dailyPivots.refetch();
        }}
      />

      {snapshot.warnings.length > 0 ? (
        <div
          role="status"
          className="flex items-start gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--status-warning-soft)] px-3.5 py-2.5 text-xs text-[var(--status-warning)]"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="space-y-0.5">
            {snapshot.warnings.map((w, idx) => (
              <div key={idx}>{w}</div>
            ))}
          </div>
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-12">
        <div className="space-y-3 xl:col-span-9">
          <Card>
            <CardContent className="p-3 sm:p-4">
              {analysis.isLoading ? (
                <SkeletonTable rows={8} />
              ) : analysis.isError ? (
                <ErrorState
                  error={analysis.error}
                  onRetry={() => void analysis.refetch()}
                />
              ) : !analysis.data || !hasChartBars ? (
                <EmptyState
                  title={`No chart candles available for ${symbol} (${resolution.toUpperCase()})`}
                  badgeLabel="Zero synthetic candles rendered"
                  description="Start MarketDataService or hydrate confirmed historical candles to render interactive charts and deterministic strategy overlays."
                />
              ) : (
                <LightweightCandleChart
                  ref={chartRef}
                  symbol={symbol}
                  resolution={resolution}
                  analysis={analysis.data}
                  pivots={dailyPivots.data?.pivots ?? null}
                  overlays={overlays}
                  timezoneMode={tzMode}
                />
              )}
            </CardContent>
          </Card>

          <OverlayLegend
            analysis={analysis.data}
            dailyPivots={dailyPivots.data}
            overlays={overlays}
            timezoneMode={tzMode}
          />
        </div>

        <Card className="xl:col-span-3">
          <CardHeader>
            <CardTitle>Stream & Safety Telemetry</CardTitle>
            <CardDescription>
              Paper-only virtual execution. Real exchange order routing is permanently disabled.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-2.5 text-xs">
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Freshness</span>
              <Badge
                data-testid="terminal-freshness-badge"
                variant={
                  snapshot.freshness === "healthy"
                    ? "bullish"
                    : snapshot.freshness === "stale"
                      ? "bearish"
                      : "warning"
                }
              >
                {snapshot.freshness}
              </Badge>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Confirmed Close</span>
              <span className="font-mono font-semibold">
                {formatPriceAdaptive(snapshot.latestConfirmed?.close)}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Provisional WS</span>
              <span className="font-mono font-semibold text-[var(--status-warning)]">
                {formatPriceAdaptive(snapshot.latestProvisional?.close)}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Confirmed Bars</span>
              <span className="font-mono tabular-nums">
                {analysis.data?.confirmed_candles.length ?? 0}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">EMA 9 Status</span>
              <Badge variant={analysis.data?.ema_ready ? "bullish" : "warning"}>
                {analysis.data?.ema_ready ? "Ready" : "Insufficient"}
              </Badge>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Pending Confirm</span>
              <span className="font-mono tabular-nums">
                {snapshot.pendingCount}
              </span>
            </div>
            <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2">
              <span className="text-[var(--text-secondary)]">Missing Bars</span>
              <span className="font-mono tabular-nums">
                {snapshot.missingCount}
              </span>
            </div>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>
                OHLCV Stream Ledger ({symbol} · {resolution.toUpperCase()})
              </CardTitle>
              <CardDescription>
                Finalized REST-confirmed bars are separated from provisional WebSocket updates.
              </CardDescription>
            </div>
            <div className="flex items-center gap-1 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-0.5">
              <Button
                size="sm"
                variant={candleTab === "confirmed" ? "default" : "ghost"}
                onClick={() => setCandleTab("confirmed")}
                className="h-7 px-3 text-xs"
              >
                Confirmed ({confirmedRows.length})
              </Button>
              <Button
                size="sm"
                variant={candleTab === "provisional" ? "default" : "ghost"}
                onClick={() => setCandleTab("provisional")}
                className="h-7 px-3 text-xs"
              >
                Provisional WS ({provisionalRows.length})
              </Button>
              <Button
                size="sm"
                variant={candleTab === "history" ? "default" : "ghost"}
                onClick={() => setCandleTab("history")}
                className="h-7 px-3 text-xs"
              >
                {historyCandles.data ? `DB History (${historyCandles.data.total})` : "DB History"}
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {candleTab === "history" ? (
            !dbConnected ? (
              <EmptyState
                title="PostgreSQL history unavailable"
                description="Connect PostgreSQL to inspect persisted OHLCV rows from /market-data/history."
              />
            ) : historyCandles.isLoading ? (
              <SkeletonTable rows={4} />
            ) : historyCandles.isError ? (
              <ErrorState
                error={historyCandles.error}
                onRetry={() => void historyCandles.refetch()}
              />
            ) : (historyCandles.data?.items?.length ?? 0) === 0 ? (
              <EmptyState
                title={`No persisted ${resolution.toUpperCase()} rows for ${symbol}`}
                description="Confirmed candles saved to PostgreSQL appear here."
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Open Time</TableHead>
                    <TableHead>Source</TableHead>
                    <TableHead>Status</TableHead>
                    <TableHead className="text-right">Open</TableHead>
                    <TableHead className="text-right">High</TableHead>
                    <TableHead className="text-right">Low</TableHead>
                    <TableHead className="text-right">Close</TableHead>
                    <TableHead className="text-right">Volume</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(historyCandles.data?.items ?? []).slice(0, 12).map((c) => (
                    <TableRow key={c.id}>
                      <TableCell className="font-mono">
                        {formatDisplayTimestamp(c.open_time, tzMode)}
                      </TableCell>
                      <TableCell className="font-mono text-[11px]">{c.source}</TableCell>
                      <TableCell>
                        <Badge variant={c.is_complete ? "bullish" : "warning"}>
                          {c.is_complete ? "Confirmed" : "Provisional"}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right font-mono">{c.open}</TableCell>
                      <TableCell className="text-right font-mono">{c.high}</TableCell>
                      <TableCell className="text-right font-mono">{c.low}</TableCell>
                      <TableCell className="text-right font-mono">{c.close}</TableCell>
                      <TableCell className="text-right font-mono">{c.volume}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )
          ) : analysis.isLoading ? (
            <SkeletonTable rows={4} />
          ) : analysis.isError ? (
            <ErrorState
              error={analysis.error}
              onRetry={() => void analysis.refetch()}
            />
          ) : (candleTab === "confirmed" ? confirmedRows : provisionalRows).length ===
            0 ? (
            <EmptyState
              title={`No ${candleTab} candles buffered for ${symbol} (${resolution.toUpperCase()})`}
              description={
                candleTab === "confirmed"
                  ? "Confirmed candles appear after bar close and REST backfill confirmation."
                  : "Provisional candles appear when active WebSocket candlestick frames arrive."
              }
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Open Time</TableHead>
                  <TableHead>Close Time</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="text-right">Open</TableHead>
                  <TableHead className="text-right">High</TableHead>
                  <TableHead className="text-right">Low</TableHead>
                  <TableHead className="text-right">Close</TableHead>
                  <TableHead className="text-right">Volume</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(candleTab === "confirmed" ? confirmedRows : provisionalRows).map(
                  (c) => (
                    <TableRow key={`${c.timestamp}-${String(c.is_complete)}`}>
                      <TableCell className="font-mono">
                        {formatDisplayTimestamp(c.timestamp, tzMode)}
                      </TableCell>
                      <TableCell className="font-mono">
                        {formatDisplayTimestamp(c.close_time, tzMode)}
                      </TableCell>
                      <TableCell>
                        <Badge variant={c.is_complete ? "bullish" : "warning"}>
                          {c.is_complete ? "Confirmed" : "Provisional"}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {formatPriceAdaptive(c.open)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {formatPriceAdaptive(c.high)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {formatPriceAdaptive(c.low)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {formatPriceAdaptive(c.close)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {c.volume}
                      </TableCell>
                    </TableRow>
                  ),
                )}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {/* Paper Execution, Risk Gate & Open Positions */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-5">
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <div>
                <CardTitle className="flex items-center gap-2">
                  <ShieldCheck className="h-4 w-4 text-[var(--accent-primary)]" />
                  Paper Order Ticket ({symbol})
                </CardTitle>
                <CardDescription>
                  Virtual simulation only. Validated by deterministic risk engine before fill.
                </CardDescription>
              </div>
              <Badge variant="warning">PAPER ONLY</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {paperAccount.isError ? (
              <ErrorState
                error={paperAccount.error}
                title="Paper Account Unavailable"
                onRetry={() => void paperAccount.refetch()}
              />
            ) : paperAccount.data ? (
              <div className="grid grid-cols-3 gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5 text-xs">
                <div>
                  <div className="text-[10px] text-[var(--text-muted)]">Equity</div>
                  <div className="font-mono font-semibold tabular-nums">
                    {paperAccount.data.equity}
                  </div>
                </div>
                <div>
                  <div className="text-[10px] text-[var(--text-muted)]">Cash</div>
                  <div className="font-mono font-semibold tabular-nums">
                    {paperAccount.data.cash_balance}
                  </div>
                </div>
                <div>
                  <div className="text-[10px] text-[var(--text-muted)]">Daily P&L</div>
                  <div className="font-mono font-semibold tabular-nums">
                    {paperAccount.data.daily_realized_pnl}
                  </div>
                </div>
              </div>
            ) : null}

            <form onSubmit={handlePaperOrderSubmit} className="space-y-2.5 text-xs">
              <div className="grid grid-cols-2 gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant={orderDirection === "LONG" ? "default" : "outline"}
                  onClick={() => setOrderDirection("LONG")}
                >
                  LONG
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={orderDirection === "SHORT" ? "default" : "outline"}
                  onClick={() => setOrderDirection("SHORT")}
                >
                  SHORT
                </Button>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label htmlFor="ticket-entry" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Entry Price
                  </label>
                  <input
                    id="ticket-entry"
                    type="number"
                    step="any"
                    required
                    value={orderEntry}
                    onChange={(e) => setOrderEntry(e.target.value)}
                    placeholder={
                      snapshot.latestConfirmed
                        ? String(snapshot.latestConfirmed.close)
                        : "Entry"
                    }
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <label htmlFor="ticket-stop" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Stop Loss
                  </label>
                  <input
                    id="ticket-stop"
                    type="number"
                    step="any"
                    required
                    value={orderStop}
                    onChange={(e) => setOrderStop(e.target.value)}
                    placeholder="Stop Loss"
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <label htmlFor="ticket-target" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Target (TP1)
                  </label>
                  <input
                    id="ticket-target"
                    type="number"
                    step="any"
                    required
                    value={orderTarget}
                    onChange={(e) => setOrderTarget(e.target.value)}
                    placeholder="Target"
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
                <div>
                  <label htmlFor="ticket-qty" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Qty (optional, auto-sized)
                  </label>
                  <input
                    id="ticket-qty"
                    type="number"
                    step="any"
                    value={orderQty}
                    onChange={(e) => setOrderQty(e.target.value)}
                    placeholder="Auto risk size"
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Button type="submit" size="sm" disabled={paperOrderMutation.isPending}>
                  {paperOrderMutation.isPending ? "Simulating..." : "Simulate Paper Order"}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => evaluateNowMutation.mutate()}
                  disabled={evaluateNowMutation.isPending}
                >
                  <Play className="mr-1 h-3 w-3" />
                  {evaluateNowMutation.isPending ? "Evaluating..." : "Evaluate Strategy Now"}
                </Button>
              </div>
            </form>

            {orderFeedback ? (
              <div
                className={`rounded-[var(--radius-md)] border px-3 py-2 text-xs ${
                  orderFeedback.executed
                    ? "border-[var(--market-bullish-border)] bg-[var(--market-bullish-soft)]"
                    : "border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)]"
                }`}
              >
                <div className="font-medium">{orderFeedback.message}</div>
              </div>
            ) : null}
            {paperOrderMutation.isError ? (
              <ErrorState error={paperOrderMutation.error} title="Paper Order Error" />
            ) : null}
            {evaluateMsg ? (
              <p className="text-xs text-[var(--text-secondary)]">{evaluateMsg}</p>
            ) : null}
            {evaluateNowMutation.isError ? (
              <ErrorState error={evaluateNowMutation.error} title="Strategy Evaluation Error" />
            ) : null}
          </CardContent>
        </Card>

        <Card className="lg:col-span-7">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>
                  Paper Positions, Orders & Fills ({openPositions.data?.total ?? 0} open)
                </CardTitle>
                <CardDescription>
                  Monitor virtual positions, closed history, paper order ledger, fills, and strategy monitor telemetry.
                </CardDescription>
              </div>
              {monitorStatus.data ? (
                <Badge variant={monitorStatus.data.is_running ? "bullish" : "neutral"}>
                  Monitor: {monitorStatus.data.is_running ? "Active" : "Standby"} (
                  {monitorStatus.data.evaluations_total} evals)
                </Badge>
              ) : null}
            </div>
            <div className="flex flex-wrap items-center gap-1 pt-2">
              {(
                [
                  ["open", `Open (${openPositions.data?.total ?? 0})`],
                  ["closed", `Closed (${closedPositions.data?.total ?? 0})`],
                  ["orders", `Orders (${paperOrders.data?.total ?? 0})`],
                  ["fills", `Fills (${paperFills.data?.total ?? 0})`],
                ] as const
              ).map(([tabKey, label]) => (
                <Button
                  key={tabKey}
                  type="button"
                  size="sm"
                  variant={ledgerTab === tabKey ? "default" : "outline"}
                  onClick={() => setLedgerTab(tabKey)}
                  className="h-7 px-2.5 text-xs"
                >
                  {label}
                </Button>
              ))}
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {ledgerTab === "open" ? (
              openPositions.isLoading ? (
                <LoadingState label="Loading open paper positions..." />
              ) : openPositions.isError ? (
                <ErrorState
                  error={openPositions.error}
                  title="Open Paper Positions Unavailable"
                  onRetry={() => void openPositions.refetch()}
                />
              ) : !openPositions.data || openPositions.data.items.length === 0 ? (
                <EmptyState
                  title="No open paper positions"
                  description="Simulated entries from autonomous strategy evaluation or manual paper tickets appear here."
                />
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Symbol</TableHead>
                      <TableHead>Side</TableHead>
                      <TableHead className="text-right">Qty</TableHead>
                      <TableHead className="text-right">Entry</TableHead>
                      <TableHead className="text-right">SL</TableHead>
                      <TableHead className="text-right">Unrlzd P&L</TableHead>
                      <TableHead className="text-right">Action</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {openPositions.data.items.map((pos) => (
                      <TableRow key={pos.id}>
                        <TableCell className="font-mono font-medium">{pos.symbol}</TableCell>
                        <TableCell>
                          <Badge variant={pos.side === "LONG" ? "bullish" : "bearish"}>
                            {pos.side}
                          </Badge>
                        </TableCell>
                        <TableCell className="text-right font-mono">{pos.remaining_quantity}</TableCell>
                        <TableCell className="text-right font-mono">{pos.entry_price}</TableCell>
                        <TableCell className="text-right font-mono">{pos.stop_loss}</TableCell>
                        <TableCell className="text-right font-mono">{pos.unrealized_pnl}</TableCell>
                        <TableCell className="text-right">
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={closePosMutation.isPending}
                            onClick={() => closePosMutation.mutate(pos.id)}
                          >
                            <XCircle className="mr-1 h-3 w-3" />
                            {closePosMutation.isPending ? "Closing..." : "Close"}
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )
            ) : ledgerTab === "closed" ? (
              closedPositions.isLoading ? (
                <LoadingState label="Loading closed paper positions..." />
              ) : closedPositions.isError ? (
                <ErrorState
                  error={closedPositions.error}
                  title="Closed Paper Positions Unavailable"
                  onRetry={() => void closedPositions.refetch()}
                />
              ) : (closedPositions.data?.items?.length ?? 0) === 0 ? (
                <EmptyState
                  title={`No closed paper positions for ${symbol}`}
                  description="Closed or reset paper positions appear here with realized P&L and R-multiple."
                />
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Symbol</TableHead>
                      <TableHead>Side</TableHead>
                      <TableHead className="text-right">Qty</TableHead>
                      <TableHead className="text-right">Entry</TableHead>
                      <TableHead className="text-right">Realized P&L</TableHead>
                      <TableHead className="text-right">R</TableHead>
                      <TableHead>Reason</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {(closedPositions.data?.items ?? []).map((pos) => (
                      <TableRow key={pos.id}>
                        <TableCell className="font-mono font-medium">{pos.symbol}</TableCell>
                        <TableCell>{pos.side}</TableCell>
                        <TableCell className="text-right font-mono">{pos.initial_quantity}</TableCell>
                        <TableCell className="text-right font-mono">{pos.entry_price}</TableCell>
                        <TableCell className="text-right font-mono">{pos.realized_pnl}</TableCell>
                        <TableCell className="text-right font-mono">{pos.realized_r ?? "—"}</TableCell>
                        <TableCell className="font-mono text-[11px]">{pos.exit_reason ?? "CLOSED"}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )
            ) : ledgerTab === "orders" ? (
              <div className="space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="text-[var(--text-muted)]">
                    Instrument: <span className="font-mono text-[var(--text-primary)]">{symbol}</span>
                  </span>
                  <div className="flex items-center gap-1">
                    {(["ALL", "FILLED", "REJECTED"] as const).map((st) => (
                      <Button
                        key={st}
                        type="button"
                        size="sm"
                        variant={orderStatusFilter === st ? "default" : "outline"}
                        className="h-6 px-2 text-[11px]"
                        onClick={() => setOrderStatusFilter(st)}
                      >
                        {st === "ALL" ? "All Statuses" : st}
                      </Button>
                    ))}
                  </div>
                </div>
                {paperOrders.isLoading ? (
                  <LoadingState label="Loading paper order ledger..." />
                ) : paperOrders.isError ? (
                  <ErrorState
                    error={paperOrders.error}
                    title="Paper Orders Unavailable"
                    onRetry={() => void paperOrders.refetch()}
                  />
                ) : (paperOrders.data?.items?.length ?? 0) === 0 ? (
                  <EmptyState
                    title={`No paper orders for ${symbol}`}
                    description="Submitted approved and risk-rejected virtual orders appear here."
                  />
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Created</TableHead>
                        <TableHead>Side</TableHead>
                        <TableHead>Status</TableHead>
                        <TableHead className="text-right">Qty</TableHead>
                        <TableHead className="text-right">Fill Price</TableHead>
                        <TableHead>Detail</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {(paperOrders.data?.items ?? []).slice(0, 20).map((ord) => (
                        <TableRow key={ord.id}>
                          <TableCell className="font-mono">
                            {formatDisplayTimestamp(ord.created_at, tzMode)}
                          </TableCell>
                          <TableCell>{ord.side}</TableCell>
                          <TableCell>
                            <Badge variant={ord.status === "FILLED" ? "bullish" : "bearish"}>
                              {ord.status}
                            </Badge>
                          </TableCell>
                          <TableCell className="text-right font-mono">{ord.filled_quantity}</TableCell>
                          <TableCell className="text-right font-mono">{ord.avg_fill_price ?? ord.limit_price ?? "—"}</TableCell>
                          <TableCell className="max-w-[200px] truncate text-[11px] text-[var(--text-secondary)]">
                            {ord.rejection_reason ?? ord.role}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </div>
            ) : paperFills.isLoading ? (
              <LoadingState label="Loading paper fill ledger..." />
            ) : paperFills.isError ? (
              <ErrorState
                error={paperFills.error}
                title="Paper Fills Unavailable"
                onRetry={() => void paperFills.refetch()}
              />
            ) : (paperFills.data?.items?.length ?? 0) === 0 ? (
              <EmptyState
                title="No simulated fills recorded"
                description="Entry, partial, and final paper fills appear here."
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Time</TableHead>
                    <TableHead>Role</TableHead>
                    <TableHead>Side</TableHead>
                    <TableHead className="text-right">Price</TableHead>
                    <TableHead className="text-right">Qty</TableHead>
                    <TableHead className="text-right">Fee</TableHead>
                    <TableHead className="text-right">P&L</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(paperFills.data?.items ?? []).slice(0, 20).map((f) => (
                    <TableRow key={f.id}>
                      <TableCell className="font-mono">
                        {formatDisplayTimestamp(f.fill_timestamp, tzMode)}
                      </TableCell>
                      <TableCell className="font-mono text-[11px]">{f.fill_role}</TableCell>
                      <TableCell>{f.side}</TableCell>
                      <TableCell className="text-right font-mono">{f.fill_price}</TableCell>
                      <TableCell className="text-right font-mono">{f.quantity}</TableCell>
                      <TableCell className="text-right font-mono">{f.fee_amount}</TableCell>
                      <TableCell className="text-right font-mono">{f.realized_pnl}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
            {closePosMutation.isError ? (
              <ErrorState error={closePosMutation.error} title="Failed to Close Position" />
            ) : null}
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
