import { dailyChartDate } from "../../src/ui/charts/daily-chart";
import { useMarket } from "../../src/host/market";
import { useErrorNotification } from "../../src/host/notifications";
import { chartTime } from "./chart-time";
import { priceTickOf } from "./price-tick";
import { averagePeriods, historyLookback, movingAverage } from "./indicators";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  PriceChart,
  type ChartPriceLine,
  type VerticalMarker,
} from "@asterion/terminal/charts/PriceChart";
import { timestamp } from "../../src/bridge/client";
import { lab } from "../../src/bridge/lab";
import type { ChartBars, StoredContract } from "../../src/generated/asterion/lab_pb";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useWorkspaceDraft } from "../../src/host/workspace/drafts";
import { translate } from "../../src/i18n";
import { type DisplayError, asDisplayError } from "../../src/i18n/errors";
import { DateInput } from "../../src/ui/DateInput";
import { Icon } from "../../src/ui/Icon";
import { type ChartPeriod, protocolPeriod } from "../../src/ui/periods";
import "./quotes.css";
const t = (key: string) => translate("asterion.terminal.futures-market", key);

type Period = ChartPeriod;
const minutePeriods = [1, 5, 10, 15, 30, 60];
const calendarPeriods = [
  ["day", "日K"],
  ["week", "周线"],
  ["month", "月线"],
  ["quarter", "季线"],
  ["year", "年线"],
] as const;
const maxLoaded = 4000;
const edgeMargin = 250;
const minVisible = 5;
const emptyBars: ChartBars["bars"] = [];
const emptyMarkers: readonly VerticalMarker[] = [];
const averageColors = [
  "var(--text-strong)",
  "var(--series-1)",
  "var(--series-2)",
  "var(--series-3)",
  "var(--series-4)",
];

type RangePreset =
  | { id: string; label: string; kind: "tradingDays"; count: number }
  | { id: string; label: string; kind: "months"; count: number }
  | { id: string; label: string; kind: "all" };

type RangeState = {
  key: string;
  total: number;
  winStart: number;
  winEnd: number;
  start: number;
  end: number;
  seq: number;
};

function subtractMonths(day: string, months: number): string {
  const [year, month, date] = day.split("-").map(Number);
  const total = year! * 12 + (month! - 1) - months;
  const targetYear = Math.floor(total / 12);
  const targetMonth = ((total % 12) + 12) % 12;
  const lastDay = new Date(Date.UTC(targetYear, targetMonth + 1, 0)).getUTCDate();
  const clamped = Math.min(date!, lastDay);
  return `${String(targetYear).padStart(4, "0")}-${String(targetMonth + 1).padStart(2, "0")}-${String(clamped).padStart(2, "0")}`;
}

function presetsFor(period: Period | undefined, total: number): readonly RangePreset[] {
  const base: RangePreset[] =
    period === 1
      ? [
          { id: "1d", label: "1日", kind: "tradingDays", count: 1 },
          { id: "3d", label: "3日", kind: "tradingDays", count: 3 },
          { id: "5d", label: "5日", kind: "tradingDays", count: 5 },
        ]
      : period === 5
        ? [
            { id: "1d", label: "1日", kind: "tradingDays", count: 1 },
            { id: "5d", label: "5日", kind: "tradingDays", count: 5 },
            { id: "1m", label: "1月", kind: "months", count: 1 },
          ]
        : period === 10 || period === 15
          ? [
              { id: "5d", label: "5日", kind: "tradingDays", count: 5 },
              { id: "1m", label: "1月", kind: "months", count: 1 },
              { id: "3m", label: "3月", kind: "months", count: 3 },
            ]
          : period === 30 || period === 60
            ? [
                { id: "1m", label: "1月", kind: "months", count: 1 },
                { id: "3m", label: "3月", kind: "months", count: 3 },
              ]
            : period === "day"
              ? [
                  { id: "1m", label: "1月", kind: "months", count: 1 },
                  { id: "3m", label: "3月", kind: "months", count: 3 },
                  { id: "6m", label: "6月", kind: "months", count: 6 },
                  { id: "1y", label: "1年", kind: "months", count: 12 },
                ]
              : [{ id: "1y", label: "1年", kind: "months", count: 12 }];
  if (total <= maxLoaded) base.push({ id: "all", label: "全部", kind: "all" });
  return base;
}

