import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppProviders, AppRoutes } from "@/App";

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Tradosphere AI Frontend Foundation", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders all nine navigation routes without fabricating live data", async () => {
    vi.spyOn(window, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return Promise.resolve(jsonResponse({ status: "healthy" }));
      }
      if (url.endsWith("/health/database")) {
        return Promise.resolve(
          jsonResponse({
            enabled: false,
            connected: false,
            status: "disabled",
            dialect: null,
            last_checked_at: null,
            last_error: null,
          }),
        );
      }
      if (url.endsWith("/health/market-data")) {
        return Promise.resolve(
          jsonResponse({
            api_liveness: { status: "healthy" },
            exchange_connectivity: {
              status: "connected",
              rest_discovery_ok: true,
              last_discovery_at: null,
              last_discovery_error: null,
              last_backfill_at: null,
              last_backfill_ok: null,
              last_backfill_error: null,
              discovered_total_products: 1,
              eligible_perpetual_count: 1,
              subscribed_symbols: ["BTCUSD"],
              subscribed_resolutions: ["15m"],
            },
            websocket_transport: {
              status: "connected",
              is_connected: true,
              is_running: true,
              reconnect_count: 0,
              desired_subscriptions: {},
              acknowledged_subscriptions: {},
              last_pong_at_monotonic: null,
              last_candle_at_monotonic: null,
              last_ack_at: null,
              last_error: null,
            },
            feed_statuses: [],
            candle_integrity: {
              total_pending_confirmation: 0,
              total_missing_intervals: 0,
              streams: [],
            },
            daily_data: {
              status: "ready",
              expected_completed_session_date: "2026-12-15",
              last_refresh_at: null,
              last_error: null,
              symbols_ready: ["BTCUSD"],
              missing_sessions: {},
            },
            persistence: {
              enabled: false,
              connected: false,
              status: "disabled",
              last_write_at: null,
              last_write_ok: null,
              last_error: null,
              successful_writes: 0,
              failed_writes: 0,
            },
          }),
        );
      }
      if (url.includes("/market-data/candles")) {
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            resolution: "15m",
            confirmed_candles: [],
            provisional_candles: [],
            pending_confirmation: [],
            missing_timestamps: [],
          }),
        );
      }
      if (url.includes("/market-data/daily-pivots")) {
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            status: "missing",
            reason: "No completed daily session",
            daily_candle: null,
            pivots: null,
          }),
        );
      }
      if (url.includes("/market-data/chart-analysis")) {
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            resolution: "15m",
            evaluation_time: "2026-12-16T09:15:00Z",
            is_stale: false,
            is_quiet: false,
            confirmed_candles: [],
            provisional_candles: [],
            pending_confirmation: [],
            missing_timestamps: [],
            ema_period: 9,
            ema_warmup_required: 27,
            ema_ready: false,
            ema_reason: "Insufficient completed candles",
            ema_points: [],
            swings: [],
            sweeps: [],
            swing_retracement: null,
            latest_setup: null,
          }),
        );
      }
      return Promise.resolve(jsonResponse({ detail: "Persistence disabled" }, 503));
    });

    const user = userEvent.setup();
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(
      await screen.findByRole("heading", { name: /AI Intelligence/i }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByTestId("market-status-badge")).toHaveTextContent(
        "Market Live",
      );
    });

    const routeChecks: Array<[string, RegExp]> = [
      ["Overview", /Overview Dashboard/i],
      ["Trading Terminal", /Trading Terminal/i],
      ["Options Analytics", /Options Analytics/i],
      ["Backtesting", /Historical Backtesting/i],
      ["Trade Journal", /Trade Journal/i],
      ["Performance", /Performance Analytics/i],
      ["Alerts", /Operational Alerts/i],
      ["Settings", /Settings & System Diagnostics/i],
      ["AI Intelligence", /AI Intelligence/i],
    ];

    for (const [linkLabel, headingPattern] of routeChecks) {
      await user.click(screen.getByRole("link", { name: linkLabel }));
      expect(
        await screen.findByRole("heading", { name: headingPattern }),
      ).toBeInTheDocument();
    }
  });

  it("persists dark and light theme selection in localStorage", async () => {
    vi.spyOn(window, "fetch").mockResolvedValue(jsonResponse({ status: "healthy" }));

    const user = userEvent.setup();
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    const toggle = await screen.findByTestId("theme-toggle-button");
    expect(document.documentElement.classList.contains("dark")).toBe(false);

    await user.click(toggle);
    await waitFor(() => {
      expect(document.documentElement.classList.contains("dark")).toBe(true);
    });
    expect(window.localStorage.getItem("tradosphere-theme")).toBe("dark");

    await user.click(toggle);
    await waitFor(() => {
      expect(document.documentElement.classList.contains("dark")).toBe(false);
    });
    expect(window.localStorage.getItem("tradosphere-theme")).toBe("light");
  });

  it("renders responsive mobile drawer and explicit API error states when backend is offline", async () => {
    vi.spyOn(window, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));

    const user = userEvent.setup();
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("market-status-badge")).toHaveTextContent(
        "API Offline",
      );
    });
    expect(
      (await screen.findAllByText("Backend Service Disconnected")).length,
    ).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: "Open navigation menu" }));
    const mobileDialog = screen.getByRole("dialog", { name: "Mobile Navigation" });
    expect(mobileDialog).toBeInTheDocument();

    await user.click(
      screen.getAllByRole("link", { name: "Trading Terminal" })[1],
    );
    expect(
      await screen.findByRole("heading", { name: /Trading Terminal/i }),
    ).toBeInTheDocument();
  });
});
