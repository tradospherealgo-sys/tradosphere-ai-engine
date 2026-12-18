import {
  LineStyle,
  type CandlestickData,
  type CreatePriceLineOptions,
  type HistogramData,
  type LineData,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import type {
  ChartEmaPoint,
  ChartSetupSummary,
  DailyPivotLevels,
  FibonacciRetracement,
  LiquiditySweep,
  NormalizedCandle,
  SwingPoint,
} from "@/api/types";
import type { Theme } from "@/lib/theme";

export interface ChartOverlayConfig {
  showVolume: boolean;
  showEma9: boolean;
  showSwings: boolean;
  showSweeps: boolean;
  showDailyPivots: boolean;
  showSwingFib: boolean;
  showSetup: boolean;
  includeProvisional: boolean;
}

export const DEFAULT_OVERLAY_CONFIG: ChartOverlayConfig = {
  showVolume: true,
  showEma9: true,
  showSwings: true,
  showSweeps: true,
  showDailyPivots: true,
  showSwingFib: true,
  showSetup: true,
  includeProvisional: true,
};

export interface ChartPalette {
  background: string;
  textColor: string;
  gridColor: string;
  borderColor: string;
  crosshairColor: string;
  bullish: string;
  bearish: string;
  provisionalBody: string;
  provisionalWick: string;
  emaLine: string;
  swingMarker: string;
  pivotPp: string;
  pivotResistance: string;
  pivotSupport: string;
  swingFib: string;
  setupEntry: string;
  setupStop: string;
  setupTarget: string;
}

export function getChartPalette(theme: Theme): ChartPalette {
  if (theme === "dark") {
    return {
      background: "#111722",
      textColor: "#94a3b8",
      gridColor: "#16202f",
      borderColor: "#1e293b",
      crosshairColor: "#475569",
      bullish: "#22c55e",
      bearish: "#ef4444",
      provisionalBody: "rgba(245, 158, 11, 0.35)",
      provisionalWick: "#f59e0b",
      emaLine: "#60a5fa",
      swingMarker: "#94a3b8",
      pivotPp: "#94a3b8",
      pivotResistance: "#ef4444",
      pivotSupport: "#22c55e",
      swingFib: "#a78bfa",
      setupEntry: "#3b82f6",
      setupStop: "#ef4444",
      setupTarget: "#22c55e",
    };
  }
  return {
    background: "#ffffff",
    textColor: "#475569",
    gridColor: "#edf2f7",
    borderColor: "#e2e8f0",
    crosshairColor: "#94a3b8",
    bullish: "#15803d",
    bearish: "#b91c1c",
    provisionalBody: "rgba(180, 83, 9, 0.3)",
    provisionalWick: "#b45309",
    emaLine: "#1d4ed8",
    swingMarker: "#475569",
    pivotPp: "#64748b",
    pivotResistance: "#b91c1c",
    pivotSupport: "#15803d",
    swingFib: "#6d28d9",
    setupEntry: "#1d4ed8",
    setupStop: "#b91c1c",
    setupTarget: "#15803d",
  };
}

export function isoToChartTime(iso: string): UTCTimestamp {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) {
    throw new Error(`Invalid ISO candle timestamp: ${iso}`);
  }
  return Math.floor(ms / 1000) as UTCTimestamp;
}

