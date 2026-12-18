import {
  Clock,
  Maximize2,
  Pause,
  Play,
  RefreshCw,
} from "lucide-react";
import type { SupportedResolution } from "@/api/types";
import type { ChartOverlayConfig } from "@/lib/chartAdapters";
import type { TimezoneDisplay } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";

const RESOLUTIONS: readonly SupportedResolution[] = ["5m", "15m", "1h", "4h"];

const OVERLAY_TOGGLES: Array<{
  key: keyof ChartOverlayConfig;
  label: string;
}> = [
  { key: "showEma9", label: "EMA 9" },
  { key: "showSwings", label: "Swings" },
  { key: "showSweeps", label: "Sweeps" },
  { key: "showDailyPivots", label: "Daily Pivots" },
  { key: "showSwingFib", label: "Swing Fib" },
  { key: "showSetup", label: "Setup" },
  { key: "showVolume", label: "Volume" },
  { key: "includeProvisional", label: "Provisional" },
];

interface ChartToolbarProps {
  symbol: string;
  onSymbolChange: (symbol: string) => void;
  instrumentOptions: string[];
  resolution: SupportedResolution;
  onResolutionChange: (resolution: SupportedResolution) => void;
  overlays: ChartOverlayConfig;
  onToggleOverlay: (key: keyof ChartOverlayConfig) => void;
  timezoneMode: TimezoneDisplay;
  onToggleTimezone: () => void;
  autoRefresh: boolean;
  onToggleAutoRefresh: () => void;
  onResetView: () => void;
  onManualSync: () => void;
}

export function ChartToolbar({
  symbol,
  onSymbolChange,
  instrumentOptions,
  resolution,
  onResolutionChange,
  overlays,
  onToggleOverlay,
  timezoneMode,
  onToggleTimezone,
  autoRefresh,
  onToggleAutoRefresh,
  onResetView,
  onManualSync,
}: ChartToolbarProps) {
  return (
    <div className="flex flex-col gap-2.5 rounded-[var(--radius-lg)] border border-[var(--border-default)] bg-[var(--bg-surface)] p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="Chart Instrument"
            value={symbol}
            onChange={(e) => onSymbolChange(e.target.value)}
            className="w-28"
          >
            {instrumentOptions.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </Select>

          <div
            role="group"
            aria-label="Chart Timeframe"
            className="flex items-center rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] p-0.5"
          >
            {RESOLUTIONS.map((tf) => (
              <Button
                key={tf}
                size="sm"
                variant={resolution === tf ? "default" : "ghost"}
                onClick={() => onResolutionChange(tf)}
                className="h-7 px-2.5 font-mono text-xs"
              >
                {tf.toUpperCase()}
              </Button>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={onResetView}
            aria-label="Reset chart view"
          >
            <Maximize2 className="h-3.5 w-3.5" />
            Reset View
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={onToggleTimezone}
            aria-label="Toggle chart timezone"
          >
            <Clock className="h-3.5 w-3.5" />
            {timezoneMode === "utc" ? "UTC" : "Local"}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={onToggleAutoRefresh}
            aria-pressed={autoRefresh}
          >
            {autoRefresh ? (
              <>
                <Pause className="h-3.5 w-3.5" />
                Live 10s
              </>
            ) : (
              <>
                <Play className="h-3.5 w-3.5" />
                Paused
              </>
            )}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={onManualSync}
            aria-label="Sync chart data"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Sync
          </Button>
        </div>
      </div>

      <div
        className="flex flex-wrap items-center gap-1.5 border-t border-[var(--border-subtle)] pt-2"
        role="group"
        aria-label="Indicator and Overlay Toggles"
      >
        <span className="mr-1 text-[11px] font-medium text-[var(--text-muted)]">
          Overlays:
        </span>
        {OVERLAY_TOGGLES.map((item) => {
          const active = overlays[item.key];
          return (
            <Button
              key={item.key}
              size="sm"
              variant={active ? "secondary" : "ghost"}
              aria-pressed={active}
              onClick={() => onToggleOverlay(item.key)}
              className="h-7 px-2.5 text-xs"
            >
              {item.label}
            </Button>
          );
        })}
      </div>
    </div>
  );
}