function startForPreset(bars: ChartBars["bars"], end: number, preset: RangePreset): number {
  if (!bars.length || end <= 0) return 0;
  const minStart = Math.max(0, end - maxLoaded);
  if (preset.kind === "all") return minStart;
  if (preset.kind === "tradingDays") {
    let days = 0;
    let lastDay = "";
    for (let i = end - 1; i >= minStart; i--) {
      const day = bars[i]!.tradingDay;
      if (day !== lastDay) {
        days++;
        if (days > preset.count) return i + 1;
        lastDay = day;
      }
    }
    return minStart;
  }
  const cutoff = subtractMonths(bars[end - 1]!.tradingDay, preset.count);
  for (let i = end - 1; i >= minStart; i--) {
    if (bars[i]!.tradingDay < cutoff) return Math.min(end - 1, i + 1);
  }
  return minStart;
}

function addMonths(day: string, months: number): string {
  return subtractMonths(day, -months);
}

function rangeForPreset(
  bars: ChartBars["bars"],
  end: number,
  preset: RangePreset,
): [number, number] {
  if (!bars.length) return [0, 0];
  if (preset.kind === "all") return [Math.max(0, bars.length - maxLoaded), bars.length];
  const start = startForPreset(bars, end, preset);
  if (start > 0 || end >= bars.length) return [start, end];
  // Near the earliest edge, expand forward to honor the requested time span.
  const maxEnd = Math.min(bars.length, maxLoaded);
  if (preset.kind === "tradingDays") {
    let days = 0;
    let lastDay = "";
    for (let i = 0; i < maxEnd; i++) {
      const day = bars[i]!.tradingDay;
      if (day !== lastDay) {
        days++;
        if (days > preset.count) return [0, i];
        lastDay = day;
      }
    }
    return [0, maxEnd];
  }
  const cutoff = addMonths(bars[0]!.tradingDay, preset.count);
  for (let i = 0; i < maxEnd; i++) {
    if (bars[i]!.tradingDay >= cutoff) return [0, Math.max(1, i)];
  }
  return [0, maxEnd];
}

function defaultStartFor(bars: ChartBars["bars"], period: Period | undefined): number {
  const end = bars.length;
  if (!end || period === undefined) return 0;
  if (period === 1)
    return startForPreset(bars, end, { id: "1d", label: "1日", kind: "tradingDays", count: 1 });
  if (period === 5)
    return startForPreset(bars, end, { id: "5d", label: "5日", kind: "tradingDays", count: 5 });
  if (period === 10 || period === 15)
    return startForPreset(bars, end, { id: "1m", label: "1月", kind: "months", count: 1 });
  if (period === 30 || period === 60)
    return startForPreset(bars, end, { id: "3m", label: "3月", kind: "months", count: 3 });
  if (period === "day")
    return startForPreset(bars, end, { id: "6m", label: "6月", kind: "months", count: 6 });
  return Math.max(0, end - maxLoaded);
}

// Keep a bounded window around the visible range so 100k+ minute series zoom and pan smoothly.
function computeWindow(total: number, start: number, end: number): [number, number] {
  if (total <= maxLoaded) return [0, total];
  const span = Math.min(maxLoaded, Math.max(1, end - start));
  const clampedEnd = Math.min(total, Math.max(span, end));
  const clampedStart = Math.max(0, clampedEnd - span);
  const pad = Math.floor((maxLoaded - span) / 2);
  let winStart = Math.max(0, clampedStart - pad);
  let winEnd = Math.min(total, winStart + maxLoaded);
  winStart = Math.max(0, winEnd - maxLoaded);
  if (clampedEnd > winEnd) {
    winEnd = Math.min(total, clampedEnd);
    winStart = Math.max(0, winEnd - maxLoaded);
  }
  return [winStart, winEnd];
}

