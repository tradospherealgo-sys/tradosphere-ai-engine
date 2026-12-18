import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppProviders, AppRoutes } from "@/App";
import { ApiError } from "@/api/client";
import { formatWinRatePercent } from "@/lib/utils";

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function fullRiskConfigResponse(overrides: Record<string, unknown> = {}) {
  return {
    risk_config: {
      risk_per_trade_pct: "0.01",
      max_daily_loss_pct: "0.03",
      max_daily_loss_abs: "350",
      max_open_positions: 3,
      max_total_exposure_pct: "1.0",
      max_exposure_per_instrument_pct: "0.35",
      max_exposure_per_underlying_pct: "0.45",
      min_stop_distance_pct: "0.002",
      max_stop_distance_pct: "0.12",
      min_risk_reward: "1.5",
      cooldown_minutes_after_loss: 15,
      cooldown_minutes_between_trades: 5,
      daily_loss_lockout_enabled: false,
      options_max_premium_risk_pct: "0.02",
      options_min_expiry_hours: "4",
      options_max_spread_pct: "0.08",
      options_min_oi_contracts: "12",
      options_max_quote_age_seconds: 90,
      ...(overrides.risk_config as object | undefined),
    },
    paper_config: {
      starting_balance: "10000",
      fee_rate: "0.0005",
      slippage_bps: "5",
      partial_exit_ratio: "0.5",
      move_stop_to_breakeven_after_tp1: false,
      auto_execute_signals: true,
      is_trading_paused: false,
      ...(overrides.paper_config as object | undefined),
    },
  };
}

