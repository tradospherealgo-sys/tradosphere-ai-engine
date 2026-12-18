import { useEffect, useState } from "react";
import type {
  ChartAnalysisResponse,
  DailyPivotsResponse,
  LiquiditySweep,
} from "@/api/types";
import type { ChartOverlayConfig } from "@/lib/chartAdapters";
import {
  formatDisplayTimestamp,
  formatNumeric,
  formatPriceAdaptive,
  type TimezoneDisplay,
} from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

interface OverlayLegendProps {
  analysis: ChartAnalysisResponse | undefined;
  dailyPivots: DailyPivotsResponse | undefined;
  overlays: ChartOverlayConfig;
  timezoneMode: TimezoneDisplay;
}

export function OverlayLegend({
  analysis,
  dailyPivots,
  overlays,
  timezoneMode,
}: OverlayLegendProps) {
  const [selectedSweep, setSelectedSweep] = useState<LiquiditySweep | null>(
    null,
  );

  useEffect(() => {
    setSelectedSweep(null);
  }, [analysis?.symbol, analysis?.resolution]);

  const activeSweep =
    selectedSweep ??
    (analysis?.sweeps && analysis.sweeps.length > 0
      ? analysis.sweeps[analysis.sweeps.length - 1]
      : null);

  return (
    <div className="space-y-3 rounded-[var(--radius-lg)] border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-semibold text-[var(--text-primary)]">
            Chart Legend & Overlays
          </span>

          {overlays.showEma9 ? (
            <Badge variant={analysis?.ema_ready ? "info" : "warning"}>
              EMA 9:{" "}
              {analysis?.ema_ready && analysis.ema_points.length > 0
                ? formatPriceAdaptive(
                    analysis.ema_points[analysis.ema_points.length - 1].value,
                  )
                : "Unavailable (warm-up/gaps)"}
            </Badge>
          ) : null}

          {overlays.showDailyPivots ? (
            <Badge
              variant={
                dailyPivots?.status === "available" ? "neutral" : "warning"
              }
            >
              Daily Pivots:{" "}
              {dailyPivots?.status === "available" && dailyPivots.pivots
                ? `PP ${formatPriceAdaptive(dailyPivots.pivots.pp)} (Res/Sup)`
                : (dailyPivots?.status ?? "unavailable")}
            </Badge>
          ) : null}

          {overlays.showSwingFib ? (
            <Badge variant="neutral">
              Swing Fib:{" "}
              {analysis?.swing_retracement
                ? `${analysis.swing_retracement.direction.toUpperCase()} (${formatPriceAdaptive(analysis.swing_retracement.anchor_low.price)} – ${formatPriceAdaptive(analysis.swing_retracement.anchor_high.price)})`
                : "No valid swing pair"}
            </Badge>
          ) : null}

          {overlays.showSwings ? (
            <Badge variant="neutral">
              Confirmed Swings: {analysis?.swings.length ?? 0}
            </Badge>
          ) : null}
        </div>

        {analysis?.ema_ready === false && analysis.ema_reason && overlays.showEma9 ? (
          <span className="text-[11px] text-[var(--status-warning)]">
            {analysis.ema_reason}
          </span>
        ) : null}
      </div>

      {overlays.showDailyPivots &&
      dailyPivots?.status === "available" &&
      dailyPivots.pivots ? (
        <div className="grid grid-cols-2 gap-2 border-t border-[var(--border-subtle)] pt-2.5 font-mono text-[11px] tabular-nums sm:grid-cols-4 lg:grid-cols-7">
          <div className="text-[var(--market-bearish)]">
            R3: {formatPriceAdaptive(dailyPivots.pivots.r3)}
          </div>
          <div className="text-[var(--market-bearish)]">
            R2: {formatPriceAdaptive(dailyPivots.pivots.r2)}
          </div>
          <div className="text-[var(--market-bearish)]">
            R1: {formatPriceAdaptive(dailyPivots.pivots.r1)}
          </div>
          <div className="font-semibold text-[var(--text-primary)]">
            PP: {formatPriceAdaptive(dailyPivots.pivots.pp)}
          </div>
          <div className="text-[var(--market-bullish)]">
            S1: {formatPriceAdaptive(dailyPivots.pivots.s1)}
          </div>
          <div className="text-[var(--market-bullish)]">
            S2: {formatPriceAdaptive(dailyPivots.pivots.s2)}
          </div>
          <div className="text-[var(--market-bullish)]">
            S3: {formatPriceAdaptive(dailyPivots.pivots.s3)}
          </div>
        </div>
      ) : overlays.showDailyPivots && dailyPivots?.reason ? (
        <div className="border-t border-[var(--border-subtle)] pt-2 text-[11px] text-[var(--text-secondary)]">
          Daily Pivots Unavailable: {dailyPivots.reason}
        </div>
      ) : null}

      {overlays.showSweeps && analysis && analysis.sweeps.length > 0 ? (
        <div className="space-y-2 border-t border-[var(--border-subtle)] pt-2.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-[var(--text-muted)]">
              Confirmed Sweeps ({analysis.sweeps.length}):
            </span>
            {analysis.sweeps.map((sw) => {
              const isSelected =
                activeSweep?.sweep_candle_timestamp === sw.sweep_candle_timestamp &&
                activeSweep?.direction === sw.direction;
              return (
                <Button
                  key={`${sw.sweep_candle_timestamp}-${sw.direction}`}
                  size="sm"
                  variant={isSelected ? "secondary" : "ghost"}
                  onClick={() => setSelectedSweep(sw)}
                  className="h-6 px-2 font-mono text-[11px]"
                >
                  {sw.direction === "bullish" ? "▲ Bull" : "▼ Bear"} @{" "}
                  {formatPriceAdaptive(sw.swept_swing.price)}
                </Button>
              );
            })}
          </div>
          {activeSweep ? (
            <div className="grid grid-cols-2 gap-2 rounded-[var(--radius-md)] bg-[var(--bg-surface-subtle)] p-2.5 font-mono text-[11px] sm:grid-cols-4">
              <div>
                <span className="text-[var(--text-muted)]">Sweep Time: </span>
                <span>
                  {formatDisplayTimestamp(
                    activeSweep.sweep_candle_timestamp,
                    timezoneMode,
                  )}
                </span>
              </div>
              <div>
                <span className="text-[var(--text-muted)]">Swing Confirmed: </span>
                <span>
                  {formatDisplayTimestamp(
                    activeSweep.swept_swing.confirmed_at,
                    timezoneMode,
                  )}
                </span>
              </div>
              <div>
                <span className="text-[var(--text-muted)]">Extreme / Reclaim: </span>
                <span>
                  {formatPriceAdaptive(activeSweep.sweep_extreme_price)} /{" "}
                  {formatPriceAdaptive(activeSweep.reclaim_close_price)}
                </span>
              </div>
              <div>
                <span className="text-[var(--text-muted)]">Penetration: </span>
                <span>{(activeSweep.penetration_pct * 100).toFixed(3)}%</span>
              </div>
            </div>
          ) : null}
        </div>
      ) : null}

      {overlays.showSetup && analysis?.latest_setup ? (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-2.5 text-[11px]">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold text-[var(--text-primary)]">
              Persisted Setup Overlay:
            </span>
            <Badge
              variant={
                analysis.latest_setup.direction === "LONG"
                  ? "bullish"
                  : analysis.latest_setup.direction === "SHORT"
                    ? "bearish"
                    : "neutral"
              }
            >
              {analysis.latest_setup.direction}
            </Badge>
            <Badge variant="info">
              {analysis.latest_setup.is_underlying_only
                ? "Underlying Only (Not Options)"
                : "Contract-Specific"}
            </Badge>
            {analysis.latest_setup.planned_risk_reward !== null ? (
              <span className="font-mono text-[var(--text-secondary)]">
                Planned R:R {formatNumeric(analysis.latest_setup.planned_risk_reward, 2)}
              </span>
            ) : null}
          </div>
          <span className="font-mono text-[var(--text-muted)]">
            {formatDisplayTimestamp(
              analysis.latest_setup.evaluation_time,
              timezoneMode,
            )}
          </span>
        </div>
      ) : null}
    </div>
  );
}