export function formatChartTime(
  time: Time,
  timezoneMode: "utc" | "local",
): string {
  const seconds = typeof time === "number" ? time : Number(time);
  if (!Number.isFinite(seconds)) {
    return String(time);
  }
  const d = new Date(seconds * 1000);
  if (timezoneMode === "utc") {
    return `${d.toISOString().replace("T", " ").slice(0, 16)} UTC`;
  }
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

export function buildCandlesAndVolume(
  confirmed: NormalizedCandle[],
  provisional: NormalizedCandle[],
  includeProvisional: boolean,
  palette: ChartPalette,
): {
  candles: CandlestickData<UTCTimestamp>[];
  volume: HistogramData<UTCTimestamp>[];
} {
  // Store strictly ascending by Unix epoch seconds; confirmed always beats provisional on collision.
  const merged = new Map<
    number,
    { candle: NormalizedCandle; isProvisional: boolean }
  >();

  if (includeProvisional) {
    for (const c of provisional) {
      if (c.is_future) continue;
      const t = isoToChartTime(c.timestamp);
      merged.set(t, { candle: c, isProvisional: true });
    }
  }

  for (const c of confirmed) {
    if (!c.is_complete || c.is_future) continue;
    const t = isoToChartTime(c.timestamp);
    merged.set(t, { candle: c, isProvisional: false });
  }

  const orderedTimes = Array.from(merged.keys()).sort((a, b) => a - b);
  const candles: CandlestickData<UTCTimestamp>[] = [];
  const volume: HistogramData<UTCTimestamp>[] = [];

  for (const t of orderedTimes) {
    const entry = merged.get(t)!;
    const c = entry.candle;
    const isUp = c.close >= c.open;
    const chartTime = t as UTCTimestamp;

    candles.push({
      time: chartTime,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
      ...(entry.isProvisional
        ? {
            color: palette.provisionalBody,
            borderColor: palette.provisionalWick,
            wickColor: palette.provisionalWick,
          }
        : {}),
    });

    volume.push({
      time: chartTime,
      value: c.volume,
      color: entry.isProvisional
        ? palette.provisionalBody
        : isUp
          ? `${palette.bullish}66`
          : `${palette.bearish}66`,
    });
  }

  return { candles, volume };
}

export function buildEmaLineData(
  emaPoints: ChartEmaPoint[],
  emaReady: boolean,
): LineData<UTCTimestamp>[] {
  if (!emaReady || emaPoints.length === 0) {
    return [];
  }
  const seen = new Set<number>();
  const out: LineData<UTCTimestamp>[] = [];
  for (const p of emaPoints) {
    const t = isoToChartTime(p.timestamp);
    if (seen.has(t)) continue;
    seen.add(t);
    out.push({ time: t, value: p.value });
  }
  out.sort((a, b) => a.time - b.time);
  return out;
}

export function buildSwingAndSweepMarkers(
  swings: SwingPoint[],
  sweeps: LiquiditySweep[],
  showSwings: boolean,
  showSweeps: boolean,
  palette: ChartPalette,
): SeriesMarker<UTCTimestamp>[] {
  const markers: SeriesMarker<UTCTimestamp>[] = [];

  if (showSwings) {
    for (const s of swings) {
      markers.push({
        time: isoToChartTime(s.timestamp),
        position: s.kind === "high" ? "aboveBar" : "belowBar",
        color: palette.swingMarker,
        shape: "circle",
        text: s.kind === "high" ? "SH" : "SL",
      });
    }
  }

  if (showSweeps) {
    for (const sw of sweeps) {
      const isBull = sw.direction === "bullish";
      markers.push({
        time: isoToChartTime(sw.sweep_candle_timestamp),
        position: isBull ? "belowBar" : "aboveBar",
        color: isBull ? palette.bullish : palette.bearish,
        shape: isBull ? "arrowUp" : "arrowDown",
        text: isBull ? "Bull Sweep" : "Bear Sweep",
      });
    }
  }

  markers.sort((a, b) => a.time - b.time);
  return markers;
}

export function buildPriceLines(params: {
  pivots: DailyPivotLevels | null;
  swingRetracement: FibonacciRetracement | null;
  setup: ChartSetupSummary | null;
  config: ChartOverlayConfig;
  palette: ChartPalette;
}): CreatePriceLineOptions[] {
  const { pivots, swingRetracement, setup, config, palette } = params;
  const lines: CreatePriceLineOptions[] = [];

  if (config.showDailyPivots && pivots) {
    const pivotDefs: Array<{
      price: number;
      title: string;
      color: string;
      style: LineStyle;
    }> = [
      { price: pivots.pp, title: "PP", color: palette.pivotPp, style: LineStyle.Solid },
      { price: pivots.r1, title: "R1 (0.382)", color: palette.pivotResistance, style: LineStyle.Dashed },
      { price: pivots.r2, title: "R2 (0.618)", color: palette.pivotResistance, style: LineStyle.Dashed },
      { price: pivots.r3, title: "R3 (1.000)", color: palette.pivotResistance, style: LineStyle.Dotted },
      { price: pivots.s1, title: "S1 (0.382)", color: palette.pivotSupport, style: LineStyle.Dashed },
      { price: pivots.s2, title: "S2 (0.618)", color: palette.pivotSupport, style: LineStyle.Dashed },
      { price: pivots.s3, title: "S3 (1.000)", color: palette.pivotSupport, style: LineStyle.Dotted },
    ];
    for (const def of pivotDefs) {
      lines.push({
        price: def.price,
        color: def.color,
        lineWidth: 1,
        lineStyle: def.style,
        axisLabelVisible: true,
        title: def.title,
      });
    }
  }

  if (config.showSwingFib && swingRetracement) {
    const dirLabel = swingRetracement.direction === "bullish" ? "Bull" : "Bear";
    for (const [ratio, levelPrice] of Object.entries(swingRetracement.levels)) {
      lines.push({
        price: levelPrice,
        color: palette.swingFib,
        lineWidth: 1,
        lineStyle: LineStyle.LargeDashed,
        axisLabelVisible: true,
        title: `Fib ${ratio} (${dirLabel})`,
      });
    }
  }

  if (
    config.showSetup &&
    setup &&
    (setup.direction === "LONG" || setup.direction === "SHORT")
  ) {
    if (setup.entry_zone_low !== null) {
      lines.push({
        price: setup.entry_zone_low,
        color: palette.setupEntry,
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: `${setup.direction} Entry Low`,
      });
    }
    if (setup.entry_zone_high !== null) {
      lines.push({
        price: setup.entry_zone_high,
        color: palette.setupEntry,
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: `${setup.direction} Entry High`,
      });
    }
    if (setup.stop_loss !== null) {
      lines.push({
        price: setup.stop_loss,
        color: palette.setupStop,
        lineWidth: 2,
        lineStyle: LineStyle.Solid,
        axisLabelVisible: true,
        title: `${setup.direction} Stop Loss`,
      });
    }
    for (const t of setup.targets) {
      if (typeof t.price === "number" && Number.isFinite(t.price)) {
        lines.push({
          price: t.price,
          color: palette.setupTarget,
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: t.label ? `TP (${t.label})` : "Target",
        });
      }
    }
  }

  return lines;
}