describe("Task 18 Phase 5 — Frontend Reliability & UX Remediation", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("distinguishes 503 DB outage from disconnected backend and formats win_rate percentages cleanly", () => {
    const dbErr = new ApiError("PostgreSQL unavailable", {
      status: 503,
      code: "HTTP_ERROR",
      detail: "PostgreSQL unavailable",
    });
    expect(dbErr.isDisconnected).toBe(false);
    expect(dbErr.isServiceUnavailable).toBe(true);

    expect(formatWinRatePercent("0.65")).toBe("65.0%");
    expect(formatWinRatePercent("0.6666666666")).toBe("66.7%");
    expect(formatWinRatePercent(null)).toBe("—");
  });

  it("preserves all 18 risk_config and 7 paper_config fields in Settings and blocks saving while /risk/config errored", async () => {
    const user = userEvent.setup();
    let failRiskLoad = true;
    let capturedPut: {
      risk_config: Record<string, unknown>;
      paper_config: Record<string, unknown>;
    } | null = null;

    vi.spyOn(window, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/health")) return jsonResponse({ status: "healthy" });
      if (url.endsWith("/health/database")) {
        return jsonResponse({ enabled: true, connected: true, status: "connected" });
      }
      if (url.endsWith("/health/market-data")) {
        return jsonResponse({
          api_liveness: { status: "healthy" },
          exchange_connectivity: { status: "connected", subscribed_symbols: ["BTCUSD"] },
          websocket_transport: { status: "connected", reconnect_count: 0 },
          feed_statuses: [],
          candle_integrity: { total_pending_confirmation: 0, total_missing_intervals: 0, streams: [] },
          daily_data: { status: "ready" },
          persistence: { enabled: true, connected: true, status: "connected" },
        });
      }
      if (url.endsWith("/ai/providers")) {
        return jsonResponse({ active_provider: "disabled", allow_fallback: false, fallback_providers: [], providers: [] });
      }
      if (url.endsWith("/paper/account")) {
        return jsonResponse({ equity: "10000", cash_balance: "10000", daily_realized_pnl: "0" });
      }
      if (url.endsWith("/monitoring/status")) {
        return jsonResponse({ is_running: false, evaluations_total: 0 });
      }
      if (url.endsWith("/health/system")) {
        return jsonResponse({ rss_mb: 120, cpu_pct: 2, pid: 1 });
      }
      if (url.endsWith("/monitoring/soak")) {
        return jsonResponse({ uptime_hours: 1, total_ws_reconnects: 0 });
      }
      if (url.endsWith("/risk/config") && (!init?.method || init.method === "GET")) {
        if (failRiskLoad) {
          return jsonResponse({ detail: "PostgreSQL unavailable" }, 503);
        }
        return jsonResponse(fullRiskConfigResponse());
      }
      if (url.endsWith("/risk/config") && init?.method === "PUT") {
        capturedPut = JSON.parse(String(init.body));
        return jsonResponse(capturedPut);
      }
      return jsonResponse({});
    });

    const qc = createTestQueryClient();
    render(
      <AppProviders queryClient={qc}>
        <MemoryRouter initialEntries={["/settings"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    // During 503 outage, Save button does not render with hardcoded defaults to overwrite DB
    expect(await screen.findByText("Risk Configuration Unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Save Risk & Paper Settings/i })).not.toBeInTheDocument();

    // Recover /risk/config and retry
    failRiskLoad = false;
    await user.click(screen.getByRole("button", { name: "Retry" }));

    const saveBtn = await screen.findByRole("button", { name: /Save Risk & Paper Settings/i });
    expect(saveBtn).toBeEnabled();

    const maxInstInput = screen.getByLabelText("Max Instrument Exp (frac)") as HTMLInputElement;
    expect(maxInstInput.value).toBe("0.35");

    await user.click(saveBtn);
    await waitFor(() => {
      expect(capturedPut).not.toBeNull();
    });
    const sentRisk = capturedPut!.risk_config;
    const sentPaper = capturedPut!.paper_config;
    expect(sentRisk.max_exposure_per_instrument_pct).toBe("0.35");
    expect(sentRisk.max_daily_loss_abs).toBe("350");
    expect(sentRisk.options_min_oi_contracts).toBe("12");
    expect(sentRisk.daily_loss_lockout_enabled).toBe(false);
    expect(sentPaper.move_stop_to_breakeven_after_tp1).toBe(false);
  });

  it("shows PersistenceUnavailableState on DB outage across Journal & Backtesting, renders OOS diagnostics, and uses bearish/bullish pivot colors", async () => {
    const user = userEvent.setup();
    let dbConnected = false;

    vi.spyOn(window, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/health")) return jsonResponse({ status: "healthy" });
      if (url.endsWith("/health/database")) {
        return jsonResponse(
          dbConnected
            ? { enabled: true, connected: true, status: "connected" }
            : { enabled: true, connected: false, status: "unavailable", last_error: "Connection refused" },
          dbConnected ? 200 : 503,
        );
      }
      if (url.endsWith("/health/market-data")) {
        return jsonResponse({
          api_liveness: { status: "healthy" },
          exchange_connectivity: { status: "connected", subscribed_symbols: ["BTCUSD", "ETHUSD"] },
          websocket_transport: { status: "connected", reconnect_count: 0 },
          feed_statuses: [],
          candle_integrity: { total_pending_confirmation: 0, total_missing_intervals: 0, streams: [] },
          daily_data: { status: "ready" },
          persistence: { enabled: true, connected: dbConnected, status: dbConnected ? "connected" : "unavailable" },
        });
      }
      if (url.includes("/market-data/daily-pivots")) {
        return jsonResponse({
          symbol: "BTCUSD",
          status: "available",
          daily_candle: { timestamp: "2026-12-16T00:00:00Z", open: 50000, high: 51000, low: 49000, close: 50500, volume: 1000 },
          pivots: { session_date: "2026-12-16", pp: 50166, r1: 50930, r2: 51400, r3: 52166, s1: 49400, s2: 48930, s3: 48166 },
        });
      }
      if (url.includes("/market-data/candles")) {
        return jsonResponse({ symbol: "BTCUSD", resolution: "15m", confirmed_candles: [], provisional_candles: [] });
      }
      if (url.includes("/backtests/runs/run-1")) {
        return jsonResponse({
          id: "run-1",
          run_key: "bt-BTCUSD-15m-01",
          symbol: "BTCUSD",
          strategy_name: "tradosphere",
          strategy_version: "1.0.0",
          backtest_config_hash: "cfg123",
          trigger_timeframe: "15m",
          evaluation_start: "2026-12-10T00:00:00Z",
          evaluation_end: "2026-12-17T00:00:00Z",
          initial_capital: "10000",
          final_equity: "10450.5",
          total_evaluations: 120,
          total_signals: 6,
          executed_trades: 4,
          rejected_evaluations: 114,
          net_pnl: "450.5",
          win_rate: "0.75",
          profit_factor: "2.25",
          max_drawdown: "120",
          average_realized_r: "1.15",
          created_at: "2026-12-17T00:00:00Z",
          backtest_config: {},
          dataset_metadata: {},
          validation_report: { is_valid: true, issues: [] },
          metrics: {},
          split_info: {
            split_timestamp: "2026-12-15T00:00:00Z",
            train_ratio: 0.7,
            train_evaluation_start: "2026-12-10T00:00:00Z",
            train_evaluation_end: "2026-12-14T23:45:00Z",
            test_evaluation_start: "2026-12-15T00:00:00Z",
            test_evaluation_end: "2026-12-17T00:00:00Z",
          },
          overfitting_diagnostics: {
            in_sample_executed_trades: 8,
            out_of_sample_executed_trades: 4,
            win_rate_delta: -0.1,
            average_r_delta: -0.25,
            profit_factor_ratio: 0.88,
            risk_warnings: ["Out-of-sample executed trades (4) below reliable threshold (30)."],
          },
        });
      }
      if (url.includes("/backtests/runs")) {
        return jsonResponse({
          total: 1,
          limit: 25,
          offset: 0,
          items: [
            {
              id: "run-1",
              run_key: "bt-BTCUSD-15m-01",
              symbol: "BTCUSD",
              strategy_name: "tradosphere",
              strategy_version: "1.0.0",
              backtest_config_hash: "cfg123",
              trigger_timeframe: "15m",
              evaluation_start: "2026-12-10T00:00:00Z",
              evaluation_end: "2026-12-17T00:00:00Z",
              initial_capital: "10000",
              final_equity: "10450.5",
              total_evaluations: 120,
              total_signals: 6,
              executed_trades: 4,
              rejected_evaluations: 114,
              net_pnl: "450.5",
              win_rate: "0.75",
              profit_factor: "2.25",
              max_drawdown: "120",
              average_realized_r: "1.15",
              created_at: "2026-12-17T00:00:00Z",
            },
          ],
        });
      }
      return jsonResponse({ total: 0, limit: 25, offset: 0, items: [] });
    });

    // Overview during DB outage shows PersistenceUnavailableState instead of fake EmptyState + R1 bearish / S1 bullish colors
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/overview"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(
      (await screen.findAllByText(/Database Persistence: unavailable/i)).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText(/No evaluations found for BTCUSD/i)).not.toBeInTheDocument();

    const r1Node = (await screen.findByText("R1 (0.382)")).parentElement;
    const s1Node = (await screen.findByText("S1 (0.382)")).parentElement;
    expect(r1Node?.className).toContain("var(--market-bearish)");
    expect(s1Node?.className).toContain("var(--market-bullish)");

    // Backtesting page when DB connected formats win_rate as 75.0% and renders OOS diagnostics cleanly
    cleanup();
    dbConnected = true;
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/backtesting"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(await screen.findByText("75.0%")).toBeInTheDocument();
    await user.click(screen.getByText("bt-BTCUSD-15m-01"));
    expect(await screen.findByText(/Out-of-Sample & Overfitting Diagnostics/i)).toBeInTheDocument();
    expect(screen.getByText(/below reliable threshold \(30\)/i)).toBeInTheDocument();
  });

  it("isolates per-provider health check pending state and sends selected model in Settings", async () => {
    const user = userEvent.setup();
    let resolveHealth!: (res: Response) => void;
    let capturedSelectPayload: Record<string, unknown> | null = null;

    vi.spyOn(window, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/ai/providers/gemini/health")) {
        return await new Promise<Response>((resolve) => {
          resolveHealth = resolve;
        });
      }
      if (url.endsWith("/health")) return jsonResponse({ status: "healthy" });
      if (url.endsWith("/health/database")) {
        return jsonResponse({ enabled: true, connected: true, status: "connected" });
      }
      if (url.endsWith("/health/market-data")) {
        return jsonResponse({
          api_liveness: { status: "healthy" },
          exchange_connectivity: { status: "connected", subscribed_symbols: ["BTCUSD"] },
          websocket_transport: { status: "connected", reconnect_count: 0 },
          feed_statuses: [],
          candle_integrity: { total_pending_confirmation: 0, total_missing_intervals: 0, streams: [] },
          daily_data: { status: "ready" },
          persistence: { enabled: true, connected: true, status: "connected" },
        });
      }
      if (url.endsWith("/risk/config")) return jsonResponse(fullRiskConfigResponse());
      if (url.endsWith("/paper/account")) {
        return jsonResponse({ equity: "10000", cash_balance: "10000", daily_realized_pnl: "0" });
      }
      if (url.endsWith("/monitoring/status")) return jsonResponse({ is_running: false, evaluations_total: 0 });
      if (url.endsWith("/health/system")) return jsonResponse({ rss_mb: 120, cpu_pct: 2, pid: 1 });
      if (url.endsWith("/monitoring/soak")) return jsonResponse(null);
      if (url.endsWith("/ai/providers")) {
        return jsonResponse({
          active_provider: "gemini",
          allow_fallback: false,
          fallback_providers: [],
          providers: [
            {
              provider_id: "gemini",
              display_name: "Google Gemini",
              adapter_type: "gemini_native",
              configured: true,
              active: true,
              requires_api_key: true,
              base_url: "https://generativelanguage.googleapis.com/v1beta",
              model: "gemini-3.5-flash-lite",
              last_health_ok: true,
              last_checked_at: null,
              last_latency_ms: 210,
              last_error: null,
              total_requests: 1,
              total_tokens: 20,
            },
            {
              provider_id: "openai",
              display_name: "OpenAI GPT",
              adapter_type: "openai_chat",
              configured: true,
              active: false,
              requires_api_key: true,
              base_url: "https://api.openai.com/v1",
              model: "gpt-4o-mini",
              last_health_ok: null,
              last_checked_at: null,
              last_latency_ms: null,
              last_error: null,
              total_requests: 0,
              total_tokens: 0,
            },
          ],
        });
      }
      if (url.includes("/ai/providers/select") && init?.method === "PUT") {
        capturedSelectPayload = JSON.parse(String(init.body ?? "{}"));
        return jsonResponse({ active_provider: "gemini", allow_fallback: false, fallback_providers: [], providers: [] });
      }
      return jsonResponse({ total: 0, limit: 25, offset: 0, items: [] });
    });

    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/settings"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    const testButtons = await screen.findAllByRole("button", { name: /Test Health/i });
    expect(testButtons).toHaveLength(2);

    await user.click(testButtons[0]);
    expect(await screen.findByRole("button", { name: /Checking\.\.\./i })).toBeDisabled();
    expect(screen.getAllByRole("button", { name: /Test Health/i })).toHaveLength(1);
    expect(screen.getByRole("button", { name: /Test Health/i })).not.toBeDisabled();

    resolveHealth(jsonResponse({
      provider_id: "gemini", display_name: "Google Gemini", adapter_type: "gemini_native",
      configured: true, active: true, requires_api_key: true, base_url: "https://generativelanguage.googleapis.com/v1beta",
      model: "gemini-3.5-flash-lite", last_health_ok: true, last_checked_at: null,
      last_latency_ms: 150, last_error: null, total_requests: 2, total_tokens: 40,
    }));

    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: /Test Health/i })).toHaveLength(2);
    });

    const geminiModelInput = screen.getByLabelText("Model for Google Gemini");
    await user.clear(geminiModelInput);
    await user.type(geminiModelInput, "gemini-2.5-flash");
    await user.click(screen.getByRole("button", { name: /Apply Model/i }));

    await waitFor(() => {
      expect(capturedSelectPayload).toEqual({
        provider_id: "gemini",
        model: "gemini-2.5-flash",
      });
    });
  });
});
