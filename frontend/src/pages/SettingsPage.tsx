import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Activity, Bot, Cpu, RefreshCw, ShieldCheck } from "lucide-react";
import { API_BASE_URL, apiClient } from "@/api/client";
import {
  queryKeys,
  useAiProvidersQuery,
  useDatabaseHealthQuery,
  useMarketDataHealthQuery,
  useMonitoringStatusQuery,
  usePaperAccountQuery,
  useRiskConfigQuery,
  useSoakSummaryQuery,
  useSystemResourcesQuery,
} from "@/api/hooks";
import { useTheme } from "@/lib/theme";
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
import { ErrorState, LoadingState } from "@/components/ui/state-panel";

export default function SettingsPage() {
  const queryClient = useQueryClient();
  const { theme, setTheme } = useTheme();
  const dbHealth = useDatabaseHealthQuery();
  const marketHealth = useMarketDataHealthQuery();
  const aiProviders = useAiProvidersQuery();
  const riskConfigQuery = useRiskConfigQuery();
  const paperAccount = usePaperAccountQuery();
  const monitorStatus = useMonitoringStatusQuery();
  const sysRes = useSystemResourcesQuery();
  const soak = useSoakSummaryQuery();

  // Editable Risk (all 18 fields) & Paper Config (all 7 fields) form states
  const [riskPerTradePct, setRiskPerTradePct] = useState("0.01");
  const [maxDailyLossPct, setMaxDailyLossPct] = useState("0.03");
  const [maxDailyLossAbs, setMaxDailyLossAbs] = useState("");
  const [maxOpenPositions, setMaxOpenPositions] = useState("3");
  const [maxTotalExpPct, setMaxTotalExpPct] = useState("1.0");
  const [maxInstExpPct, setMaxInstExpPct] = useState("0.4");
  const [maxUnderExpPct, setMaxUnderExpPct] = useState("0.5");
  const [minStopDistPct, setMinStopDistPct] = useState("0.001");
  const [maxStopDistPct, setMaxStopDistPct] = useState("0.15");
  const [minRr, setMinRr] = useState("1.5");
  const [cooldownLoss, setCooldownLoss] = useState("15");
  const [cooldownBetweenTrades, setCooldownBetweenTrades] = useState("0");
  const [dailyLossLockoutEnabled, setDailyLossLockoutEnabled] = useState(true);
  const [optMaxPremiumRiskPct, setOptMaxPremiumRiskPct] = useState("0.02");
  const [optMinExpiryHours, setOptMinExpiryHours] = useState("2");
  const [optMaxSpreadPct, setOptMaxSpreadPct] = useState("0.08");
  const [optMinOi, setOptMinOi] = useState("1");
  const [optMaxQuoteAgeSec, setOptMaxQuoteAgeSec] = useState("120");

  const [startingBalance, setStartingBalance] = useState("10000");
  const [feeRate, setFeeRate] = useState("0.0005");
  const [slippageBps, setSlippageBps] = useState("5");
  const [partialRatio, setPartialRatio] = useState("0.5");
  const [moveStopToBeAfterTp1, setMoveStopToBeAfterTp1] = useState(true);
  const [autoExecute, setAutoExecute] = useState(false);
  const [tradingPaused, setTradingPaused] = useState(false);
  const [saveFeedback, setSaveFeedback] = useState<string | null>(null);
  const [modelDrafts, setModelDrafts] = useState<Record<string, string>>({});

  useEffect(() => {
    if (!riskConfigQuery.data) return;
    const { risk_config: r, paper_config: p } = riskConfigQuery.data;
    setRiskPerTradePct(r.risk_per_trade_pct);
    setMaxDailyLossPct(r.max_daily_loss_pct);
    setMaxDailyLossAbs(r.max_daily_loss_abs ?? "");
    setMaxOpenPositions(String(r.max_open_positions));
    setMaxTotalExpPct(r.max_total_exposure_pct);
    setMaxInstExpPct(r.max_exposure_per_instrument_pct);
    setMaxUnderExpPct(r.max_exposure_per_underlying_pct);
    setMinStopDistPct(r.min_stop_distance_pct);
    setMaxStopDistPct(r.max_stop_distance_pct);
    setMinRr(r.min_risk_reward);
    setCooldownLoss(String(r.cooldown_minutes_after_loss));
    setCooldownBetweenTrades(String(r.cooldown_minutes_between_trades));
    setDailyLossLockoutEnabled(r.daily_loss_lockout_enabled);
    setOptMaxPremiumRiskPct(r.options_max_premium_risk_pct);
    setOptMinExpiryHours(r.options_min_expiry_hours);
    setOptMaxSpreadPct(r.options_max_spread_pct);
    setOptMinOi(r.options_min_oi_contracts);
    setOptMaxQuoteAgeSec(String(r.options_max_quote_age_seconds));

    setStartingBalance(p.starting_balance);
    setFeeRate(p.fee_rate);
    setSlippageBps(p.slippage_bps);
    setPartialRatio(p.partial_exit_ratio);
    setMoveStopToBeAfterTp1(p.move_stop_to_breakeven_after_tp1);
    setAutoExecute(p.auto_execute_signals);
    setTradingPaused(p.is_trading_paused);
  }, [riskConfigQuery.data]);

  const saveConfigMutation = useMutation({
    mutationFn: () => {
      if (!riskConfigQuery.data) {
        throw new Error("Risk configuration has not loaded yet.");
      }
      return apiClient.updateRiskConfig({
        risk_config: {
          ...riskConfigQuery.data.risk_config,
          risk_per_trade_pct: riskPerTradePct,
          max_daily_loss_pct: maxDailyLossPct,
          max_daily_loss_abs: maxDailyLossAbs.trim() ? maxDailyLossAbs.trim() : null,
          max_open_positions: Number(maxOpenPositions),
          max_total_exposure_pct: maxTotalExpPct,
          max_exposure_per_instrument_pct: maxInstExpPct,
          max_exposure_per_underlying_pct: maxUnderExpPct,
          min_stop_distance_pct: minStopDistPct,
          max_stop_distance_pct: maxStopDistPct,
          min_risk_reward: minRr,
          cooldown_minutes_after_loss: Number(cooldownLoss),
          cooldown_minutes_between_trades: Number(cooldownBetweenTrades),
          daily_loss_lockout_enabled: dailyLossLockoutEnabled,
          options_max_premium_risk_pct: optMaxPremiumRiskPct,
          options_min_expiry_hours: optMinExpiryHours,
          options_max_spread_pct: optMaxSpreadPct,
          options_min_oi_contracts: optMinOi,
          options_max_quote_age_seconds: Number(optMaxQuoteAgeSec),
        },
        paper_config: {
          ...riskConfigQuery.data.paper_config,
          starting_balance: startingBalance,
          fee_rate: feeRate,
          slippage_bps: slippageBps,
          partial_exit_ratio: partialRatio,
          move_stop_to_breakeven_after_tp1: moveStopToBeAfterTp1,
          auto_execute_signals: autoExecute,
          is_trading_paused: tradingPaused,
        },
      });
    },
    onSuccess: () => {
      setSaveFeedback("Risk & paper trading configuration persisted.");
      void queryClient.invalidateQueries({ queryKey: queryKeys.riskConfig });
      void queryClient.invalidateQueries({ queryKey: queryKeys.paperAccount });
      void queryClient.invalidateQueries({ queryKey: queryKeys.monitoringStatus });
    },
  });

  const resetPaperMutation = useMutation({
    mutationFn: () => apiClient.resetPaperAccount(Number(startingBalance)),
    onSuccess: () => {
      setSaveFeedback("Paper account reset to configured starting balance.");
      void queryClient.invalidateQueries({ queryKey: queryKeys.paperAccount });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.paperPositions("OPEN", undefined),
      });
    },
  });

  const selectProviderMutation = useMutation({
    mutationFn: (payload: { provider_id: string; model?: string }) =>
      apiClient.selectAiProvider(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.aiProviders });
      void queryClient.invalidateQueries({ queryKey: queryKeys.aiStatus });
    },
  });

  const healthCheckProviderMutation = useMutation({
    mutationFn: (providerId: string) => apiClient.checkAiProviderHealth(providerId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.aiProviders });
    },
  });

  function handleSaveConfig(e: FormEvent) {
    e.preventDefault();
    setSaveFeedback(null);
    saveConfigMutation.mutate();
  }

  return (
    <PageContainer
      title="Settings & System Diagnostics"
      description="Configure AI providers, deterministic risk limits, virtual paper-trading parameters, theme, and inspect 72h soak telemetry."
    >
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* Theme */}
        <Card>
          <CardHeader>
            <CardTitle>Appearance & Theme</CardTitle>
            <CardDescription>
              Switch between light and dark terminal themes with Amber/Gold accents.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-wrap items-center gap-3">
            <Button
              variant={theme === "light" ? "default" : "outline"}
              onClick={() => setTheme("light")}
            >
              Light Theme
            </Button>
            <Button
              variant={theme === "dark" ? "default" : "outline"}
              onClick={() => setTheme("dark")}
            >
              Dark Terminal Theme
            </Button>
            <Badge variant="neutral">Active: {theme}</Badge>
          </CardContent>
        </Card>

        {/* System Health & 72h Soak */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Cpu className="h-4 w-4 text-[var(--accent-primary)]" />
              System Health & 72h Endurance Monitor
            </CardTitle>
            <CardDescription>
              API Base: {API_BASE_URL} · Local 8 GB RAM workstation telemetry
            </CardDescription>
          </CardHeader>
          <CardContent className="grid grid-cols-2 gap-2.5 text-xs sm:grid-cols-3">
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">Database</div>
              <Badge variant={dbHealth.data?.connected ? "bullish" : "neutral"}>
                {dbHealth.data?.status ?? (dbHealth.isError ? "offline" : "checking")}
              </Badge>
            </div>
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">Market Feed</div>
              <Badge variant="neutral">
                {marketHealth.data?.exchange_connectivity.status ?? "checking"}
              </Badge>
            </div>
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">Memory / CPU</div>
              <div className="font-mono font-semibold">
                {sysRes.data
                  ? `${sysRes.data.rss_mb.toFixed(1)} MB / ${sysRes.data.cpu_pct.toFixed(1)}%`
                  : sysRes.isError
                    ? "Unavailable"
                    : "—"}
              </div>
            </div>
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">Soak Uptime</div>
              <div className="font-mono font-semibold">
                {soak.data
                  ? `${soak.data.uptime_hours.toFixed(2)}h / 72h`
                  : soak.isError
                    ? "Unavailable"
                    : "—"}
              </div>
            </div>
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">WS Reconnects</div>
              <div className="font-mono font-semibold">
                {soak.data ? soak.data.total_ws_reconnects : soak.isError ? "Unavailable" : 0}
              </div>
            </div>
            <div className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-2.5">
              <div className="text-[10px] text-[var(--text-muted)]">Strategy Monitor</div>
              <div className="font-mono font-semibold">
                {monitorStatus.data
                  ? `${monitorStatus.data.evaluations_total} evals`
                  : monitorStatus.isError
                    ? "Unavailable"
                    : "—"}
              </div>
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Multi-Provider AI Registry */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2">
                <Bot className="h-4 w-4 text-[var(--accent-primary)]" />
                Multi-Provider AI Registry
              </CardTitle>
              <CardDescription>
                Credentials are stored exclusively in environment variables and never exposed to the browser.
              </CardDescription>
            </div>
            <Button
              size="sm"
              variant="outline"
              disabled={selectProviderMutation.isPending}
              onClick={() => selectProviderMutation.mutate({ provider_id: "disabled" })}
            >
              {selectProviderMutation.isPending ? "Updating..." : "Disable All LLM Providers"}
            </Button>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {aiProviders.isLoading ? (
            <LoadingState label="Loading AI provider registry..." />
          ) : aiProviders.isError ? (
            <ErrorState
              error={aiProviders.error}
              title="AI Registry Unavailable"
              onRetry={() => void aiProviders.refetch()}
            />
          ) : (
            <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2 lg:grid-cols-3">
              {(aiProviders.data?.providers ?? []).map((prov) => (
                <div
                  key={prov.provider_id}
                  className="flex flex-col justify-between gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3 text-xs"
                >
                  <div className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[var(--text-primary)]">
                        {prov.display_name}
                      </span>
                      <Badge variant={prov.active ? "bullish" : prov.configured ? "info" : "neutral"}>
                        {prov.active ? "Active" : prov.configured ? "Ready" : "Unconfigured"}
                      </Badge>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <label htmlFor={`model-${prov.provider_id}`} className="sr-only">
                        Model for {prov.display_name}
                      </label>
                      <input
                        id={`model-${prov.provider_id}`}
                        type="text"
                        aria-label={`Model for ${prov.display_name}`}
                        value={modelDrafts[prov.provider_id] ?? prov.model}
                        onChange={(e) =>
                          setModelDrafts((prev) => ({
                            ...prev,
                            [prov.provider_id]: e.target.value,
                          }))
                        }
                        className="w-full rounded-[var(--radius-sm)] border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 font-mono text-[11px] text-[var(--text-primary)]"
                      />
                    </div>
                    <div className="text-[10px] text-[var(--text-muted)]">
                      Requests: {prov.total_requests} · Tokens: {prov.total_tokens}
                      {prov.total_cost_usd != null
                        ? ` · ~$${prov.total_cost_usd.toFixed(4)}`
                        : ""}
                      {prov.last_latency_ms !== null
                        ? ` · ${prov.last_latency_ms.toFixed(0)}ms`
                        : ""}
                    </div>
                    {prov.last_error ? (
                      <div className="text-[10px] text-[var(--market-bearish)]">
                        {prov.last_error_category ? `[${prov.last_error_category}] ` : ""}
                        {prov.last_error}
                      </div>
                    ) : null}
                  </div>
                  <div className="flex items-center gap-2 pt-1">
                    <Button
                      size="sm"
                      variant={prov.active ? "default" : "outline"}
                      disabled={selectProviderMutation.isPending || !prov.configured}
                      title={!prov.configured ? "Configure provider credentials in .env to enable" : undefined}
                      onClick={() => {
                        const draft = (modelDrafts[prov.provider_id] ?? prov.model).trim();
                        selectProviderMutation.mutate({
                          provider_id: prov.provider_id,
                          model: draft && draft !== prov.model ? draft : undefined,
                        });
                      }}
                    >
                      {prov.active
                        ? (modelDrafts[prov.provider_id] ?? prov.model).trim() !== prov.model
                          ? "Apply Model"
                          : "Selected"
                        : "Activate"}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={
                        healthCheckProviderMutation.isPending &&
                        healthCheckProviderMutation.variables === prov.provider_id
                      }
                      onClick={() => healthCheckProviderMutation.mutate(prov.provider_id)}
                    >
                      <Activity className="mr-1 h-3 w-3" />
                      {healthCheckProviderMutation.isPending &&
                      healthCheckProviderMutation.variables === prov.provider_id
                        ? "Checking..."
                        : "Test Health"}
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
          {selectProviderMutation.isError ? (
            <ErrorState error={selectProviderMutation.error} title="Provider Switch Failed" />
          ) : null}
          {healthCheckProviderMutation.isError ? (
            <ErrorState
              error={healthCheckProviderMutation.error}
              title="Provider Health Check Failed"
            />
          ) : null}
        </CardContent>
      </Card>

      {/* Risk & Paper Trading Controls */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2">
                <ShieldCheck className="h-4 w-4 text-[var(--accent-primary)]" />
                Deterministic Risk & Paper-Trading Controls
              </CardTitle>
              <CardDescription>
                Virtual balance: {paperAccount.data?.equity ?? startingBalance} · Strict fail-closed risk validation.
              </CardDescription>
            </div>
            <Button
              size="sm"
              variant="outline"
              disabled={
                resetPaperMutation.isPending ||
                riskConfigQuery.isLoading ||
                riskConfigQuery.isError
              }
              onClick={() => {
                setSaveFeedback(null);
                resetPaperMutation.mutate();
              }}
            >
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
              {resetPaperMutation.isPending ? "Resetting..." : "Reset Paper Account"}
            </Button>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {resetPaperMutation.isError ? (
            <ErrorState error={resetPaperMutation.error} title="Paper Reset Failed" />
          ) : null}
          {riskConfigQuery.isLoading ? (
            <LoadingState label="Loading persisted risk & paper configuration..." />
          ) : riskConfigQuery.isError ? (
            <ErrorState
              error={riskConfigQuery.error}
              title="Risk Configuration Unavailable"
              onRetry={() => void riskConfigQuery.refetch()}
            />
          ) : (
            <form onSubmit={handleSaveConfig} className="space-y-4 text-xs">
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
                <div>
                  <label htmlFor="risk-per-trade" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Risk / Trade (frac)
                  </label>
                  <input
                    id="risk-per-trade"
                    type="number"
                    step="0.001"
                    value={riskPerTradePct}
                    onChange={(e) => setRiskPerTradePct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-daily-loss" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Daily Loss (frac)
                  </label>
                  <input
                    id="risk-daily-loss"
                    type="number"
                    step="0.005"
                    value={maxDailyLossPct}
                    onChange={(e) => setMaxDailyLossPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-daily-loss-abs" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Daily Loss (Abs)
                  </label>
                  <input
                    id="risk-daily-loss-abs"
                    type="number"
                    step="any"
                    placeholder="Optional"
                    value={maxDailyLossAbs}
                    onChange={(e) => setMaxDailyLossAbs(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-max-open" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Open Positions
                  </label>
                  <input
                    id="risk-max-open"
                    type="number"
                    min={1}
                    max={50}
                    value={maxOpenPositions}
                    onChange={(e) => setMaxOpenPositions(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-total-exp" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Total Exp (frac)
                  </label>
                  <input
                    id="risk-total-exp"
                    type="number"
                    step="0.05"
                    value={maxTotalExpPct}
                    onChange={(e) => setMaxTotalExpPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-inst-exp" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Instrument Exp (frac)
                  </label>
                  <input
                    id="risk-inst-exp"
                    type="number"
                    step="0.05"
                    value={maxInstExpPct}
                    onChange={(e) => setMaxInstExpPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-under-exp" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Underlying Exp (frac)
                  </label>
                  <input
                    id="risk-under-exp"
                    type="number"
                    step="0.05"
                    value={maxUnderExpPct}
                    onChange={(e) => setMaxUnderExpPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-min-stop" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Min Stop Dist (frac)
                  </label>
                  <input
                    id="risk-min-stop"
                    type="number"
                    step="0.0005"
                    value={minStopDistPct}
                    onChange={(e) => setMinStopDistPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-max-stop" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Max Stop Dist (frac)
                  </label>
                  <input
                    id="risk-max-stop"
                    type="number"
                    step="0.01"
                    value={maxStopDistPct}
                    onChange={(e) => setMaxStopDistPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-min-rr" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Min Risk/Reward
                  </label>
                  <input
                    id="risk-min-rr"
                    type="number"
                    step="0.1"
                    value={minRr}
                    onChange={(e) => setMinRr(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-cooldown-loss" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Loss Cooldown (min)
                  </label>
                  <input
                    id="risk-cooldown-loss"
                    type="number"
                    min={0}
                    value={cooldownLoss}
                    onChange={(e) => setCooldownLoss(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="risk-cooldown-trade" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Trade Cooldown (min)
                  </label>
                  <input
                    id="risk-cooldown-trade"
                    type="number"
                    min={0}
                    value={cooldownBetweenTrades}
                    onChange={(e) => setCooldownBetweenTrades(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
                <div>
                  <label htmlFor="opt-premium-risk" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Opt Max Premium Risk
                  </label>
                  <input
                    id="opt-premium-risk"
                    type="number"
                    step="0.005"
                    value={optMaxPremiumRiskPct}
                    onChange={(e) => setOptMaxPremiumRiskPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="opt-min-expiry" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Opt Min Expiry (hrs)
                  </label>
                  <input
                    id="opt-min-expiry"
                    type="number"
                    step="0.5"
                    value={optMinExpiryHours}
                    onChange={(e) => setOptMinExpiryHours(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="opt-max-spread" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Opt Max Spread (frac)
                  </label>
                  <input
                    id="opt-max-spread"
                    type="number"
                    step="0.01"
                    value={optMaxSpreadPct}
                    onChange={(e) => setOptMaxSpreadPct(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="opt-min-oi" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Opt Min OI Contracts
                  </label>
                  <input
                    id="opt-min-oi"
                    type="number"
                    step="1"
                    min={0}
                    value={optMinOi}
                    onChange={(e) => setOptMinOi(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="opt-quote-age" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Opt Max Quote Age (s)
                  </label>
                  <input
                    id="opt-quote-age"
                    type="number"
                    min={1}
                    value={optMaxQuoteAgeSec}
                    onChange={(e) => setOptMaxQuoteAgeSec(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div>
                  <label htmlFor="paper-start-bal" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Paper Starting Balance
                  </label>
                  <input
                    id="paper-start-bal"
                    type="number"
                    step="any"
                    value={startingBalance}
                    onChange={(e) => setStartingBalance(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="paper-fee-rate" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Fee Rate
                  </label>
                  <input
                    id="paper-fee-rate"
                    type="number"
                    step="0.0001"
                    value={feeRate}
                    onChange={(e) => setFeeRate(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="paper-slippage" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    Slippage (bps)
                  </label>
                  <input
                    id="paper-slippage"
                    type="number"
                    step="0.5"
                    value={slippageBps}
                    onChange={(e) => setSlippageBps(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
                <div>
                  <label htmlFor="paper-partial-ratio" className="mb-1 block text-[11px] text-[var(--text-secondary)]">
                    TP1 Partial Exit Ratio
                  </label>
                  <input
                    id="paper-partial-ratio"
                    type="number"
                    step="0.1"
                    min={0.1}
                    max={1}
                    value={partialRatio}
                    onChange={(e) => setPartialRatio(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-2.5 py-1.5 font-mono"
                  />
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-4">
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={dailyLossLockoutEnabled}
                    onChange={(e) => setDailyLossLockoutEnabled(e.target.checked)}
                  />
                  <span>Daily loss lockout enabled</span>
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={moveStopToBeAfterTp1}
                    onChange={(e) => setMoveStopToBeAfterTp1(e.target.checked)}
                  />
                  <span>Move stop-loss to breakeven after TP1</span>
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={autoExecute}
                    onChange={(e) => setAutoExecute(e.target.checked)}
                  />
                  <span>Auto-execute validated signals into paper engine</span>
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={tradingPaused}
                    onChange={(e) => setTradingPaused(e.target.checked)}
                  />
                  <span>Pause new paper entries</span>
                </label>
                <Button
                  type="submit"
                  disabled={saveConfigMutation.isPending || !riskConfigQuery.data || riskConfigQuery.isError}
                >
                  {saveConfigMutation.isPending ? "Saving..." : "Save Risk & Paper Settings"}
                </Button>
              </div>

              {saveFeedback ? (
                <p className="text-[var(--market-bullish)]">{saveFeedback}</p>
              ) : null}
              {saveConfigMutation.isError ? (
                <ErrorState error={saveConfigMutation.error} title="Invalid Settings" />
              ) : null}
            </form>
          )}
        </CardContent>
      </Card>
    </PageContainer>
  );
}