function endIndexForDay(bars: ChartBars["bars"], day: string): number {
  let lo = 0;
  let hi = bars.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (bars[mid]!.tradingDay <= day) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

// A contract's stored bars from the research dataset: minutes gathered into
// longer periods, or days into calendar periods, with full-history zoom and pan.
export function ContractHistory({
  venue,
  symbol,
  historyContractId,
  datasetVersion = "",
  context,
  preferLongest = false,
  preferenceKey = preferLongest ? "history-long" : "history-main",
  fixedPeriod,
  priceLines,
  header,
}: {
  venue: string;
  symbol: string;
  historyContractId?: string;
  // A fixed research dataset version; empty for the current one.
  datasetVersion?: string;
  context: TerminalContext;
  preferLongest?: boolean;
  preferenceKey?: string;
  // Chosen by an enclosing period tab; hides this chart's own period controls.
  fixedPeriod?: Period;
  priceLines?: readonly ChartPriceLine[];
  // Custom header content; pass null when an enclosing header already names the contract.
  header?: ReactNode;
}) {
  const { snapshot, busy, navigate } = context;
  const market = useMarket();
  const contractId =
    historyContractId ??
    market?.board.catalog?.contracts.find(
      item =>
        item.instrument?.exchange === venue &&
        item.instrument.symbol.toUpperCase() === symbol.toUpperCase(),
    )?.contract;
  const [retry, setRetry] = useState(0);
  // What the research dataset holds of this contract.
  const [stored, setStored] = useState<{
    key: string;
    contract?: StoredContract;
    error: DisplayError;
  }>();
  const endpoint = snapshot?.warehouse_endpoint;
  const address =
    endpoint && "host" in endpoint
      ? `${endpoint.host}:${endpoint.port}/${endpoint.fingerprint}`
      : "";
  // A new dataset version refreshes the chart in place, keeping its period and page.
  const storedKey = JSON.stringify([address, contractId, retry]);
  useEffect(() => {
    if (!contractId) return;
    let active = true;
    void lab({ case: "listStoredContracts", value: { contract: contractId, datasetVersion } })
      .then(
        reply => active && setStored({ key: storedKey, contract: reply.contracts[0], error: "" }),
      )
      .catch(reason => active && setStored({ key: storedKey, error: asDisplayError(reason) }));
    return () => {
      active = false;
    };
  }, [contractId, datasetVersion, storedKey]);
  const known = stored?.key === storedKey ? stored : undefined;
  const hasDays = !!known?.contract?.daily?.days;
  const hasMinutes = !!known?.contract?.minutes?.days;
  const [period, setPeriod] = useWorkspaceDraft<Period | null>(`${preferenceKey}.period`, null);
  const initialPeriod = !known
    ? undefined
    : preferLongest
      ? hasDays
        ? "day"
        : hasMinutes
          ? 60
          : undefined
      : hasMinutes
        ? 1
        : hasDays
          ? "day"
          : undefined;
  const activePeriod = fixedPeriod ?? period ?? initialPeriod;
  const daily = typeof activePeriod === "string";
  const available = daily ? hasDays : hasMinutes;
  const [showMacd, setShowMacd] = useWorkspaceDraft(`${preferenceKey}.macd`, true);
  const [showAverages, setShowAverages] = useWorkspaceDraft(`${preferenceKey}.averages`, true);
  const barsKey = JSON.stringify([address, contractId, activePeriod, retry]);
  const [drawn, setDrawn] = useState<{ key: string; bars?: ChartBars; error: DisplayError }>();
  useEffect(() => {
    if (!contractId || activePeriod === undefined || !available) return;
    let active = true;
    void lab({
      case: "getChartBars",
      value: { contract: contractId, period: protocolPeriod(activePeriod), datasetVersion },
    })
      .then(bars => active && setDrawn({ key: barsKey, bars, error: "" }))
      .catch(reason => active && setDrawn({ key: barsKey, error: asDisplayError(reason) }));
    return () => {
      active = false;
    };
  }, [barsKey, contractId, datasetVersion, activePeriod, available]);
  const current = drawn?.key === barsKey ? drawn : undefined;
  const all = current?.bars?.bars ?? emptyBars;
  const initialRange = useMemo<RangeState | null>(() => {
    if (!all.length) return null;
    const end = all.length;
    const start = defaultStartFor(all, activePeriod);
    const [winStart, winEnd] = computeWindow(end, start, end);
    return { key: barsKey, total: end, winStart, winEnd, start, end, seq: 0 };
  }, [all, activePeriod, barsKey]);
  const [customRange, setCustomRange] = useState<RangeState | null>(null);
  const [dateDraft, setDateDraft] = useState<{ key: string; value: string } | null>(null);
  const activeRange =
    customRange && customRange.key === barsKey && customRange.total === all.length
      ? customRange
      : initialRange;
  const winStart = activeRange?.winStart ?? 0;
  const winEnd = activeRange?.winEnd ?? 0;
  const visibleStart = activeRange?.start ?? 0;
  const visibleEnd = activeRange?.end ?? 0;
  const visibleSpan = Math.max(1, visibleEnd - visibleStart);
  const shown = useMemo(() => all.slice(winStart, winEnd), [all, winStart, winEnd]);
  const viewRange = useMemo(
    () =>
      activeRange
        ? {
            key: activeRange.seq,
            start: activeRange.start - activeRange.winStart,
            end: activeRange.end - activeRange.winStart,
          }
        : undefined,
    [activeRange],
  );
  const jumpTo = useCallback(
    (targetStart: number, targetEnd: number) => {
      if (!all.length) return;
      setCustomRange(prev => {
        const base =
          prev && prev.key === barsKey && prev.total === all.length ? prev : initialRange;
        if (!base) return prev;
        const span = Math.min(
          all.length,
          maxLoaded,
          Math.max(Math.min(minVisible, all.length), targetEnd - targetStart),
        );
        const end = Math.min(all.length, Math.max(span, targetEnd));
        const start = Math.max(0, end - span);
        const keepWindow =
          start >= base.winStart &&
          end <= base.winEnd &&
          (start - base.winStart >= edgeMargin || base.winStart === 0) &&
          (base.winEnd - end >= edgeMargin || base.winEnd === all.length);
        const [nextWinStart, nextWinEnd] = keepWindow
          ? [base.winStart, base.winEnd]
          : computeWindow(all.length, start, end);
        return {
          ...base,
          winStart: nextWinStart,
          winEnd: nextWinEnd,
          start,
          end,
          seq: base.seq + 1,
        };
      });
    },
    [all.length, barsKey, initialRange],
  );
  const onVisibleRangeChange = useCallback(
    (localStart: number, localEnd: number, dragging: boolean) => {
      setCustomRange(prev => {
        const base =
          prev && prev.key === barsKey && prev.total === all.length ? prev : initialRange;
        if (!base) return prev;
        const globalStart = base.winStart + localStart;
        const globalEnd = base.winStart + localEnd;
        const nearLeft = localStart < edgeMargin && base.winStart > 0;
        const nearRight = base.winEnd - globalEnd < edgeMargin && base.winEnd < all.length;
        if (!dragging && (nearLeft || nearRight)) {
          const [nextWinStart, nextWinEnd] = computeWindow(all.length, globalStart, globalEnd);
          if (nextWinStart !== base.winStart || nextWinEnd !== base.winEnd) {
            return {
              ...base,
              winStart: nextWinStart,
              winEnd: nextWinEnd,
              start: globalStart,
              end: globalEnd,
              seq: base.seq + 1,
            };
          }
        }
        if (base.start === globalStart && base.end === globalEnd) return prev;
        return { ...base, start: globalStart, end: globalEnd };
      });
    },
    [all.length, barsKey, initialRange],
  );
  const candles = useMemo(
    () =>
      shown.map(bar => ({
        timestamp_ns: String(bar.endMs * 1_000_000n),
        open: bar.open?.text ?? "",
        high: bar.high?.text ?? "",
        low: bar.low?.text ?? "",
        close: bar.close?.text ?? "",
        volume: bar.volume?.text ?? "",
      })),
    [shown],
  );
  const series = useMemo(() => ({ kind: "candles" as const, points: candles }), [candles]);
  // Mark trading-day boundaries on minute charts so overnight and holiday breaks stay visible.
  const sessionBreaks = useMemo(() => {
    if (daily || shown.length < 2) return emptyMarkers;
    const marks: VerticalMarker[] = [];
    for (let i = 1; i < shown.length; i++) {
      if (shown[i]!.tradingDay !== shown[i - 1]!.tradingDay)
        marks.push({ index: i, label: "", subtle: true });
    }
    return marks;
  }, [daily, shown]);
  // Days are labelled 15:00 Beijing time, the same date in UTC.
  const formatTime = (ns: string) => (daily ? dailyChartDate(ns) : timestamp(ns));
  const overlays = useMemo(() => {
    if (!showAverages) return [];
    const first = Math.max(0, winStart - historyLookback);
    const closes = all.slice(first, winEnd).map(bar => ({ close: bar.close?.text ?? "" }));
    return averagePeriods.map((value, index) => ({
      label: `MA${value}`,
      color: averageColors[index],
      values: movingAverage(closes, value).slice(winStart - first),
    }));
  }, [all, winStart, winEnd, showAverages]);
  const presets = useMemo(() => {
    if (all.length <= 1) return [];
    const list = presetsFor(activePeriod, all.length).filter(
      preset => preset.kind === "all" || startForPreset(all, all.length, preset) > 0,
    );
    return list.length > 1 ? list : [];
  }, [all, activePeriod]);
  const hasMultipleDays = all.length > 1 && all[0]!.tradingDay !== all[all.length - 1]!.tradingDay;
  const endTradingDay = all[Math.max(0, visibleEnd - 1)]?.tradingDay ?? "";
  const jumpToDay = (value: string) => {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) {
      setDateDraft({ key: barsKey, value });
      return;
    }
    setDateDraft(null);
    const targetEnd = endIndexForDay(all, value);
    if (targetEnd <= 0) jumpTo(0, visibleSpan);
    else jumpTo(Math.max(0, targetEnd - visibleSpan), Math.max(visibleSpan, targetEnd));
  };
  const emptyMacd = t("当前区间无 MACD 数据");
  const oscillator = useMemo(
    () =>
      showMacd
        ? {
            label: "MACD(12,26,9)",
            emptyLabel: emptyMacd,
            histogramLabel: "MACD",
            lines: [
              {
                label: "DIFF",
                color: "var(--text-strong)",
                values: shown.map(bar => bar.macdDiff ?? null),
              },
              {
                label: "DEA",
                color: "var(--series-1)",
                values: shown.map(bar => bar.macdSignal ?? null),
              },
            ],
            histogram: shown.map(bar => bar.macdHistogram ?? null),
          }
        : undefined,
    [shown, showMacd, emptyMacd],
  );
  const error = known?.error || current?.error;
  useErrorNotification(error ?? "", "asterion.terminal.futures-market");
  const loading = !!contractId && (!known || (available && !current));
  const disabled = busy || loading;
  return (
    <section className="market-history-chart" aria-label={t("合约历史 K 线")} aria-busy={loading}>
      {header !== null && (header !== undefined || fixedPeriod === undefined) && (
        <header className="market-chart-title">
          {header ?? (
            <>
              <strong>{symbol}</strong>
              <span>{t("历史 K 线")}</span>
            </>
          )}
        </header>
      )}
      <div className="market-chart-toolbar">
        <div
          className="market-periods tabs"
          role="group"
          aria-label={t("历史周期")}
          hidden={fixedPeriod !== undefined}
        >
          {minutePeriods.map(value => (
            <button
              key={value}
              type="button"
              aria-label={`${value}${t("分")}`}
              title={hasMinutes ? undefined : t("尚无该周期的数据")}
              aria-pressed={activePeriod === value}
              disabled={disabled || !hasMinutes}
              onClick={() => setPeriod(value)}
            >
              {value}
              {t("分")}
            </button>
          ))}
          {calendarPeriods.map(([value, label]) => (
            <button
              key={value}
              type="button"
              aria-label={t(label)}
              aria-pressed={activePeriod === value}
              disabled={disabled || !hasDays}
              title={hasDays ? undefined : t("尚无该周期的数据")}
              onClick={() => setPeriod(value)}
            >
              {t(label)}
            </button>
          ))}
        </div>
        <div className="market-chart-indicators">
          <button
            type="button"
            title={t("显示均线")}
            aria-pressed={showAverages}
            onClick={() => setShowAverages(value => !value)}
          >
            MA
          </button>
          <div className="market-chart-subpane tabs" role="group" aria-label={t("副图")}>
            <button
              type="button"
              aria-label={t("显示成交量")}
              aria-pressed={!showMacd}
              onClick={() => setShowMacd(false)}
            >
              {t("成交量")}
            </button>
            <button
              type="button"
              aria-label={t("显示 MACD")}
              aria-pressed={showMacd}
              onClick={() => setShowMacd(true)}
            >
              MACD
            </button>
          </div>
        </div>
      </div>
      {shown.length ? (
        <>
          <PriceChart
            compact
            fitHeight
            showPriceExtremes
            priceTick={priceTickOf(market, venue, historyContractId ?? symbol)}
            priceLines={priceLines}
            verticalMarkers={sessionBreaks}
            formatIndicatorValue={value => value.toFixed(2)}
            showVolume={!showMacd}
            overlays={overlays}
            oscillator={oscillator}
            key={barsKey}
            series={series}
            viewRange={viewRange}
            onVisibleRangeChange={onVisibleRangeChange}
            label={t("合约历史 K 线")}
            volumeLabel={t("成交量")}
            formatTime={formatTime}
            formatAxisTime={daily ? formatTime : ns => chartTime(ns, true)}
            describe={index => (
              <>
                {formatTime(candles[index].timestamp_ns)} · O {candles[index].open} · H{" "}
                {candles[index].high} · L {candles[index].low} · C {candles[index].close}
              </>
            )}
          />
          <footer className="market-history-footer">
            {presets.length > 0 && (
              <div className="market-history-ranges tabs" role="group" aria-label={t("时间区间")}>
                {presets.map(preset => {
                  const [targetStart, targetEnd] = rangeForPreset(all, visibleEnd, preset);
                  const active = visibleStart === targetStart && visibleEnd === targetEnd;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      disabled={disabled}
                      aria-pressed={active}
                      onClick={() => jumpTo(targetStart, targetEnd)}
                    >
                      {t(preset.label)}
                    </button>
                  );
                })}
              </div>
            )}
            <div className="market-history-pages">
              <button
                type="button"
                aria-label={t("放大")}
                title={t("放大")}
                disabled={disabled || visibleSpan <= Math.min(minVisible, all.length)}
                onClick={() => {
                  const nextSpan = Math.max(
                    Math.min(minVisible, all.length),
                    Math.round(visibleSpan * 0.7),
                  );
                  jumpTo(visibleEnd - nextSpan, visibleEnd);
                }}
              >
                <Icon name="plus" size={14} />
              </button>
              <button
                type="button"
                aria-label={t("缩小")}
                title={t("缩小")}
                disabled={disabled || visibleSpan >= Math.min(all.length, maxLoaded)}
                onClick={() => {
                  const nextSpan = Math.min(
                    all.length,
                    maxLoaded,
                    Math.max(visibleSpan + 1, Math.round(visibleSpan * 1.4)),
                  );
                  jumpTo(Math.max(0, visibleEnd - nextSpan), Math.max(nextSpan, visibleEnd));
                }}
              >
                <Icon name="minus" size={14} />
              </button>
              <button
                type="button"
                disabled={disabled || visibleStart <= 0}
                onClick={() => jumpTo(0, visibleSpan)}
              >
                {t("最早数据")}
              </button>
              <button
                type="button"
                disabled={disabled || visibleStart <= 0}
                onClick={() => {
                  const step = Math.max(1, Math.round(visibleSpan * 0.5));
                  const nextStart = Math.max(0, visibleStart - step);
                  jumpTo(nextStart, nextStart + visibleSpan);
                }}
              >
                {t("向前")}
              </button>
              <span className="market-history-range">
                {visibleStart + 1}–{visibleEnd} / {all.length}
              </span>
              <button
                type="button"
                disabled={disabled || visibleEnd >= all.length}
                onClick={() => {
                  const step = Math.max(1, Math.round(visibleSpan * 0.5));
                  const nextEnd = Math.min(all.length, visibleEnd + step);
                  jumpTo(nextEnd - visibleSpan, nextEnd);
                }}
              >
                {t("向后")}
              </button>
              <button
                type="button"
                disabled={disabled || visibleEnd >= all.length}
                onClick={() => jumpTo(all.length - visibleSpan, all.length)}
              >
                {t("最新数据")}
              </button>
              {hasMultipleDays && (
                <DateInput
                  aria-label={t("跳转到日期")}
                  value={dateDraft?.key === barsKey ? dateDraft.value : endTradingDay}
                  disabled={disabled}
                  onChange={jumpToDay}
                  onBlur={() => setDateDraft(null)}
                />
              )}
            </div>
          </footer>
        </>
      ) : (
        <div className="market-chart-empty" role="status">
          <p>
            {t(
              loading
                ? "读取中"
                : !contractId
                  ? "当前目录没有这个合约的月份"
                  : error
                    ? "历史行情暂不可用"
                    : available || current
                      ? "暂无历史记录"
                      : hasDays || hasMinutes
                        ? "尚无该周期的数据"
                        : "该月份合约尚无已采集历史数据",
            )}
          </p>
          {!loading && error && (
            <button type="button" disabled={busy} onClick={() => setRetry(value => value + 1)}>
              {t("重试")}
            </button>
          )}
          {!loading && !error && contractId && !available && (
            <button
              type="button"
              onClick={() =>
                navigate("workspace.data-dataset", {
                  params: { exchange: venue, search: symbol },
                })
              }
            >
              {t("采集历史数据")}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
