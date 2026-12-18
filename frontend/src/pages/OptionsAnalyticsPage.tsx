import { useEffect, useMemo, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckCircle2,
  Filter,
  Info,
  RefreshCw,
  ShieldAlert,
  XCircle,
} from "lucide-react";
import { apiClient } from "@/api/client";
import {
  useOptionsChainQuery,
  useOptionUnderlyingsQuery,
} from "@/api/hooks";
import type { OptionContractAnalysis } from "@/api/types";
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
import {
  formatDisplayTimestamp,
  formatNumeric,
  formatPriceAdaptive,
} from "@/lib/utils";

function fmtGreek(val: number | null | undefined, digits = 3): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return val.toFixed(digits);
}

export function OptionsAnalyticsPage() {
  const [selectedUnderlying, setSelectedUnderlying] = useState("");
  const [selectedExpiry, setSelectedExpiry] = useState("");
  const [optionTypeFilter, setOptionTypeFilter] = useState<"call" | "put" | "">("");
  const [eligibleOnly, setEligibleOnly] = useState(false);
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);

  const underlyingsQuery = useOptionUnderlyingsQuery();
  const underlyings = useMemo(
    () => underlyingsQuery.data?.underlyings ?? [],
    [underlyingsQuery.data?.underlyings],
  );

  useEffect(() => {
    if (!selectedUnderlying && underlyings.length > 0) {
      setSelectedUnderlying(underlyings[0].underlying_symbol);
      if (!selectedExpiry && underlyings[0].expiries.length > 0) {
        setSelectedExpiry(underlyings[0].expiries[0]);
      }
    }
  }, [selectedUnderlying, selectedExpiry, underlyings]);

  const chainQuery = useOptionsChainQuery(
    selectedUnderlying,
    selectedExpiry || undefined,
    optionTypeFilter || undefined,
    eligibleOnly,
  );

  useEffect(() => {
    if (
      chainQuery.data?.selected_expiry &&
      !selectedExpiry &&
      chainQuery.data.available_expiries.includes(chainQuery.data.selected_expiry)
    ) {
      setSelectedExpiry(chainQuery.data.selected_expiry);
    }
  }, [chainQuery.data, selectedExpiry]);

  const inspectMutation = useMutation({
    mutationFn: (contractSymbol: string) =>
      apiClient.analyzeOptionContract(contractSymbol),
  });

  const activeContract: OptionContractAnalysis | null = useMemo(() => {
    if (
      inspectMutation.data &&
      inspectMutation.data.symbol === selectedSymbol
    ) {
      return inspectMutation.data;
    }
    const list = chainQuery.data?.contracts ?? [];
    if (!selectedSymbol) return list[0] ?? null;
    return list.find((c) => c.symbol === selectedSymbol) ?? list[0] ?? null;
  }, [chainQuery.data, inspectMutation.data, selectedSymbol]);

  const expiries = useMemo(() => {
    if (chainQuery.data?.available_expiries.length) {
      return chainQuery.data.available_expiries;
    }
    const found = underlyings.find((u) => u.underlying_symbol === selectedUnderlying);
    return found?.expiries ?? [];
  }, [chainQuery.data, underlyings, selectedUnderlying]);

  return (
    <PageContainer
      title="Options Analytics"
      description="Dynamic Delta Exchange India option chain discovery, liquidity/spread gating, and verified Black-Scholes Greeks."
      actions={
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              void underlyingsQuery.refetch();
              void chainQuery.refetch();
            }}
          >
            <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
            Refresh Chain
          </Button>
        </div>
      }
    >
      {/* Underlying vs Contract Isolation Notice */}
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-3 py-3 text-xs">
          <div className="flex items-center gap-2 text-[var(--text-secondary)]">
            <Info className="h-4 w-4 shrink-0 text-[var(--status-info)]" />
            <span>
              {chainQuery.data?.isolation_notice ??
                "Underlying technical setup analysis is strictly separate from option-contract viability. An underlying signal does not automatically validate any option contract."}
            </span>
          </div>
          <Badge variant="info">Dynamic Catalogue Discovery</Badge>
        </CardContent>
      </Card>

      {/* Discovery & Filter Controls */}
      <Card>
        <CardContent className="pt-4">
          {underlyingsQuery.data?.status === "error" ? (
            <ErrorState
              error={new Error(underlyingsQuery.data.error_message ?? "Delta India API unavailable")}
              title="Delta Option Discovery Error"
              onRetry={() => void underlyingsQuery.refetch()}
            />
          ) : (
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
              <div>
                <label
                  htmlFor="opt-underlying"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Underlying Asset
                </label>
                <Select
                  id="opt-underlying"
                  value={selectedUnderlying}
                  disabled={!underlyings.length}
                  onChange={(e) => {
                    const nextUnd = e.target.value;
                    setSelectedUnderlying(nextUnd);
                    const found = underlyings.find((u) => u.underlying_symbol === nextUnd);
                    setSelectedExpiry(found?.expiries[0] ?? "");
                    setSelectedSymbol(null);
                  }}
                >
                  {underlyings.length === 0 ? (
                    <option value="">Discovering underlyings...</option>
                  ) : null}
                  {underlyings.map((u) => (
                    <option key={u.underlying_symbol} value={u.underlying_symbol}>
                      {u.underlying_symbol} ({u.contract_count} contracts)
                    </option>
                  ))}
                </Select>
              </div>

              <div>
                <label
                  htmlFor="opt-expiry"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Settlement Expiry (UTC)
                </label>
                <Select
                  id="opt-expiry"
                  value={selectedExpiry}
                  disabled={!expiries.length}
                  onChange={(e) => {
                    setSelectedExpiry(e.target.value);
                    setSelectedSymbol(null);
                  }}
                >
                  {expiries.length === 0 ? (
                    <option value="">No active expiries</option>
                  ) : null}
                  {expiries.map((exp) => (
                    <option key={exp} value={exp}>
                      {formatDisplayTimestamp(exp, "utc")}
                    </option>
                  ))}
                </Select>
              </div>

              <div>
                <label
                  htmlFor="opt-type"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Contract Side
                </label>
                <Select
                  id="opt-type"
                  value={optionTypeFilter}
                  onChange={(e) => {
                    setOptionTypeFilter(e.target.value as "call" | "put" | "");
                    setSelectedSymbol(null);
                  }}
                >
                  <option value="">Calls & Puts</option>
                  <option value="call">Calls Only</option>
                  <option value="put">Puts Only</option>
                </Select>
              </div>

              <div className="flex items-end pb-1">
                <label className="flex cursor-pointer items-center gap-2 text-xs text-[var(--text-primary)]">
                  <input
                    type="checkbox"
                    checked={eligibleOnly}
                    onChange={(e) => {
                      setEligibleOnly(e.target.checked);
                      setSelectedSymbol(null);
                    }}
                    className="rounded border-[var(--border-default)]"
                  />
                  <Filter className="h-3.5 w-3.5 text-[var(--text-muted)]" />
                  Eligible Only
                </label>
              </div>

              <div className="flex flex-col justify-end text-left md:text-right text-xs">
                <span className="text-[var(--text-muted)]">Spot Reference</span>
                <span className="text-sm font-semibold tabular-nums text-[var(--text-primary)]">
                  {chainQuery.data?.spot_price != null
                    ? formatPriceAdaptive(chainQuery.data.spot_price)
                    : "Unavailable"}
                </span>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Independent Underlying Strategy Context */}
      {chainQuery.data?.underlying_strategy_context ? (
        <Card>
          <CardHeader className="py-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <CardTitle className="text-xs font-semibold">
                Independent Underlying Context:{" "}
                {chainQuery.data.underlying_strategy_context.instrument}
              </CardTitle>
              <div className="flex items-center gap-2">
                <Badge variant="warning">Underlying Only — Not an Option Signal</Badge>
                <Badge variant="neutral">
                  {chainQuery.data.underlying_strategy_context.direction ?? "NO_TRADE"}
                </Badge>
              </div>
            </div>
          </CardHeader>
        </Card>
      ) : null}

      {/* Main Chain & Selected Contract Inspector */}
      <div className="grid gap-4 lg:grid-cols-12">
        <Card className="lg:col-span-8">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>Option Contracts</CardTitle>
                <CardDescription>
                  Verified quotes, spread checks, OI liquidity, and European Black-Scholes Greeks.
                </CardDescription>
              </div>
              {chainQuery.data ? (
                <div className="flex items-center gap-2">
                  <Badge variant="bullish">
                    Eligible: {chainQuery.data.eligible_count}
                  </Badge>
                  <Badge variant="bearish">
                    Rejected: {chainQuery.data.rejected_count}
                  </Badge>
                </div>
              ) : null}
            </div>
          </CardHeader>
          <CardContent>
            {underlyingsQuery.isLoading || chainQuery.isLoading ? (
              <SkeletonTable rows={6} />
            ) : underlyingsQuery.isError ? (
              <ErrorState
                error={underlyingsQuery.error}
                onRetry={() => void underlyingsQuery.refetch()}
              />
            ) : chainQuery.isError ? (
              <ErrorState
                error={chainQuery.error}
                onRetry={() => void chainQuery.refetch()}
              />
            ) : chainQuery.data?.data_source_status === "error" ? (
              <ErrorState
                error={new Error(chainQuery.data.error_message ?? "Exchange error")}
                title="Options Chain Unavailable"
                onRetry={() => void chainQuery.refetch()}
              />
            ) : !chainQuery.data?.contracts.length ? (
              <EmptyState
                title="No Matching Option Contracts"
                description={
                  eligibleOnly
                    ? "All contracts for this expiry were rejected by conservative spread, liquidity, or quote-freshness rules. Uncheck 'Eligible Only' to inspect rejection reasons."
                    : "No contracts returned by Delta Exchange India for this underlying/expiry filter."
                }
                badgeLabel="No contracts fabricated"
              />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Contract</TableHead>
                    <TableHead>Side</TableHead>
                    <TableHead>Strike</TableHead>
                    <TableHead>Bid / Ask</TableHead>
                    <TableHead>Spread</TableHead>
                    <TableHead>Mark IV</TableHead>
                    <TableHead>OI</TableHead>
                    <TableHead>BS Δ</TableHead>
                    <TableHead>Status</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {chainQuery.data.contracts.map((c) => {
                    const isSelected = activeContract?.symbol === c.symbol;
                    return (
                      <TableRow
                        key={c.symbol}
                        onClick={() => setSelectedSymbol(c.symbol)}
                        className={`cursor-pointer ${
                          isSelected ? "bg-[var(--bg-hover)]" : ""
                        }`}
                      >
                        <TableCell className="font-mono text-[11px] font-medium">
                          {c.symbol}
                        </TableCell>
                        <TableCell>
                          <Badge variant={c.option_type === "call" ? "bullish" : "bearish"}>
                            {c.option_type.toUpperCase()}
                          </Badge>
                        </TableCell>
                        <TableCell>{formatPriceAdaptive(c.strike_price)}</TableCell>
                        <TableCell>
                          {c.best_bid != null && c.best_ask != null
                            ? `${formatPriceAdaptive(c.best_bid)} / ${formatPriceAdaptive(c.best_ask)}`
                            : "Incomplete"}
                        </TableCell>
                        <TableCell>
                          {c.spread_pct != null
                            ? `${(c.spread_pct * 100).toFixed(2)}%`
                            : "—"}
                        </TableCell>
                        <TableCell>
                          {c.mark_iv != null ? (
                            <span>{(c.mark_iv * 100).toFixed(1)}%</span>
                          ) : (
                            <span
                              className="text-[var(--status-warning)]"
                              title={`Exchange mark_iv ${c.mark_iv_status ?? "missing"}`}
                            >
                              {c.mark_iv_status === "invalid" ? "Invalid" : "Missing"}
                            </span>
                          )}
                          {c.model_derived_iv != null && c.mark_iv == null ? (
                            <span className="block text-[10px] text-[var(--text-muted)]">
                              Mid: {(c.model_derived_iv * 100).toFixed(1)}%
                            </span>
                          ) : null}
                        </TableCell>
                        <TableCell>
                          {c.oi_contracts != null ? formatNumeric(c.oi_contracts, 0) : "—"}
                        </TableCell>
                        <TableCell>
                          {c.model_greeks.calculation_status === "computed"
                            ? fmtGreek(c.model_greeks.delta, 3)
                            : "N/A"}
                        </TableCell>
                        <TableCell>
                          <Badge
                            variant={
                              c.eligibility_status === "eligible" ? "bullish" : "bearish"
                            }
                          >
                            {c.eligibility_status}
                          </Badge>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>

        {/* Contract Validation & Greeks Inspector */}
        <Card className="lg:col-span-4">
          <CardHeader>
            <CardTitle>Contract Diagnostics</CardTitle>
            <CardDescription>
              Transparent eligibility verdict, liquidity gates, and verified Black-Scholes outputs.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {!activeContract ? (
              <EmptyState
                title="Select a Contract"
                description="Choose an option contract from the chain table to inspect spread diagnostics, exchange Greeks vs model Greeks, and risk notes."
                badgeLabel="Contract inspection"
              />
            ) : (
              <div className="space-y-4 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2.5">
                  <div>
                    <p className="font-mono text-sm font-semibold text-[var(--text-primary)]">
                      {activeContract.symbol}
                    </p>
                    <p className="text-[11px] text-[var(--text-muted)]">
                      Expiry{" "}
                      {activeContract.settlement_time
                        ? formatDisplayTimestamp(activeContract.settlement_time, "utc")
                        : "Missing"}{" "}
                      {activeContract.time_to_expiry_hours != null
                        ? `(${activeContract.time_to_expiry_hours.toFixed(1)}h left)`
                        : ""}
                    </p>
                  </div>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={inspectMutation.isPending}
                    onClick={() => inspectMutation.mutate(activeContract.symbol)}
                  >
                    <RefreshCw
                      className={`mr-1 h-3 w-3 ${
                        inspectMutation.isPending ? "animate-spin" : ""
                      }`}
                    />
                    Re-verify
                  </Button>
                </div>
                {inspectMutation.isError ? (
                  <ErrorState error={inspectMutation.error} title="Contract Inspection Failed" />
                ) : null}

                {/* Eligibility & Rejections */}
                {activeContract.eligibility_status === "eligible" ? (
                  <div className="flex items-center gap-2 rounded-[var(--radius-sm)] border border-[var(--market-bullish-border)] bg-[var(--market-bullish-soft)] p-2.5 text-[var(--market-bullish)]">
                    <CheckCircle2 className="h-4 w-4 shrink-0" />
                    <span className="font-medium">
                      Passes quote freshness, two-sided spread, and OI checks.
                    </span>
                  </div>
                ) : (
                  <div className="rounded-[var(--radius-sm)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] p-2.5">
                    <p className="flex items-center gap-1.5 font-semibold text-[var(--market-bearish)]">
                      <XCircle className="h-4 w-4 shrink-0" />
                      Rejected Reasons
                    </p>
                    <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[var(--text-primary)]">
                      {activeContract.rejection_reasons.map((r, idx) => (
                        <li key={idx}>{r}</li>
                      ))}
                    </ul>
                  </div>
                )}

                {/* Pricing & Liquidity */}
                <div className="grid grid-cols-2 gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
                  <div>
                    <span className="text-[11px] text-[var(--text-muted)]">Mark / Mid</span>
                    <p className="font-semibold tabular-nums">
                      {activeContract.mark_price != null
                        ? formatPriceAdaptive(activeContract.mark_price)
                        : "—"}
                      {" / "}
                      {activeContract.mid_price != null
                        ? formatPriceAdaptive(activeContract.mid_price)
                        : "—"}
                    </p>
                  </div>
                  <div>
                    <span className="text-[11px] text-[var(--text-muted)]">Quote Age</span>
                    <p className="font-semibold tabular-nums">
                      {activeContract.quote_age_seconds != null
                        ? `${activeContract.quote_age_seconds.toFixed(1)}s`
                        : "Invalid"}
                    </p>
                  </div>
                  <div>
                    <span className="text-[11px] text-[var(--text-muted)]">Contract Spec</span>
                    <p className="tabular-nums">
                      mult {activeContract.contract_value ?? "—"} · tick{" "}
                      {activeContract.tick_size ?? "—"}
                    </p>
                  </div>
                  <div>
                    <span className="text-[11px] text-[var(--text-muted)]">Volume / OI</span>
                    <p className="tabular-nums">
                      {formatNumeric(activeContract.volume, 0)} /{" "}
                      {formatNumeric(activeContract.oi_contracts, 0)}
                    </p>
                  </div>
                </div>

                {/* Implied Volatility Provenance */}
                <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
                  <div className="mb-1.5 flex items-center justify-between gap-2">
                    <span className="font-semibold text-[var(--text-primary)]">
                      IV Source &amp; Status
                    </span>
                    <Badge
                      variant={
                        activeContract.iv_source_used_for_greeks === "exchange_mark_iv"
                          ? "info"
                          : "warning"
                      }
                    >
                      {activeContract.iv_source_used_for_greeks === "exchange_mark_iv"
                        ? "Greeks: Exchange Mark IV"
                        : "Greeks IV Unavailable"}
                    </Badge>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <div>
                      <span className="text-[11px] text-[var(--text-muted)]">
                        Exchange Mark IV ({activeContract.mark_iv_status ?? (activeContract.mark_iv != null ? "exchange_provided" : "missing")})
                      </span>
                      <p className="font-semibold tabular-nums">
                        {activeContract.mark_iv != null
                          ? `${(activeContract.mark_iv * 100).toFixed(2)}%`
                          : "Unavailable"}
                      </p>
                    </div>
                    <div>
                      <span className="text-[11px] text-[var(--text-muted)]">
                        Model Mid IV (Unconfirmed)
                      </span>
                      <p className="tabular-nums text-[var(--text-secondary)]">
                        {activeContract.model_derived_iv != null
                          ? `${(activeContract.model_derived_iv * 100).toFixed(2)}%`
                          : "Unavailable"}
                      </p>
                    </div>
                    <div>
                      <span className="text-[11px] text-[var(--text-muted)]">Bid / Ask IV</span>
                      <p className="tabular-nums">
                        {activeContract.bid_iv != null
                          ? `${(activeContract.bid_iv * 100).toFixed(1)}%`
                          : "—"}{" "}
                        /{" "}
                        {activeContract.ask_iv != null
                          ? `${(activeContract.ask_iv * 100).toFixed(1)}%`
                          : "—"}
                      </p>
                    </div>
                    <div>
                      <span className="text-[11px] text-[var(--text-muted)]">Solver Status</span>
                      <p className="tabular-nums text-[var(--text-secondary)]">
                        {activeContract.model_iv_status ??
                          (activeContract.model_derived_iv != null ? "solved_from_mid" : "unavailable")}
                      </p>
                    </div>
                  </div>
                </div>

                {/* Black-Scholes vs Exchange Greeks */}
                <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold text-[var(--text-primary)]">
                      Verified Model Greeks vs Exchange
                    </span>
                    <Badge
                      variant={
                        activeContract.model_greeks.calculation_status === "computed"
                          ? "info"
                          : "warning"
                      }
                    >
                      {activeContract.model_greeks.calculation_status}
                    </Badge>
                  </div>
                  {activeContract.model_greeks.calculation_status === "computed" ? (
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>Metric</TableHead>
                          <TableHead>Black-Scholes</TableHead>
                          <TableHead>Delta Exchange</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        <TableRow>
                          <TableCell>Fair / Mark</TableCell>
                          <TableCell>
                            {fmtGreek(activeContract.model_greeks.theoretical_price, 2)}
                          </TableCell>
                          <TableCell>{fmtGreek(activeContract.mark_price, 2)}</TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell>Delta (Δ)</TableCell>
                          <TableCell>{fmtGreek(activeContract.model_greeks.delta, 4)}</TableCell>
                          <TableCell>{fmtGreek(activeContract.exchange_greeks?.delta, 4)}</TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell>Gamma (Γ)</TableCell>
                          <TableCell>{fmtGreek(activeContract.model_greeks.gamma, 6)}</TableCell>
                          <TableCell>{fmtGreek(activeContract.exchange_greeks?.gamma, 6)}</TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell>Theta / day</TableCell>
                          <TableCell>
                            {fmtGreek(activeContract.model_greeks.theta_per_day, 3)}
                          </TableCell>
                          <TableCell>{fmtGreek(activeContract.exchange_greeks?.theta, 3)}</TableCell>
                        </TableRow>
                        <TableRow>
                          <TableCell>Vega / 1%</TableCell>
                          <TableCell>
                            {fmtGreek(activeContract.model_greeks.vega_per_1pct, 3)}
                          </TableCell>
                          <TableCell>{fmtGreek(activeContract.exchange_greeks?.vega, 3)}</TableCell>
                        </TableRow>
                      </TableBody>
                    </Table>
                  ) : (
                    <p className="text-[var(--status-warning)]">
                      Model Greeks withheld; missing verified inputs:{" "}
                      {activeContract.model_greeks.missing_inputs.join(", ")}.
                    </p>
                  )}
                </div>

                {/* Selection & Risk Notes */}
                {activeContract.selection_notes.length > 0 ||
                activeContract.risk_notes.length > 0 ? (
                  <div className="space-y-1.5 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
                    {activeContract.selection_notes.map((n, i) => (
                      <p key={`sel-${i}`} className="text-[var(--text-secondary)]">
                        • {n}
                      </p>
                    ))}
                    {activeContract.risk_notes.map((n, i) => (
                      <p
                        key={`risk-${i}`}
                        className="flex items-start gap-1.5 text-[var(--status-warning)]"
                      >
                        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                        <span>{n}</span>
                      </p>
                    ))}
                  </div>
                ) : null}

                {activeContract.oi_reduce_only_mode ? (
                  <p className="flex items-center gap-1.5 text-[11px] text-[var(--market-bearish)]">
                    <ShieldAlert className="h-3.5 w-3.5" />
                    Reduce-only restriction active on this contract.
                  </p>
                ) : null}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}

export default OptionsAnalyticsPage;
