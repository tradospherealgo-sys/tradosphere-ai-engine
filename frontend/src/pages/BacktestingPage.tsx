import { useEffect, useMemo, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Play, ShieldAlert } from "lucide-react";
import { apiClient } from "@/api/client";
import {
  useBacktestRunsQuery,
  useDatabaseHealthQuery,
  useMarketDataHealthQuery,
} from "@/api/hooks";
import type { BacktestRunDetailResponse, SupportedResolution } from "@/api/types";
import { formatDecimalMetric, formatUtcTimestamp, formatWinRatePercent } from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace";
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
  LoadingState,
  PersistenceUnavailableState,
} from "@/components/ui/state-panel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

const RESOLUTIONS: SupportedResolution[] = ["5m", "15m", "1h", "4h"];

export default function BacktestingPage() {
  const queryClient = useQueryClient();
  const { symbol, resolution, defaultInstruments } = useWorkspace();
  const dbHealth = useDatabaseHealthQuery();
  const marketHealth = useMarketDataHealthQuery();
  const dbEnabled = Boolean(dbHealth.data?.enabled && dbHealth.data?.connected);

  const instrumentOptions = useMemo(() => {
    const subscribed = marketHealth.data?.exchange_connectivity.subscribed_symbols ?? [];
    return Array.from(new Set([...defaultInstruments, ...subscribed, symbol]));
  }, [defaultInstruments, marketHealth.data, symbol]);

  const [btSymbol, setBtSymbol] = useState(symbol);
  const runs = useBacktestRunsQuery(btSymbol, 25, 0, dbEnabled);
  const [btTf, setBtTf] = useState<SupportedResolution>(resolution);
  const [lookbackDays, setLookbackDays] = useState("7");
  const [initialCapital, setInitialCapital] = useState("10000");
  const [notional, setNotional] = useState("1000");
  const [feeRate, setFeeRate] = useState("0.0005");
  const [slippageBps, setSlippageBps] = useState("5");
  const [trainRatio, setTrainRatio] = useState("0.7");
  const [selectedDetail, setSelectedDetail] = useState<BacktestRunDetailResponse | null>(
    null,
  );

  useEffect(() => {
    setBtSymbol(symbol);
    setSelectedDetail(null);
  }, [symbol]);

  useEffect(() => {
    setBtTf(resolution);
  }, [resolution]);

  const runMutation = useMutation({
    mutationFn: () =>
      apiClient.runBacktest({
        symbol: btSymbol,
        trigger_timeframe: btTf,
        lookback_days: Number(lookbackDays),
        initial_capital: Number(initialCapital),
        position_notional: Number(notional),
        fee_rate: Number(feeRate),
        slippage_bps: Number(slippageBps),
        train_ratio: trainRatio.trim() ? Number(trainRatio) : null,
        fetch_missing_from_exchange: true,
      }),
    onSuccess: (detail) => {
      setSelectedDetail(detail);
      void queryClient.invalidateQueries({ queryKey: ["backtests", "runs"] });
      void queryClient.invalidateQueries({ queryKey: ["performance", "summary"] });
      void queryClient.invalidateQueries({ queryKey: ["journal", "entries"] });
    },
  });

  const detailMutation = useMutation({
    mutationFn: (runId: string) => apiClient.getBacktestRunDetail(runId),
    onSuccess: (detail) => setSelectedDetail(detail),
  });

  function handleRunSubmit(e: FormEvent) {
    e.preventDefault();
    runMutation.mutate();
  }

  return (
    <PageContainer
      title="Historical Backtesting"
      description="Reproducible zero-look-ahead backtest runs persisted with exact decimal accounting, out-of-sample splits, and configuration hashes."
    >
      <Card>
        <CardContent className="flex items-center gap-2 py-3 text-xs text-[var(--text-secondary)]">
          <ShieldAlert className="h-4 w-4 shrink-0 text-[var(--accent-primary)]" />
          <span>
            Historical or synthetic backtest profitability does{" "}
            <strong className="text-[var(--text-primary)]">not</strong> guarantee future
            performance. Ambiguous intrabar SL/TP hits conservatively resolve to stop-loss.
          </span>
        </CardContent>
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-4">
          <CardHeader>
            <CardTitle>Run Chronological Backtest</CardTitle>
            <CardDescription>
              Evaluates stored or Delta public historical candles with out-of-sample split.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleRunSubmit} className="space-y-2.5 text-xs">
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label htmlFor="bt-symbol" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Instrument
                  </label>
                  <Select
                    id="bt-symbol"
                    value={btSymbol}
                    onChange={(e) => {
                      setBtSymbol(e.target.value);
                      setSelectedDetail(null);
                      runMutation.reset();
                      detailMutation.reset();
                    }}
                  >
                    {instrumentOptions.map((sym) => (
                      <option key={sym} value={sym}>
                        {sym}
                      </option>
                    ))}
                  </Select>
                </div>
                <div>
                  <label htmlFor="bt-tf" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Timeframe
                  </label>
                  <Select
                    id="bt-tf"
                    value={btTf}
                    onChange={(e) => setBtTf(e.target.value as SupportedResolution)}
                  >
                    {RESOLUTIONS.map((tf) => (
                      <option key={tf} value={tf}>
                        {tf}
                      </option>
                    ))}
                  </Select>
                </div>
                <div>
                  <label htmlFor="bt-lookback" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Lookback (Days)
                  </label>
                  <input
                    id="bt-lookback"
                    type="number"
                    min={2}
                    max={365}
                    value={lookbackDays}
                    onChange={(e) => setLookbackDays(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="bt-train-ratio" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    OOS Train Ratio
                  </label>
                  <input
                    id="bt-train-ratio"
                    type="number"
                    step="0.05"
                    min={0.1}
                    max={0.9}
                    value={trainRatio}
                    onChange={(e) => setTrainRatio(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="bt-capital" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Initial Capital
                  </label>
                  <input
                    id="bt-capital"
                    type="number"
                    step="any"
                    value={initialCapital}
                    onChange={(e) => setInitialCapital(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="bt-notional" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Position Notional
                  </label>
                  <input
                    id="bt-notional"
                    type="number"
                    step="any"
                    value={notional}
                    onChange={(e) => setNotional(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="bt-fee" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Fee Rate
                  </label>
                  <input
                    id="bt-fee"
                    type="number"
                    step="0.0001"
                    value={feeRate}
                    onChange={(e) => setFeeRate(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="bt-slip" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Slippage (bps)
                  </label>
                  <input
                    id="bt-slip"
                    type="number"
                    step="0.5"
                    value={slippageBps}
                    onChange={(e) => setSlippageBps(e.target.value)}
                    className="h-8 w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 text-xs font-mono"
                  />
                </div>
              </div>
              <Button type="submit" disabled={runMutation.isPending}>
                <Play className="mr-1.5 h-3.5 w-3.5" />
                {runMutation.isPending ? "Running Backtest..." : "Execute Backtest"}
              </Button>
            </form>
            {runMutation.isError ? (
              <div className="mt-3">
                <ErrorState error={runMutation.error} title="Backtest Failed" />
              </div>
            ) : null}
          </CardContent>
        </Card>

        <Card className="lg:col-span-8">
          <CardHeader>
            <div className="flex items-center justify-between">
              <div>
                <CardTitle>Backtest Runs ({symbol})</CardTitle>
                <CardDescription>
                  Click any persisted run to inspect OOS diagnostics and metrics.
                </CardDescription>
              </div>
              <Badge variant="neutral">Zero Look-Ahead</Badge>
            </div>
          </CardHeader>
          <CardContent>
            {dbHealth.isLoading ? (
              <LoadingState label="Checking PostgreSQL readiness..." />
            ) : dbHealth.isError ? (
              <ErrorState error={dbHealth.error} onRetry={() => void dbHealth.refetch()} />
            ) : !dbHealth.data?.enabled || !dbHealth.data?.connected ? (
              <PersistenceUnavailableState
                status={dbHealth.data?.status ?? "unavailable"}
                description={
                  dbHealth.data?.enabled
                    ? `PostgreSQL is currently unavailable (${dbHealth.data.last_error ?? dbHealth.data.status}). Historical runs cannot be loaded until connectivity recovers.`
                    : "Enable PostgreSQL persistence to retrieve historical backtest runs."
                }
              />
            ) : runs.isLoading ? (
              <LoadingState label="Loading persisted backtest runs..." />
            ) : runs.isError ? (
              <ErrorState error={runs.error} onRetry={() => void runs.refetch()} />
            ) : !runs.data || runs.data.items.length === 0 ? (
              <EmptyState
                title={`No backtest runs stored for ${symbol}`}
                description="Execute the deterministic backtest engine to inspect in-sample and out-of-sample metrics."
              />
            ) : (
              <>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Run Key</TableHead>
                      <TableHead>TF</TableHead>
                      <TableHead>Window Start</TableHead>
                      <TableHead className="text-right">Signals / Exec</TableHead>
                      <TableHead className="text-right">Win Rate</TableHead>
                      <TableHead className="text-right">PF</TableHead>
                      <TableHead className="text-right">Net P&L</TableHead>
                      <TableHead className="text-right">Max DD</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {runs.data.items.map((run) => (
                      <TableRow
                        key={run.id}
                        className="cursor-pointer"
                        onClick={() => detailMutation.mutate(run.id)}
                      >
                        <TableCell className="font-mono font-medium">
                          {run.run_key}
                        </TableCell>
                        <TableCell className="font-mono">{run.trigger_timeframe}</TableCell>
                        <TableCell className="font-mono">
                          {formatUtcTimestamp(run.evaluation_start)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {run.total_signals} / {run.executed_trades}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatWinRatePercent(run.win_rate)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {run.profit_factor !== null
                            ? formatDecimalMetric(run.profit_factor)
                            : "—"}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(run.net_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(run.max_drawdown)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {detailMutation.isPending ? (
                  <p className="mt-2 text-xs text-[var(--text-muted)]">
                    Loading backtest run details...
                  </p>
                ) : null}
                {detailMutation.isError ? (
                  <div className="mt-2">
                    <ErrorState
                      error={detailMutation.error}
                      title="Failed to Load Backtest Details"
                    />
                  </div>
                ) : null}
              </>
            )}
          </CardContent>
        </Card>
      </div>

      {selectedDetail ? (
        <Card>
          <CardHeader>
            <CardTitle className="font-mono">
              Run Detail: {selectedDetail.run_key}
            </CardTitle>
            <CardDescription>
              Config Hash: {selectedDetail.backtest_config_hash} · Rejected evals:{" "}
              {selectedDetail.rejected_evaluations}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-xs">
            <div className="grid gap-3 sm:grid-cols-4">
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] p-2.5">
                <div className="text-[var(--text-muted)]">Final Equity</div>
                <div className="font-mono text-sm font-semibold">
                  {formatDecimalMetric(selectedDetail.final_equity)}
                </div>
              </div>
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] p-2.5">
                <div className="text-[var(--text-muted)]">Net P&L</div>
                <div className="font-mono text-sm font-semibold">
                  {formatDecimalMetric(selectedDetail.net_pnl)}
                </div>
              </div>
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] p-2.5">
                <div className="text-[var(--text-muted)]">Win Rate / Avg R</div>
                <div className="font-mono text-sm font-semibold">
                  {formatWinRatePercent(selectedDetail.win_rate)} /{" "}
                  {selectedDetail.average_realized_r !== null
                    ? `${formatDecimalMetric(selectedDetail.average_realized_r)}R`
                    : "—"}
                </div>
              </div>
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] p-2.5">
                <div className="text-[var(--text-muted)]">OOS Split</div>
                <div className="font-mono text-sm font-semibold">
                  {selectedDetail.split_info ? "Train / Test Verified" : "Full Window"}
                </div>
              </div>
            </div>

            {selectedDetail.split_info && selectedDetail.overfitting_diagnostics ? (
              <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3 space-y-2">
                <div className="font-semibold text-[var(--text-primary)]">
                  Out-of-Sample & Overfitting Diagnostics (Train Ratio{" "}
                  {(selectedDetail.split_info.train_ratio * 100).toFixed(0)}%)
                </div>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-5 font-mono">
                  <div>
                    <span className="text-[var(--text-muted)] block text-[10px]">IS Trades</span>
                    {selectedDetail.overfitting_diagnostics.in_sample_executed_trades}
                  </div>
                  <div>
                    <span className="text-[var(--text-muted)] block text-[10px]">OOS Trades</span>
                    {selectedDetail.overfitting_diagnostics.out_of_sample_executed_trades}
                  </div>
                  <div>
                    <span className="text-[var(--text-muted)] block text-[10px]">Win Rate Delta</span>
                    {selectedDetail.overfitting_diagnostics.win_rate_delta !== null
                      ? `${(selectedDetail.overfitting_diagnostics.win_rate_delta * 100).toFixed(1)}pp`
                      : "—"}
                  </div>
                  <div>
                    <span className="text-[var(--text-muted)] block text-[10px]">Avg R Delta</span>
                    {selectedDetail.overfitting_diagnostics.average_r_delta !== null
                      ? `${selectedDetail.overfitting_diagnostics.average_r_delta.toFixed(2)}R`
                      : "—"}
                  </div>
                  <div>
                    <span className="text-[var(--text-muted)] block text-[10px]">PF Ratio</span>
                    {selectedDetail.overfitting_diagnostics.profit_factor_ratio !== null
                      ? `${selectedDetail.overfitting_diagnostics.profit_factor_ratio.toFixed(2)}x`
                      : "—"}
                  </div>
                </div>
                {selectedDetail.overfitting_diagnostics.risk_warnings.length > 0 ? (
                  <ul className="list-disc pl-4 space-y-0.5 text-[var(--status-warning)]">
                    {selectedDetail.overfitting_diagnostics.risk_warnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}

            {selectedDetail.validation_report?.issues &&
            selectedDetail.validation_report.issues.length > 0 ? (
              <div className="rounded-[var(--radius-md)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] p-3">
                <div className="font-semibold text-[var(--text-primary)] mb-1">
                  Historical Dataset Integrity Warnings
                </div>
                <ul className="list-disc pl-4 space-y-0.5 text-[var(--text-secondary)]">
                  {selectedDetail.validation_report.issues.map((issue, idx) => (
                    <li key={idx}>{issue}</li>
                  ))}
                </ul>
              </div>
            ) : null}
          </CardContent>
        </Card>
      ) : null}
    </PageContainer>
  );
}
