import { useMemo, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  Activity,
  Bell,
  Menu,
  Moon,
  Sun,
  WifiOff,
} from "lucide-react";
import { useDatabaseHealthQuery, useMarketDataHealthQuery } from "@/api/hooks";
import { useTheme } from "@/lib/theme";
import { useWorkspace } from "@/lib/workspace";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Dialog } from "../ui/dialog";
import { Select } from "../ui/select";
import { NAV_ITEMS } from "./navigation";

export function Header({ onOpenMobileNav }: { onOpenMobileNav: () => void }) {
  const { theme, toggleTheme } = useTheme();
  const { symbol, setSymbol, defaultInstruments } = useWorkspace();
  const location = useLocation();
  const [notificationsOpen, setNotificationsOpen] = useState(false);

  const marketHealth = useMarketDataHealthQuery();
  const dbHealth = useDatabaseHealthQuery();

  const currentPage = useMemo(() => {
    return (
      NAV_ITEMS.find((item) =>
        item.path === "/"
          ? location.pathname === "/"
          : location.pathname.startsWith(item.path),
      ) ?? NAV_ITEMS[0]
    );
  }, [location.pathname]);

  const instrumentOptions = useMemo(() => {
    const subscribed =
      marketHealth.data?.exchange_connectivity?.subscribed_symbols ?? [];
    return Array.from(new Set([...subscribed, ...defaultInstruments]));
  }, [marketHealth.data, defaultInstruments]);

  const systemNotifications = useMemo(() => {
    const items: Array<{ level: "warning" | "info"; title: string; detail: string }> =
      [];
    if (marketHealth.isError) {
      items.push({
        level: "warning",
        title: "Market Data Service Unreachable",
        detail: "FastAPI backend did not respond to /health/market-data.",
      });
    } else if (marketHealth.data?.exchange_connectivity) {
      const mh = marketHealth.data;
      if (mh.exchange_connectivity.status !== "connected") {
        items.push({
          level: "warning",
          title: `Exchange REST: ${mh.exchange_connectivity.status}`,
          detail:
            mh.exchange_connectivity.last_discovery_error ??
            mh.exchange_connectivity.last_backfill_error ??
            "Exchange connectivity requires attention.",
        });
      }
      if ((mh.candle_integrity?.total_missing_intervals ?? 0) > 0) {
        items.push({
          level: "warning",
          title: `${mh.candle_integrity.total_missing_intervals} Missing Candle Interval(s)`,
          detail: "Detected missing OHLCV intervals pending REST backfill.",
        });
      }
      if (
        mh.daily_data?.status === "degraded" ||
        mh.daily_data?.status === "missing"
      ) {
        items.push({
          level: "warning",
          title: `Daily Session Data: ${mh.daily_data.status}`,
          detail:
            mh.daily_data.last_error ??
            "Previous completed UTC daily session is not yet available.",
        });
      }
    }
    if (dbHealth.data?.enabled && !dbHealth.data.connected) {
      items.push({
        level: "warning",
        title: "PostgreSQL Persistence Unavailable",
        detail: "Database is enabled but currently unreachable.",
      });
    }
    return items;
  }, [marketHealth.isError, marketHealth.data, dbHealth.data]);

  const renderMarketStatusBadge = () => {
    if (marketHealth.isLoading) {
      return (
        <Badge variant="neutral" data-testid="market-status-badge">
          Connecting…
        </Badge>
      );
    }
    if (marketHealth.isError || !marketHealth.data?.exchange_connectivity) {
      return (
        <Badge variant="bearish" data-testid="market-status-badge">
          <WifiOff className="h-3 w-3" />
          API Offline
        </Badge>
      );
    }
    const exchange = marketHealth.data.exchange_connectivity.status;
    const ws = marketHealth.data.websocket_transport?.status;
    if (exchange === "connected" && ws === "connected") {
      return (
        <Badge variant="bullish" data-testid="market-status-badge">
          <Activity className="h-3 w-3" />
          Market Live
        </Badge>
      );
    }
    if (exchange === "disabled") {
      return (
        <Badge variant="neutral" data-testid="market-status-badge">
          Feed Disabled
        </Badge>
      );
    }
    return (
      <Badge variant="warning" data-testid="market-status-badge">
        Exchange: {exchange}
      </Badge>
    );
  };

  return (
    <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-[var(--border-default)] bg-[var(--bg-surface)] px-3 sm:px-5">
      <div className="flex items-center gap-2.5 min-w-0">
        <Button
          variant="ghost"
          size="icon"
          className="lg:hidden"
          aria-label="Open navigation menu"
          onClick={onOpenMobileNav}
        >
          <Menu className="h-4 w-4" />
        </Button>

        <div className="flex items-center gap-2 min-w-0">
          <span className="text-sm font-semibold tracking-tight text-[var(--text-primary)] truncate">
            {currentPage.label}
          </span>
          <span className="hidden text-xs text-[var(--text-muted)] sm:inline">
            / Tradosphere AI
          </span>
        </div>
      </div>

      <div className="flex items-center gap-2 sm:gap-2.5">
        <label className="sr-only" htmlFor="global-instrument-select">
          Active Instrument
        </label>
        <Select
          id="global-instrument-select"
          aria-label="Active Instrument"
          value={symbol}
          onChange={(e) => setSymbol(e.target.value)}
          className="w-28 sm:w-32"
        >
          {instrumentOptions.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </Select>

        <div className="hidden sm:flex">{renderMarketStatusBadge()}</div>

        <Button
          variant="outline"
          size="icon"
          aria-label="Notifications"
          onClick={() => setNotificationsOpen(true)}
          className="relative"
        >
          <Bell className="h-4 w-4" />
          {systemNotifications.length > 0 ? (
            <span
              className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-[var(--status-warning)]"
              aria-hidden="true"
            />
          ) : null}
        </Button>

        <Button
          variant="outline"
          size="icon"
          aria-label={
            theme === "dark" ? "Switch to light theme" : "Switch to dark theme"
          }
          onClick={toggleTheme}
          data-testid="theme-toggle-button"
        >
          {theme === "dark" ? (
            <Sun className="h-4 w-4" />
          ) : (
            <Moon className="h-4 w-4" />
          )}
        </Button>
      </div>

      <Dialog
        open={notificationsOpen}
        onClose={() => setNotificationsOpen(false)}
        title="System Notifications"
        description="Live operational alerts reported by the Tradosphere backend."
      >
        {systemNotifications.length === 0 ? (
          <p className="text-xs text-[var(--text-secondary)]">
            No active backend warnings or integrity alerts.
          </p>
        ) : (
          <ul className="space-y-2.5">
            {systemNotifications.map((item, idx) => (
              <li
                key={idx}
                className="rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-3"
              >
                <div className="text-xs font-semibold text-[var(--text-primary)]">
                  {item.title}
                </div>
                <div className="mt-0.5 text-xs text-[var(--text-secondary)]">
                  {item.detail}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Dialog>
    </header>
  );
}
