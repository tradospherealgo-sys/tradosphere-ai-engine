import {
  forwardRef,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import type {
  ChartAnalysisResponse,
  DailyPivotLevels,
} from "@/api/types";
import {
  buildCandlesAndVolume,
  buildEmaLineData,
  buildPriceLines,
  buildSwingAndSweepMarkers,
  formatChartTime,
  getChartPalette,
  type ChartOverlayConfig,
} from "@/lib/chartAdapters";
import { useTheme } from "@/lib/theme";
import { formatPriceAdaptive, type TimezoneDisplay } from "@/lib/utils";

export interface LightweightCandleChartHandle {
  resetView: () => void;
}

interface CrosshairInfo {
  timeText: string;
  open?: number;
  high?: number;
  low?: number;
  close?: number;
  volume?: number;
  ema?: number;
}

interface LightweightCandleChartProps {
  symbol: string;
  resolution: string;
  analysis: ChartAnalysisResponse;
  pivots: DailyPivotLevels | null;
  overlays: ChartOverlayConfig;
  timezoneMode: TimezoneDisplay;
}

export const LightweightCandleChart = forwardRef<
  LightweightCandleChartHandle,
  LightweightCandleChartProps
>(function LightweightCandleChart(
  { symbol, resolution, analysis, pivots, overlays, timezoneMode },
  ref,
) {
  const { theme } = useTheme();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick", Time> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram", Time> | null>(null);
  const emaSeriesRef = useRef<ISeriesApi<"Line", Time> | null>(null);
  const markersPluginRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  const lastViewKeyRef = useRef<string>("");
  const timezoneRef = useRef<TimezoneDisplay>(timezoneMode);
  timezoneRef.current = timezoneMode;

  const [hovered, setHovered] = useState<CrosshairInfo | null>(null);

  const palette = useMemo(() => getChartPalette(theme), [theme]);

  const { candles, volume } = useMemo(
    () =>
      buildCandlesAndVolume(
        analysis.confirmed_candles,
        analysis.provisional_candles,
        overlays.includeProvisional,
        palette,
      ),
    [
      analysis.confirmed_candles,
      analysis.provisional_candles,
      overlays.includeProvisional,
      palette,
    ],
  );

  const emaData = useMemo(
    () => buildEmaLineData(analysis.ema_points, analysis.ema_ready),
    [analysis.ema_points, analysis.ema_ready],
  );

  const markers = useMemo(
    () =>
      buildSwingAndSweepMarkers(
        analysis.swings,
        analysis.sweeps,
        overlays.showSwings,
        overlays.showSweeps,
        palette,
      ),
    [
      analysis.swings,
      analysis.sweeps,
      overlays.showSwings,
      overlays.showSweeps,
      palette,
    ],
  );

  const priceLines = useMemo(
    () =>
      buildPriceLines({
        pivots,
        swingRetracement: analysis.swing_retracement,
        setup: analysis.latest_setup,
        config: overlays,
        palette,
      }),
    [pivots, analysis.swing_retracement, analysis.latest_setup, overlays, palette],
  );

  useImperativeHandle(
    ref,
    () => ({
      resetView: () => {
        chartRef.current?.timeScale().fitContent();
      },
    }),
    [],
  );

  // Lifecycle effect: create chart once on mount and clean up completely on unmount.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }

    const initialWidth = Math.max(200, container.clientWidth || 640);
    const chart = createChart(container, {
      width: initialWidth,
      height: 440,
      layout: {
        background: { type: ColorType.Solid, color: palette.background },
        textColor: palette.textColor,
      },
      grid: {
        vertLines: { color: palette.gridColor },
        horzLines: { color: palette.gridColor },
      },
      rightPriceScale: {
        borderColor: palette.borderColor,
      },
      timeScale: {
        borderColor: palette.borderColor,
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: palette.crosshairColor },
        horzLine: { color: palette.crosshairColor },
      },
      localization: {
        timeFormatter: (time: Time) => formatChartTime(time, timezoneRef.current),
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: palette.bullish,
      downColor: palette.bearish,
      borderUpColor: palette.bullish,
      borderDownColor: palette.bearish,
      wickUpColor: palette.bullish,
      wickDownColor: palette.bearish,
    });

    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "volume",
    });
    chart.priceScale("volume").applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    });

    const emaSeries = chart.addSeries(LineSeries, {
      color: palette.emaLine,
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
      title: "EMA 9",
    });

    const markersPlugin = createSeriesMarkers(candleSeries, []);

    chart.subscribeCrosshairMove((param) => {
      if (!param.time) {
        setHovered(null);
        return;
      }
      const candlePoint = param.seriesData.get(candleSeries) as
        | { open?: number; high?: number; low?: number; close?: number }
        | undefined;
      const volPoint = param.seriesData.get(volumeSeries) as
        | { value?: number }
        | undefined;
      const emaPoint = param.seriesData.get(emaSeries) as
        | { value?: number }
        | undefined;

      setHovered({
        timeText: formatChartTime(param.time, timezoneRef.current),
        open: candlePoint?.open,
        high: candlePoint?.high,
        low: candlePoint?.low,
        close: candlePoint?.close,
        volume: volPoint?.value,
        ema: emaPoint?.value,
      });
    });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    emaSeriesRef.current = emaSeries;
    markersPluginRef.current = markersPlugin;

    const handleResize = () => {
      if (!containerRef.current || !chartRef.current) return;
      const nextWidth = Math.max(200, containerRef.current.clientWidth);
      chartRef.current.applyOptions({ width: nextWidth });
    };

    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver === "function") {
      resizeObserver = new ResizeObserver(() => handleResize());
      resizeObserver.observe(container);
    } else {
      window.addEventListener("resize", handleResize);
    }

    return () => {
      resizeObserver?.disconnect();
      window.removeEventListener("resize", handleResize);
      markersPlugin.detach();
      for (const line of priceLinesRef.current) {
        try {
          candleSeries.removePriceLine(line);
        } catch {
          // Ignore cleanup errors during chart teardown
        }
      }
      priceLinesRef.current = [];
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      emaSeriesRef.current = null;
      markersPluginRef.current = null;
    };
    // Intentionally run once on mount; palette, timezone, and series updates apply in place below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Theme & timezone updates applied cleanly without recreating chart
  useEffect(() => {
    const chart = chartRef.current;
    const candleSeries = candleSeriesRef.current;
    const emaSeries = emaSeriesRef.current;
    if (!chart || !candleSeries || !emaSeries) {
      return;
    }
    chart.applyOptions({
      layout: {
        background: { type: ColorType.Solid, color: palette.background },
        textColor: palette.textColor,
      },
      grid: {
        vertLines: { color: palette.gridColor },
        horzLines: { color: palette.gridColor },
      },
      rightPriceScale: { borderColor: palette.borderColor },
      timeScale: { borderColor: palette.borderColor },
      crosshair: {
        vertLine: { color: palette.crosshairColor },
        horzLine: { color: palette.crosshairColor },
      },
      localization: {
        timeFormatter: (time: Time) => formatChartTime(time, timezoneMode),
      },
    });
    candleSeries.applyOptions({
      upColor: palette.bullish,
      downColor: palette.bearish,
      borderUpColor: palette.bullish,
      borderDownColor: palette.bearish,
      wickUpColor: palette.bullish,
      wickDownColor: palette.bearish,
    });
    emaSeries.applyOptions({ color: palette.emaLine });
  }, [palette, timezoneMode]);

  // Update candle & volume data in place
  useEffect(() => {
    const candleSeries = candleSeriesRef.current;
    const volumeSeries = volumeSeriesRef.current;
    if (!candleSeries || !volumeSeries) {
      return;
    }
    candleSeries.setData(candles);
    volumeSeries.applyOptions({ visible: overlays.showVolume });
    volumeSeries.setData(overlays.showVolume ? volume : []);

    const viewKey = `${symbol}:${resolution}`;
    if (lastViewKeyRef.current !== viewKey) {
      lastViewKeyRef.current = viewKey;
      setHovered(null);
      if (candles.length > 0) {
        chartRef.current?.timeScale().fitContent();
      }
    }
  }, [candles, volume, overlays.showVolume, symbol, resolution]);

  // Update EMA 9 line in place
  useEffect(() => {
    const emaSeries = emaSeriesRef.current;
    if (!emaSeries) {
      return;
    }
    const visible = overlays.showEma9 && analysis.ema_ready && emaData.length > 0;
    emaSeries.applyOptions({ visible });
    emaSeries.setData(visible ? emaData : []);
  }, [emaData, overlays.showEma9, analysis.ema_ready]);

  // Update confirmed swing & sweep markers
  useEffect(() => {
    markersPluginRef.current?.setMarkers(markers as SeriesMarkersInput);
  }, [markers]);

  // Update Fibonacci & setup price lines cleanly without touching zoom/pan
  useEffect(() => {
    const candleSeries = candleSeriesRef.current;
    if (!candleSeries) {
      return;
    }
    for (const existing of priceLinesRef.current) {
      candleSeries.removePriceLine(existing);
    }
    priceLinesRef.current = priceLines.map((opts) =>
      candleSeries.createPriceLine(opts),
    );
  }, [priceLines]);

  return (
    <div className="space-y-2">
      <div className="flex min-h-[24px] flex-wrap items-center justify-between gap-2 rounded-[var(--radius-md)] border border-[var(--border-subtle)] bg-[var(--bg-surface-subtle)] px-3 py-1.5 font-mono text-[11px] tabular-nums text-[var(--text-secondary)]">
        <div className="flex flex-wrap items-center gap-3">
          <span className="font-semibold text-[var(--text-primary)]">
            {symbol} · {resolution.toUpperCase()}
          </span>
          {hovered ? (
            <>
              <span>{hovered.timeText}</span>
              <span>O: {formatPriceAdaptive(hovered.open)}</span>
              <span>H: {formatPriceAdaptive(hovered.high)}</span>
              <span>L: {formatPriceAdaptive(hovered.low)}</span>
              <span>C: {formatPriceAdaptive(hovered.close)}</span>
              <span>V: {hovered.volume ?? "—"}</span>
              {hovered.ema !== undefined ? (
                <span className="text-[var(--status-info)]">
                  EMA9: {formatPriceAdaptive(hovered.ema)}
                </span>
              ) : null}
            </>
          ) : (
            <span>Hover chart for OHLCV, volume, and EMA 9 values</span>
          )}
        </div>
        <span className="text-[10px] text-[var(--text-muted)]">
          Scroll to zoom · Drag to pan
        </span>
      </div>

      <div
        ref={containerRef}
        data-testid="lightweight-chart-container"
        className="w-full overflow-hidden rounded-[var(--radius-md)] border border-[var(--border-default)]"
        style={{ height: 440 }}
      />
    </div>
  );
});

type SeriesMarkersInput = Parameters<ISeriesMarkersPluginApi<UTCTimestamp>["setMarkers"]>[0];
