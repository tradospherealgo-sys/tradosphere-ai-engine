import { useEffect, useState } from "react";
import { useDatabaseHealthQuery, useTradeJournalQuery } from "@/api/hooks";
import type { TradeJournalItem } from "@/api/types";
import { formatUtcTimestamp } from "@/lib/utils";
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

type OutcomeFilterValue = "ALL" | "WIN" | "LOSS" | "BREAKEVEN" | "OPEN" | "NO_FILL" | "NO_TRADE";

export default function TradeJournalPage() {
  const { symbol } = useWorkspace();
  const dbHealth = useDatabaseHealthQuery();
  const dbEnabled = Boolean(dbHealth.data?.enabled && dbHealth.data?.connected);

  const [modeFilter, setModeFilter] = useState<"ALL" | "paper" | "backtest">("ALL");
  const [outcomeFilter, setOutcomeFilter] = useState<OutcomeFilterValue>("ALL");
  const [offset, setOffset] = useState(0);
  const pageSize = 25;
  const [selectedEntry, setSelectedEntry] = useState<TradeJournalItem | null>(null);

  const journal = useTradeJournalQuery(
    symbol,
    pageSize,
    offset,
    dbEnabled,
    outcomeFilter === "ALL" ? undefined : outcomeFilter,
    modeFilter === "ALL" ? undefined : modeFilter,
  );

  useEffect(() => {
    setSelectedEntry(null);
    setOffset(0);
  }, [symbol]);

  const filteredItems = journal.data?.items ?? [];
  const totalItems = journal.data?.total ?? 0;

  return (
    <PageContainer
      title="Trade Journal"
      description="Complete auditable ledger of paper and backtest trades, partial/final fills, fees, slippage, and NO_TRADE rejections."
    >
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>Journal Ledger ({symbol})</CardTitle>
              <CardDescription>
                Queried from /journal/entries. Click any row to inspect individual fills and rejection reasons.
              </CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Select
                aria-label="Execution Mode Filter"
                value={modeFilter}
                onChange={(e) => {
                  setOffset(0);
                  setModeFilter(e.target.value as "ALL" | "paper" | "backtest");
                }}
                className="h-8 w-auto text-xs"
              >
                <option value="ALL">All Modes</option>
                <option value="paper">Paper</option>
                <option value="backtest">Backtest</option>
              </Select>
              <Select
                aria-label="Outcome Filter"
                value={outcomeFilter}
                onChange={(e) => {
                  setOffset(0);
                  setOutcomeFilter(e.target.value as OutcomeFilterValue);
                }}
                className="h-8 w-auto text-xs"
              >
                <option value="ALL">All Outcomes</option>
                <option value="WIN">WIN</option>
                <option value="LOSS">LOSS</option>
                <option value="BREAKEVEN">BREAKEVEN</option>
                <option value="OPEN">OPEN</option>
                <option value="NO_FILL">NO_FILL</option>
                <option value="NO_TRADE">NO_TRADE</option>
              </Select>
            </div>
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
                  ? `PostgreSQL is currently unavailable (${dbHealth.data.last_error ?? dbHealth.data.status}). Persisted journal history is paused until connectivity recovers.`
                  : "Enable PostgreSQL persistence to browse persisted trade journal entries."
              }
            />
          ) : journal.isLoading ? (
            <LoadingState label="Loading journal ledger..." />
          ) : journal.isError ? (
            <ErrorState
              error={journal.error}
              onRetry={() => void journal.refetch()}
            />
          ) : filteredItems.length === 0 ? (
            <EmptyState
              title={`No trade journal records for ${symbol}`}
              description="Persisted paper trades, rejections, or backtest evaluations will appear here."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Signal Time</TableHead>
                  <TableHead>Mode</TableHead>
                  <TableHead>Dir</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead>Outcome</TableHead>
                  <TableHead className="text-right">Fill</TableHead>
                  <TableHead className="text-right">Exit</TableHead>
                  <TableHead className="text-right">Fees</TableHead>
                  <TableHead className="text-right">Net P&L</TableHead>
                  <TableHead className="text-right">R</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredItems.map((entry) => (
                  <TableRow
                    key={entry.id}
                    className="cursor-pointer"
                    onClick={() => setSelectedEntry(entry)}
                  >
                    <TableCell className="font-mono">
                      {formatUtcTimestamp(entry.signal_timestamp)}
                    </TableCell>
                    <TableCell className="font-mono text-[11px]">
                      {entry.execution_mode}
                    </TableCell>
                    <TableCell>
                      <Badge
                        variant={
                          entry.direction === "LONG"
                            ? "bullish"
                            : entry.direction === "SHORT"
                              ? "bearish"
                              : "neutral"
                        }
                      >
                        {entry.direction}
                      </Badge>
                    </TableCell>
                    <TableCell className="font-mono text-[11px]">
                      {entry.execution_status}
                    </TableCell>
                    <TableCell>
                      <Badge
                        variant={
                          entry.outcome === "WIN"
                            ? "bullish"
                            : entry.outcome === "LOSS"
                              ? "bearish"
                              : "neutral"
                        }
                      >
                        {entry.outcome}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-right font-mono">
                      {entry.entry_fill_price ?? "—"}
                    </TableCell>
                    <TableCell className="text-right font-mono">
                      {entry.exit_price ?? "—"}
                    </TableCell>
                    <TableCell className="text-right font-mono">{entry.fees}</TableCell>
                    <TableCell className="text-right font-mono">{entry.net_pnl}</TableCell>
                    <TableCell className="text-right font-mono">
                      {entry.realized_r ?? "—"}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          {totalItems > pageSize ? (
            <div className="mt-3 flex items-center justify-between text-xs text-[var(--text-secondary)]">
              <span>
                Showing {offset + 1}–{Math.min(offset + filteredItems.length, totalItems)} of{" "}
                {totalItems}
              </span>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={offset === 0}
                  onClick={() => setOffset((prev) => Math.max(0, prev - pageSize))}
                >
                  Prev
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={offset + pageSize >= totalItems}
                  onClick={() => setOffset((prev) => prev + pageSize)}
                >
                  Next
                </Button>
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>

      {selectedEntry ? (
        <Card>
          <CardHeader>
            <CardTitle className="font-mono">
              Audit Detail: {selectedEntry.journal_code}
            </CardTitle>
            <CardDescription>
              Strategy: {selectedEntry.strategy_name} · Timeframe: {selectedEntry.timeframe}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            {selectedEntry.rejection_reasons.length > 0 ? (
              <div className="rounded-[var(--radius-md)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] p-3">
                <div className="font-semibold">Rejection Reasons</div>
                <ul className="mt-1 list-disc pl-4">
                  {selectedEntry.rejection_reasons.map((r) => (
                    <li key={r}>{r}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            {selectedEntry.fills.length > 0 ? (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Role</TableHead>
                    <TableHead>Side</TableHead>
                    <TableHead>Time</TableHead>
                    <TableHead className="text-right">Price</TableHead>
                    <TableHead className="text-right">Qty</TableHead>
                    <TableHead className="text-right">Fee</TableHead>
                    <TableHead className="text-right">Slippage</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {selectedEntry.fills.map((f, idx) => (
                    <TableRow key={`${f.fill_role}-${idx}`}>
                      <TableCell className="font-mono">{f.fill_role}</TableCell>
                      <TableCell>{f.side}</TableCell>
                      <TableCell className="font-mono">
                        {formatUtcTimestamp(f.fill_timestamp)}
                      </TableCell>
                      <TableCell className="text-right font-mono">{f.fill_price}</TableCell>
                      <TableCell className="text-right font-mono">{f.quantity}</TableCell>
                      <TableCell className="text-right font-mono">{f.fee_amount}</TableCell>
                      <TableCell className="text-right font-mono">
                        {f.slippage_amount}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : null}
          </CardContent>
        </Card>
      ) : null}
    </PageContainer>
  );
}
