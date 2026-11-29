import { useRef, useState, type CSSProperties } from "react";
import { TermStructureChart } from "@asterion/terminal/charts/TermStructureChart";
import { groupedText, priceTone } from "../../src/bridge/decimal";
import type { QuoteRow } from "../../src/generated/asterion/market_pb";
import { rowKey, type MarketView } from "../../src/host/market";
import { getLocale, translate, type MessageValues } from "../../src/i18n";
import { contractName } from "../../src/ui/contract-names";
import { priceTickOf } from "./price-tick";
import { quoteChange } from "./QuoteTable";
import { selectQuote } from "./selected-quote";
const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.futures-market", key, values);

// Months of one product share the exchange and the letters of the symbol.
export const sameProduct = (a: QuoteRow, b: QuoteRow) =>
  a.instrument!.exchange === b.instrument!.exchange &&
  a.instrument!.symbol.replace(/\d/g, "").toUpperCase() ===
    b.instrument!.symbol.replace(/\d/g, "").toUpperCase();
const tone = (row: QuoteRow) => {
  const amount = quoteChange(row)?.amount;
  return !amount ? undefined : amount > 0 ? "up" : "down";
};

// Under the chart: the day's figures, five levels of depth and the product's other months.
export function ContractQuote({ market, row }: { market: MarketView; row: QuoteRow }) {
  const [monthsOpen, setMonthsOpen] = useState(false);
  const q = row.quote;
  const months = market.board.rows
    .filter(other => sameProduct(other, row))
    .sort((a, b) => a.instrument!.symbol.localeCompare(b.instrument!.symbol));
  const levels = [4, 3, 2, 1, 0];
  const nextTermPoints = monthsOpen
    ? months.map(month => ({
        key: rowKey(month),
        symbol: month.instrument!.symbol,
        price: month.quote?.last?.text ?? "",
      }))
    : [];
  const termPointsRef = useRef(nextTermPoints);
  if (
    termPointsRef.current.length !== nextTermPoints.length ||
    termPointsRef.current.some(
      (item, index) =>
        item.key !== nextTermPoints[index]!.key ||
        item.symbol !== nextTermPoints[index]!.symbol ||
        item.price !== nextTermPoints[index]!.price,
    )
  )
    termPointsRef.current = nextTermPoints;
  const termPoints = termPointsRef.current;
  // Each level's lots as a bar against the largest of the ten.
  const most = Math.max(
    1,
    ...[...(q?.asks ?? []), ...(q?.bids ?? [])].map(l => Number(l.lots ?? 0)),
  );
  const bar = (lots: bigint | undefined) =>
    ({ "--depth": `${(Number(lots ?? 0) / most) * 100}%` }) as CSSProperties;
  const priceTick = priceTickOf(market, row.instrument!.exchange, row.instrument!.symbol);
  const ask1 = q?.asks[0]?.price?.text;
  const bid1 = q?.bids[0]?.price?.text;
  const spreadText = (() => {
    if (!ask1 || !bid1) return "";
    const diff = Number(ask1) - Number(bid1);
    if (!Number.isFinite(diff) || diff < 0) return "";
    const tick = Number(priceTick ?? 0);
    if (tick > 0) return t("价差 {ticks} 跳", { ticks: String(Math.round(diff / tick)) });
    return t("价差 {value}", { value: String(Number(diff.toFixed(6))) });
  })();
  return (
    <section className="contract-quote" aria-label={t("盘口")}>
      <table className="contract-depth" aria-label={t("买卖盘")}>
        <tbody>
          {levels.map(level => (
            <tr key={`ask${level}`}>
              <th>
                {t("卖")}
                {level + 1}
              </th>
              <td data-tone={priceTone(q?.asks[level]?.price, q?.previousSettlement)}>
                {q?.asks[level]?.price?.text ?? "—"}
              </td>
              <td className="depth-lots" data-side="ask" style={bar(q?.asks[level]?.lots)}>
                {q?.asks[level]?.lots?.toString() ?? "—"}
              </td>
            </tr>
          ))}
          <tr className="contract-depth-mid">
            <td colSpan={3}>
              <strong data-tone={priceTone(q?.last, q?.previousSettlement)}>
                {q?.last?.text ?? "—"}
              </strong>
              {spreadText && <span>{spreadText}</span>}
            </td>
          </tr>
          {[0, 1, 2, 3, 4].map(level => (
            <tr key={`bid${level}`}>
              <th>
                {t("买")}
                {level + 1}
              </th>
              <td data-tone={priceTone(q?.bids[level]?.price, q?.previousSettlement)}>
                {q?.bids[level]?.price?.text ?? "—"}
              </td>
              <td className="depth-lots" data-side="bid" style={bar(q?.bids[level]?.lots)}>
                {q?.bids[level]?.lots?.toString() ?? "—"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <dl className="contract-figures">
        {(() => {
          const oiChangeNum = q?.openInterestChange ? Number(q.openInterestChange.text) : NaN;
          const oiChangeTone =
            Number.isFinite(oiChangeNum) && oiChangeNum !== 0
              ? oiChangeNum > 0
                ? "up"
                : "down"
              : undefined;
          const oiChangeText = q?.openInterestChange
            ? `${oiChangeNum > 0 ? "+" : ""}${groupedText(q.openInterestChange)}`
            : undefined;
          return (
            [
              ["开盘", q?.open?.text, undefined],
              ["最高", q?.high?.text, undefined],
              ["最低", q?.low?.text, undefined],
              ["昨结算", q?.previousSettlement?.text, undefined],
              ["涨停", q?.upperLimit?.text, q?.upperLimit?.text ? "up" : undefined],
              ["跌停", q?.lowerLimit?.text, q?.lowerLimit?.text ? "down" : undefined],
              ["持仓量", q?.openInterest ? groupedText(q.openInterest) : undefined, undefined],
              ["日增仓", oiChangeText, oiChangeTone],
              ["成交量", q ? q.volume.toLocaleString(getLocale()) : undefined, undefined],
              ["交易日", q?.tradingDay, undefined],
            ] as const
          ).map(([label, value, figureTone]) => (
            <div key={label}>
              <dt>{t(label)}</dt>
              <dd data-tone={figureTone}>{value || "—"}</dd>
            </div>
          ));
        })()}
      </dl>
      {months.length > 1 && (
        <details
          className="contract-months"
          onToggle={event => setMonthsOpen(event.currentTarget.open)}
        >
          <summary>{t("同品种其他月份")}</summary>
          {monthsOpen && (
            <TermStructureChart
              points={termPoints}
              selectedKey={rowKey(row)}
              label={t("期限结构")}
              priceTick={priceTickOf(market, row.instrument!.exchange, row.instrument!.symbol)}
              referenceYear={q?.tradingDay ? Number(q.tradingDay.slice(0, 4)) : undefined}
              onSelect={selectQuote}
            />
          )}
          {months.map(month => {
            const change = quoteChange(month);
            return (
              <button
                key={rowKey(month)}
                type="button"
                aria-pressed={rowKey(month) === rowKey(row)}
                onClick={() => selectQuote(rowKey(month))}
              >
                <span>{contractName(month.instrument!, market.board.catalog)}</span>
                <span data-tone={tone(month)}>{month.quote?.last?.text ?? "—"}</span>
                <span data-tone={tone(month)}>
                  {change ? `${change.percent > 0 ? "+" : ""}${change.percent.toFixed(2)}%` : "—"}
                </span>
              </button>
            );
          })}
        </details>
      )}
    </section>
  );
}
