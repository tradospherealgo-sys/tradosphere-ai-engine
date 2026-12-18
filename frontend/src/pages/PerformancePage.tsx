import { useState } from "react";
import { usePerformanceSummaryQuery } from "@/api/hooks";
import { formatDecimalMetric, formatWinRatePercent } from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace";
import { PageContainer } from "@/components/layout/PageContainer";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { EmptyState, ErrorState, LoadingState } from "@/components/ui/state-panel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

export default function PerformancePage() {
  const { symbol } = useWorkspace();
  const [mode, setMode] = useState<"all" | "paper" | "backtest">("all");
  const [filterBySymbol, setFilterBySymbol] = useState(false);
  const perf = usePerformanceSummaryQuery(mode, filterBySymbol ? symbol : undefined);

  return (
    <PageContainer
      title="Performance Analytics"
      description="Portfolio win rate, profit factor, R-multiples, fees, slippage, and daily/cumulative P&L from persisted paper & backtest records."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="Execution Mode"
            value={mode}
            onChange={(e) => setMode(e.target.value as "all" | "paper" | "backtest")}
            className="h-8 w-auto text-xs"
          >
            <option value="all">All Modes</option>
            <option value="paper">Paper Trading</option>
            <option value="backtest">Backtests</option>
          </Select>
          <Select
            aria-label="Scope"
            value={filterBySymbol ? "symbol" : "portfolio"}
            onChange={(e) => setFilterBySymbol(e.target.value === "symbol")}
            className="h-8 w-auto text-xs"
          >
            <option value="portfolio">All Instruments</option>
            <option value="symbol">{symbol} Only</option>
          </Select>
        </div>
      }
    >
      {perf.isLoading ? (
        <LoadingState label="Computing portfolio performance metrics..." />
      ) : perf.isError ? (
        <ErrorState error={perf.error} onRetry={() => void perf.refetch()} />
      ) : !perf.data || perf.data.executed_trades === 0 ? (
        <EmptyState
          title="No executed trades recorded yet"
          description={
            perf.data?.disclaimer ??
            "Paper and backtest executions appear here once recorded."
          }
        />
      ) : (
        <div className="space-y-4">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <Card>
              <CardHeader>
                <CardDescription>
                  Net P&L (Gross: {formatDecimalMetric(perf.data.gross_pnl)})
                </CardDescription>
                <CardTitle className="font-mono tabular-nums">
                  {formatDecimalMetric(perf.data.net_pnl)}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-[var(--text-secondary)]">
                Fees: {formatDecimalMetric(perf.data.total_fees)} · Slippage:{" "}
                {formatDecimalMetric(perf.data.total_slippage)}
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardDescription>Win Rate / Profit Factor</CardDescription>
                <CardTitle className="font-mono tabular-nums">
                  {formatWinRatePercent(perf.data.win_rate)} /{" "}
                  {perf.data.profit_factor !== null
                    ? formatDecimalMetric(perf.data.profit_factor)
                    : "—"}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-[var(--text-secondary)]">
                W/L/BE: {perf.data.winning_trades}/{perf.data.losing_trades}/
                {perf.data.breakeven_trades}
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardDescription>Avg Realized R / Expectancy</CardDescription>
                <CardTitle className="font-mono tabular-nums">
                  {perf.data.average_realized_r !== null
                    ? `${formatDecimalMetric(perf.data.average_realized_r)}R`
                    : "—"}{" "}
                  /{" "}
                  {perf.data.expectancy !== null
                    ? formatDecimalMetric(perf.data.expectancy)
                    : "—"}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-[var(--text-secondary)]">
                Executed: {perf.data.executed_trades}
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardDescription>Signal Conversion</CardDescription>
                <CardTitle className="font-mono tabular-nums">
                  {perf.data.accepted_signals} / {perf.data.rejected_signals}
                </CardTitle>
              </CardHeader>
              <CardContent className="text-xs text-[var(--text-secondary)]">
                Accepted vs Rejected Evaluations
              </CardContent>
            </Card>
          </div>

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle>By Instrument</CardTitle>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Instrument</TableHead>
                      <TableHead className="text-right">Trades</TableHead>
                      <TableHead className="text-right">Win Rate</TableHead>
                      <TableHead className="text-right">Net P&L</TableHead>
                      <TableHead className="text-right">Avg R</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {perf.data.by_instrument.map((row) => (
                      <TableRow key={row.key}>
                        <TableCell className="font-mono font-medium">{row.key}</TableCell>
                        <TableCell className="text-right font-mono">{row.trades}</TableCell>
                        <TableCell className="text-right font-mono">
                          {formatWinRatePercent(row.win_rate)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(row.net_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {row.average_r !== null ? formatDecimalMetric(row.average_r) : "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>Daily & Cumulative P&L</CardTitle>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>UTC Date</TableHead>
                      <TableHead className="text-right">Trades</TableHead>
                      <TableHead className="text-right">Daily Net</TableHead>
                      <TableHead className="text-right">Cumulative</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {perf.data.daily_series.map((pt) => (
                      <TableRow key={pt.utc_date}>
                        <TableCell className="font-mono">{pt.utc_date}</TableCell>
                        <TableCell className="text-right font-mono">{pt.trades}</TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(pt.net_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(pt.cumulative_net_pnl)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          </div>

          {perf.data.by_strategy.length > 0 ? (
            <Card>
              <CardHeader>
                <CardTitle>By Strategy</CardTitle>
              </CardHeader>
              <CardContent>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Strategy</TableHead>
                      <TableHead className="text-right">Trades</TableHead>
                      <TableHead className="text-right">Win Rate</TableHead>
                      <TableHead className="text-right">Net P&L</TableHead>
                      <TableHead className="text-right">Avg R</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {perf.data.by_strategy.map((row) => (
                      <TableRow key={row.key}>
                        <TableCell className="font-mono font-medium">{row.key}</TableCell>
                        <TableCell className="text-right font-mono">{row.trades}</TableCell>
                        <TableCell className="text-right font-mono">
                          {formatWinRatePercent(row.win_rate)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {formatDecimalMetric(row.net_pnl)}
                        </TableCell>
                        <TableCell className="text-right font-mono">
                          {row.average_r !== null ? formatDecimalMetric(row.average_r) : "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </CardContent>
            </Card>
          ) : null}
          <p className="text-[11px] text-[var(--text-muted)]">{perf.data.disclaimer}</p>
        </div>
      )}
    </PageContainer>
  );
}
