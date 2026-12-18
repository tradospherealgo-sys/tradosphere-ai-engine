import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppProviders, AppRoutes } from "@/App";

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

describe("Operational Controls: Settings, Paper Trading, Alerts & Performance", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders multi-provider AI registry, risk settings, and 72h soak telemetry in Settings", async () => {
    const user = userEvent.setup();
    let activeProvider = "disabled";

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
          candle_integrity: {
            total_pending_confirmation: 0,
            total_missing_intervals: 0,
            streams: [],
          },
          daily_data: { status: "ready" },
          persistence: { enabled: true, connected: true, status: "connected" },
        });
      }
      if (url.endsWith("/ai/providers")) {
        return jsonResponse({
          active_provider: activeProvider,
          allow_fallback: false,
          fallback_providers: [],
          providers: [
            {
              provider_id: "gemini",
              display_name: "Google Gemini",
              adapter_type: "gemini_native",
              configured: true,
              active: activeProvider === "gemini",
              requires_api_key: true,
              base_url: "https://generativelanguage.googleapis.com/v1beta",
              model: "gemini-2.5-flash",
              last_health_ok: true,
              last_checked_at: null,
              last_latency_ms: 120,
              last_error: null,
              total_requests: 2,
              total_tokens: 340,
            },
          ],
        });
      }
      if (url.endsWith("/ai/providers/select") && init?.method === "PUT") {
        activeProvider = "gemini";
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
              model: "gemini-2.5-flash",
              last_health_ok: true,
              last_checked_at: null,
              last_latency_ms: 120,
              last_error: null,
              total_requests: 2,
              total_tokens: 340,
            },
          ],
        });
      }
      if (url.endsWith("/risk/config")) {
        return jsonResponse({
          risk_config: {
            risk_per_trade_pct: "0.01",
            max_daily_loss_pct: "0.03",
            max_daily_loss_abs: null,
            max_open_positions: 3,
            max_total_exposure_pct: "1.0",
            max_exposure_per_instrument_pct: "0.4",
            max_exposure_per_underlying_pct: "0.5",
            min_stop_distance_pct: "0.001",
            max_stop_distance_pct: "0.15",
            min_risk_reward: "1.5",
            cooldown_minutes_after_loss: 15,
            cooldown_minutes_between_trades: 5,
            daily_loss_lockout_enabled: true,
            options_max_premium_risk_pct: "0.015",
            options_min_expiry_hours: "4.0",
            options_max_spread_pct: "0.08",
            options_min_oi_contracts: "10",
            options_max_quote_age_seconds: 120,
          },
          paper_config: {
            starting_balance: "10000",
            fee_rate: "0.0005",
            slippage_bps: "5",
            partial_exit_ratio: "0.5",
            move_stop_to_breakeven_after_tp1: true,
            auto_execute_signals: true,
            is_trading_paused: false,
          },
        });
      }
      if (url.endsWith("/paper/account")) {
        return jsonResponse({
          id: "acc-1",
          account_key: "default",
          paper_only: true,
          starting_balance: "10000",
          cash_balance: "10000",
          equity: "10000",
          realized_pnl: "0",
          unrealized_pnl: "0",
          total_fees_paid: "0",
          total_slippage_paid: "0",
          daily_realized_pnl: "0",
          daily_utc_date: "2026-12-16",
          open_positions_count: 0,
          is_trading_paused: false,
          updated_at: "2026-12-16T12:00:00Z",
        });
      }
      if (url.endsWith("/monitoring/status")) {
        return jsonResponse({
          enabled: true,
          is_running: true,
          auto_execute_paper: true,
          evaluations_total: 12,
          accepted_signals_total: 2,
          rejected_signals_total: 10,
          duplicate_evals_skipped: 0,
          paper_executions_total: 2,
          paper_rejections_total: 0,
        });
      }
      if (url.endsWith("/health/system")) {
        return jsonResponse({ rss_mb: 145.5, cpu_pct: 3.2, pid: 1234 });
      }
      if (url.endsWith("/monitoring/soak")) {
        return jsonResponse({
          started_at: "2026-12-16T10:00:00Z",
          uptime_seconds: 7200,
          uptime_hours: 2.0,
          target_hours: 72.0,
          soak_72h_completed: false,
          status_note: "Soak monitoring active",
          current_rss_mb: 145.5,
          peak_rss_mb: 150.0,
          current_cpu_pct: 3.2,
          total_snapshots: 120,
          total_ws_reconnects: 0,
          total_db_failed_writes: 0,
          total_worker_restarts: 0,
        });
      }
      return jsonResponse({});
    });

    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/settings"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(await screen.findByText("Google Gemini")).toBeInTheDocument();
    expect(await screen.findByText(/145\.5 MB/i)).toBeInTheDocument();
    expect(await screen.findByText(/2\.00h \/ 72h/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Activate" }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Selected" })).toBeInTheDocument();
    });
  });

  it("supports Alerts acknowledge/resolve and Performance summary rendering", async () => {
    const user = userEvent.setup();
    let alertStatus: "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED" = "ACTIVE";

    vi.spyOn(window, "fetch").mockImplementation(async (input) => {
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
          candle_integrity: {
            total_pending_confirmation: 0,
            total_missing_intervals: 0,
            streams: [],
          },
          daily_data: { status: "ready" },
          persistence: { enabled: true, connected: true, status: "connected" },
        });
      }
      if (url.includes("/alerts/a1/acknowledge")) {
        alertStatus = "ACKNOWLEDGED";
        return jsonResponse({
          id: "a1",
          alert_key: "risk:BTCUSD:REJECT",
          category: "RISK",
          severity: "WARNING",
          symbol: "BTCUSD",
          title: "Risk Gate Blocked BTCUSD",
          message: "Max daily loss limit reached",
          status: alertStatus,
          occurrence_count: 1,
          first_seen_at: "2026-12-16T12:00:00Z",
          last_seen_at: "2026-12-16T12:00:00Z",
          resolved_at: null,
        });
      }
      if (url.includes("/alerts")) {
        return jsonResponse({
          total: 1,
          limit: 50,
          offset: 0,
          items: [
            {
              id: "a1",
              alert_key: "risk:BTCUSD:REJECT",
              category: "RISK",
              severity: "WARNING",
              symbol: "BTCUSD",
              title: "Risk Gate Blocked BTCUSD",
              message: "Max daily loss limit reached",
              status: alertStatus,
              occurrence_count: 1,
              first_seen_at: "2026-12-16T12:00:00Z",
              last_seen_at: "2026-12-16T12:00:00Z",
              resolved_at: null,
            },
          ],
        });
      }
      if (url.includes("/performance/summary")) {
        return jsonResponse({
          execution_mode_filter: "all",
          total_journal_entries: 4,
          accepted_signals: 3,
          rejected_signals: 1,
          executed_trades: 2,
          winning_trades: 2,
          losing_trades: 0,
          breakeven_trades: 0,
          win_rate: "1.0",
          gross_pnl: "420.00",
          net_pnl: "410.50",
          total_fees: "9.50",
          total_slippage: "2.00",
          profit_factor: null,
          average_realized_r: "1.75",
          expectancy: "205.25",
          by_instrument: [
            {
              key: "BTCUSD",
              trades: 2,
              wins: 2,
              losses: 0,
              breakevens: 0,
              win_rate: "1.0",
              gross_pnl: "420.00",
              net_pnl: "410.50",
              total_fees: "9.50",
              total_slippage: "2.00",
              profit_factor: null,
              average_r: "1.75",
            },
          ],
          by_strategy: [],
          daily_series: [
            {
              utc_date: "2026-12-16",
              trades: 2,
              net_pnl: "410.50",
              cumulative_net_pnl: "410.50",
            },
          ],
          disclaimer: "Paper results do not guarantee future performance.",
        });
      }
      return jsonResponse({});
    });

    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/alerts"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(await screen.findByText("Risk Gate Blocked BTCUSD")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Ack" }));
    await waitFor(() => {
      expect(screen.getByText("ACKNOWLEDGED")).toBeInTheDocument();
    });

    await user.click(screen.getByRole("link", { name: "Performance" }));
    expect((await screen.findAllByText("410.50")).length).toBeGreaterThanOrEqual(1);
    expect((await screen.findAllByText("BTCUSD")).length).toBeGreaterThanOrEqual(1);
  });
});
