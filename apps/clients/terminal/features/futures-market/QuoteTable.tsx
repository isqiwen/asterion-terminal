import { useEffect, useRef } from "react";
import { quoteColumns, type QuoteColumn } from "./QuoteColumns";
import "./quotes.css";
import { groupedText } from "../../src/bridge/decimal";
import { getLocale, translate } from "../../src/i18n";
import { ctpErrorSummary } from "../../src/i18n/errors";
import { FeedState, Subscription, type QuoteRow } from "../../src/generated/asterion/market_pb";
import { rowKey, type MarketView } from "../../src/host/market";
import { usePreferences } from "../../src/ui/preferences";
import { useVirtualRows } from "../../src/ui/virtual-rows";
const t = (key: string) => translate("asterion.terminal.futures-market", key);
export function quoteStatus(market: MarketView, row: QuoteRow, now = Date.now()) {
  const q = row.quote;
  if (!market.online || market.board.feed?.state !== FeedState.CONNECTED)
    return t(q ? "断线 · 旧报价" : "行情未连接");
  if (row.subscription === Subscription.FAILED) return t("订阅失败");
  if (row.subscription !== Subscription.ACTIVE) return t("订阅中");
  if (!q) return t("等待首笔");
  if (q.exchangeMs === undefined) return t("时间未知");
  const source = Number(q.exchangeMs);
  if (source > now + 5000) return t("来源时间超前");
  if (now - Number(q.receivedMs) <= 30000)
    return t(now - source <= 30000 ? "实时" : "来源时间滞后");
  // A quiet contract is normal; the whole feed going quiet is not.
  return t(now - market.lastReceivedMs > 30000 ? "行情未更新" : "暂无新报价");
}
// Display-only change relative to previous settlement; never a ledger calculation.
export function quoteChange(row: QuoteRow) {
  const q = row.quote;
  if (!q?.last || !q.previousSettlement) return null;
  const last = Number(q.last.text),
    base = Number(q.previousSettlement.text);
  if (!Number.isFinite(last) || !Number.isFinite(base) || base <= 0) return null;
  return { amount: last - base, percent: ((last - base) / base) * 100 };
}
// Compact market-board headings; column identities stay unchanged.
const overviewHeadings: Record<string, string> = {
  合约: "名称",
  最新价: "现价",
  涨跌幅: "涨跌幅(结)",
  持仓量: "持仓",
};
function speed(row: QuoteRow) {
  const value = row.change1mPercent ? Number(row.change1mPercent.text) : NaN;
  return Number.isFinite(value) ? value : null;
}
export function QuoteTable({
  market,
  rows = market.board.rows,
  overviewStyle = false,
  selected,
  onSelect,
  onNavigate,
  onOpen,
  sort,
  onSort,
  nameFor,
  columns = quoteColumns,
}: {
  columns?: readonly QuoteColumn[];
  nameFor?: (row: QuoteRow) => string | undefined;
  sort?: { column: string; direction: "ascending" | "descending" };
  onSort?: (column: string) => void;
  market: MarketView;
  // The rows to show, in order; all of the market's rows by default.
  rows?: readonly QuoteRow[];
  overviewStyle?: boolean;
  selected?: string;
  onSelect?: (id: string) => void;
  onNavigate?: (id: string, direction: number) => void;
  onOpen?: (id: string) => void;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const prevLastRef = useRef<Map<string, number>>(new Map());
  const flashRef = useRef<Map<string, { dir: "up" | "down"; until: number }>>(new Map());
  const { density } = usePreferences();
  const rowHeight = density === "comfortable" ? 34 : 26;
  const headings = onSelect
    ? ["合约", ...columns]
    : [
        "合约",
        "最新价",
        "买一 / 量",
        "卖一 / 量",
        "成交量",
        "持仓量",
        "更新时间（北京时间）",
        "状态",
      ];
  const now = Date.now();
  const realtimeLabel = t("实时");
  const { start, end, topPad, bottomPad } = useVirtualRows(containerRef, rows.length, {
    enabled: !overviewStyle,
    rowHeight,
    viewportHeight: 560,
  });
  useEffect(() => {
    if (!selected || !containerRef.current) return;
    const index = rows.findIndex(row => rowKey(row) === selected);
    if (index < 0) return;
    const el = containerRef.current;
    if (!overviewStyle && rows.length >= 80 && el.clientHeight > 0) {
      const top = index * rowHeight;
      const bottom = top + rowHeight;
      const usable = Math.max(rowHeight, el.clientHeight - rowHeight);
      if (top < el.scrollTop) el.scrollTop = top;
      else if (bottom > el.scrollTop + usable) el.scrollTop = Math.max(0, bottom - usable);
    } else {
      el.querySelector<HTMLElement>('[data-selected="true"]')?.scrollIntoView?.({
        block: "nearest",
      });
    }
  }, [selected, rows, overviewStyle, rowHeight]);
  return (
    <div
      ref={containerRef}
      className="market-quote-table"
      tabIndex={0}
      role="region"
      aria-label={t("自选行情表")}
    >
      <table className="data-table">
        <thead>
          <tr>
            {headings.map(key => (
              <th
                scope="col"
                key={key}
                className={
                  [
                    "最新价",
                    "涨跌幅",
                    "涨跌",
                    "1分钟涨速",
                    "持仓量",
                    "成交量",
                    "买一 / 量",
                    "卖一 / 量",
                  ].includes(key)
                    ? "numeric"
                    : key === "状态"
                      ? "quote-status"
                      : undefined
                }
                aria-sort={sort?.column === key ? sort.direction : undefined}
              >
                {onSort && key !== "状态" ? (
                  <button type="button" className="quote-sort" onClick={() => onSort(key)}>
                    <span className="quote-heading-label">
                      {t(overviewStyle ? (overviewHeadings[key] ?? key) : key)}
                    </span>
                    <span
                      className="quote-sort-direction"
                      aria-hidden="true"
                      style={{ visibility: sort?.column === key ? "visible" : "hidden" }}
                    >
                      {sort?.direction === "ascending" ? "↑" : "↓"}
                    </span>
                  </button>
                ) : (
                  <span className="quote-heading-label">{t(key)}</span>
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {topPad > 0 && (
            <tr data-spacer aria-hidden="true">
              <td colSpan={headings.length} style={{ height: topPad }} />
            </tr>
          )}
          {rows.slice(start, end).map(row => {
            const id = rowKey(row);
            const { exchange, symbol } = row.instrument!;
            const name = nameFor?.(row);
            const q = row.quote;
            const change = quoteChange(row);
            const status = quoteStatus(market, row, now);
            const rowSpeed = speed(row);
            const tone = change
              ? change.amount > 0
                ? "up"
                : change.amount < 0
                  ? "down"
                  : "flat"
              : "flat";
            const lastNum = q?.last ? Number(q.last.text) : NaN;
            if (Number.isFinite(lastNum)) {
              const prev = prevLastRef.current.get(id);
              if (prev !== undefined && prev !== lastNum) {
                flashRef.current.set(id, {
                  dir: lastNum > prev ? "up" : "down",
                  until: now + 220,
                });
              }
              prevLastRef.current.set(id, lastNum);
            }
            const activeFlash = flashRef.current.get(id);
            const flashDir = activeFlash && activeFlash.until > now ? activeFlash.dir : undefined;
            return (
              <tr
                title={status !== realtimeLabel ? status : undefined}
                key={id}
                data-selected={selected === id}
                onClick={
                  onSelect
                    ? event => {
                        onSelect(id);
                        event.currentTarget
                          .querySelector<HTMLButtonElement>(".quote-select")
                          ?.focus({ preventScroll: true });
                      }
                    : undefined
                }
                onDoubleClick={onOpen ? () => onOpen(id) : undefined}
              >
                <td>
                  {onSelect ? (
                    <button
                      type="button"
                      className="quote-select"
                      data-quote-id={id}
                      aria-label={name ? `${name} · ${symbol}` : symbol}
                      title={name ? `${name} · ${symbol}` : symbol}
                      aria-pressed={selected === id}
                      onKeyDown={event => {
                        if (event.key === "Enter" && onOpen) {
                          event.preventDefault();
                          onOpen(id);
                          return;
                        }
                        if (!onNavigate || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
                        event.preventDefault();
                        onNavigate(id, event.key === "ArrowUp" ? -1 : 1);
                      }}
                    >
                      {name ?? symbol}
                    </button>
                  ) : (
                    <strong>{symbol}</strong>
                  )}
                  <small className="quote-venue">{exchange}</small>
                  {onSelect &&
                    status !== realtimeLabel &&
                    (!overviewStyle ||
                      row.subscription === Subscription.FAILED ||
                      !market.online ||
                      market.board.feed?.state !== FeedState.CONNECTED) && (
                      <small
                        className="quote-inline-status"
                        title={row.ctpError ? ctpErrorSummary(row.ctpError) : undefined}
                      >
                        {status}
                        {row.ctpError !== 0 && ` · CTP ${row.ctpError}`}
                      </small>
                    )}
                </td>
                {onSelect ? (
                  columns.map(column => (
                    <td
                      key={column}
                      className={`numeric ${column === "持仓量" || column === "成交量" ? "quote-activity" : ""}`}
                      data-tone={
                        column === "持仓量" || column === "成交量"
                          ? undefined
                          : column === "1分钟涨速"
                            ? (rowSpeed ?? 0) > 0
                              ? "up"
                              : (rowSpeed ?? 0) < 0
                                ? "down"
                                : "flat"
                            : tone
                      }
                      data-flash={column === "最新价" ? flashDir : undefined}
                    >
                      {column === "1分钟涨速"
                        ? (rowSpeed?.toFixed(2) ?? "—")
                        : column === "最新价"
                          ? (q?.last?.text ?? "—")
                          : column === "持仓量"
                            ? overviewStyle &&
                              q?.openInterest &&
                              Number(q.openInterest.text) >= 10000
                              ? `${(Number(q.openInterest.text) / 10000).toFixed(2)}${getLocale() === "zh-CN" ? "万" : " ×10k"}`
                              : q?.openInterest
                                ? groupedText(q.openInterest)
                                : "—"
                            : column === "成交量"
                              ? q
                                ? q.volume.toLocaleString(getLocale())
                                : "—"
                              : !change
                                ? "—"
                                : column === "涨跌幅"
                                  ? `${change.percent > 0 ? "+" : ""}${change.percent.toFixed(2)}%`
                                  : `${change.amount > 0 ? "+" : ""}${change.amount.toLocaleString(getLocale(), { maximumFractionDigits: 8 })}`}
                    </td>
                  ))
                ) : (
                  <>
                    <td className="numeric" data-tone={tone}>
                      {q?.last?.text ?? "—"}
                    </td>
                    <td className="numeric">
                      {q?.bids[0]?.price?.text ?? "—"} / {q?.bids[0]?.lots?.toString() ?? "—"}
                    </td>
                    <td className="numeric">
                      {q?.asks[0]?.price?.text ?? "—"} / {q?.asks[0]?.lots?.toString() ?? "—"}
                    </td>
                    <>
                      <td className="numeric">{q ? q.volume.toLocaleString(getLocale()) : "—"}</td>
                      <td className="numeric">
                        {q?.openInterest ? groupedText(q.openInterest) : "—"}
                      </td>
                    </>
                    <td>
                      {q?.exchangeMs !== undefined ? (
                        <time
                          dateTime={new Date(Number(q.exchangeMs)).toISOString()}
                          title={new Date(Number(q.exchangeMs)).toLocaleString("sv-SE", {
                            timeZone: "Asia/Shanghai",
                            hour12: false,
                          })}
                        >
                          {new Date(Number(q.exchangeMs)).toLocaleString("sv-SE", {
                            timeZone: "Asia/Shanghai",
                            hour12: false,
                          })}
                        </time>
                      ) : (
                        "—"
                      )}
                    </td>
                  </>
                )}
                {!onSelect && (
                  <td className="quote-status">
                    <span className="quote-status-label">{status}</span>
                    {row.ctpError !== 0 && (
                      <details>
                        <summary>{t("详情")}</summary>
                        {ctpErrorSummary(row.ctpError)}
                      </details>
                    )}
                  </td>
                )}
              </tr>
            );
          })}
          {bottomPad > 0 && (
            <tr data-spacer aria-hidden="true">
              <td colSpan={headings.length} style={{ height: bottomPad }} />
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
