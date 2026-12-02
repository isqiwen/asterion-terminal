import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useWorkspaceActive } from "../../src/host/polling";
import { ActionError, useActionError } from "../../src/host/action-error";
import { useModalDialog } from "../../src/ui/dialog";
import { useMarket } from "../../src/host/market";
import { decimal, decimalText, groupedText, priceTone } from "../../src/bridge/decimal";
import { Offset, Side } from "../../src/generated/asterion/common_pb";
import {
  CostsState,
  type Account,
  type ContractTerms,
} from "../../src/generated/asterion/trading_pb";
import { FeedState, Subscription, type QuoteRow } from "../../src/generated/asterion/market_pb";
import type { MarketView } from "../../src/host/market";
import type { TerminalContext } from "../../src/host/feature-registry";
import { explicitCloseBuckets } from "../../src/ui/closePolicy";
import { contractName } from "../../src/ui/contract-names";
import { closableLots, openableLots } from "./exposure";
import {
  activeTickets,
  readTicketReceipt,
  ticketAccount,
  ticketChanged,
  ticketLots,
  ticketReference,
  writeTicket,
  type ManualTicket,
} from "./manual-ticket";
import {
  command,
  isProductPolicy,
  key,
  rowProduct,
  t,
  useTradingCatalog,
  type Run,
} from "./live-shared";

const offsetValues = {
  open: Offset.OPEN,
  close_today: Offset.CLOSE_TODAY,
  close_yesterday: Offset.CLOSE_YESTERDAY,
  close: Offset.CLOSE,
};

function stepPrice(
  raw: string,
  tickText: string | undefined,
  direction: 1 | -1,
  fallback?: string,
) {
  const tick = tickText?.trim();
  if (!tick || !/^\d+(\.\d+)?$/.test(tick)) return undefined;
  const baseText = raw.trim() || fallback?.trim() || "";
  if (!/^\d+(\.\d+)?$/.test(baseText)) return undefined;
  const decimals = Math.max(
    (tick.split(".")[1] ?? "").length,
    (baseText.split(".")[1] ?? "").length,
  );
  const scale = 10n ** BigInt(decimals);
  const toScaled = (text: string) => {
    const [whole, frac = ""] = text.split(".");
    return BigInt(whole!) * scale + BigInt(frac.padEnd(decimals, "0"));
  };
  const next = toScaled(baseText) + BigInt(direction) * toScaled(tick);
  if (next <= 0n) return undefined;
  const whole = next / scale;
  const frac = (next % scale).toString().padStart(decimals, "0").replace(/0+$/, "");
  return frac ? `${whole}.${frac}` : whole.toString();
}

function quoteIssue(market: MarketView | null, row: QuoteRow | undefined, now: number) {
  const quote = row?.quote;
  if (
    !market?.online ||
    market.board.feed?.state !== FeedState.CONNECTED ||
    row?.subscription !== Subscription.ACTIVE ||
    quote?.exchangeMs === undefined
  )
    return "报价已过期";
  const exchangeMs = Number(quote.exchangeMs);
  if (exchangeMs > now + 5000) return "来源时间超前";
  if (now - exchangeMs > 30000 || now - Number(quote.receivedMs) > 30000) return "报价已过期";
  return undefined;
}

function usableQuote(market: MarketView | null, row: QuoteRow | undefined, now: number) {
  return quoteIssue(market, row, now) === undefined;
}

const formatMoney = (value: number) =>
  groupedText(decimal((Math.abs(value) < 0.005 ? 0 : value).toFixed(2)));

// What a position's close puts in the ticket; it is never sent by itself.
export type Preset = {
  contract: string;
  offset: "open" | "close_today" | "close_yesterday" | "close";
  quantity: string;
  side: Side;
};

// The owner's limit order on one allowed contract. Buying and selling are
// separate buttons that name the account, so pressing Enter in a field never
// sends an order. With `confirm` (a real-money account) either button first
// shows what will be sent. `preset` fills the fields and marks the side to press.
export function OrderTicket({
  connection,
  destination,
  record,
  snapshot,
  busy,
  accountName,
  confirm,
  run,
  onSent,
  preset,
  onPresetApplied,
  initialContract,
  onContract,
  onDefaultContract,
}: Pick<TerminalContext, "snapshot" | "busy"> & {
  connection?: string;
  destination?: string;
  record: Account;
  accountName: string;
  confirm: boolean;
  run: Run;
  onSent: () => void;
  preset?: Preset;
  onPresetApplied?: () => void;
  initialContract?: string;
  // Told which contract the ticket is on, so the chart beside it can follow.
  onContract?: (contract: string) => void;
  onDefaultContract?: (contract: string) => void;
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const [pending, setPending] = useState<Side>();
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const scope = useRef({ open: true });
  const { error: receiptError, clear, fail } = useActionError();
  const identity = ticketAccount(record);
  const visible = useWorkspaceActive();
  useLayoutEffect(() => {
    const current = { open: visible };
    if (!visible) setPending(undefined);
    scope.current = current;
    return () => {
      current.open = false;
    };
  }, [identity, connection, record.session?.policyRevision, visible]);
  const formRef = useRef<HTMLFormElement>(null);
  const confirmDialog = useRef<HTMLDialogElement>(null);
  useModalDialog(confirmDialog, pending !== undefined);
  const [order, setOrder] = useState<{
    contract: string;
    offset: keyof typeof offsetValues;
    quantity: string;
    price: string;
  }>({
    contract: initialContract ?? "",
    offset: "open",
    quantity: "1",
    price: "",
  });
  const previousInitial = useRef(initialContract);
  useEffect(() => {
    if (!initialContract || previousInitial.current === initialContract) return;
    previousInitial.current = initialContract;
    setPending(undefined);
    setSuggested(undefined);
    setOrder(current => ({
      ...current,
      contract: initialContract,
      price: current.contract === initialContract ? current.price : "",
    }));
  }, [initialContract]);
  const [suggested, setSuggested] = useState<Side>();
  const policyContracts = record.session?.policy?.contracts;
  const positions = record.session?.positions;
  const hasProductPolicy = (policyContracts ?? []).some(isProductPolicy);
  const { contracts: listed } = useTradingCatalog(hasProductPolicy ? (connection ?? "") : "");
  const contracts = useMemo(() => {
    const result: ContractTerms[] = [];
    const seen = new Set<string>();
    const addContract = (entry: ContractTerms) => {
      const id = key(entry.instrument);
      if (!seen.has(id)) {
        seen.add(id);
        result.push(entry);
      }
    };
    for (const item of policyContracts ?? []) {
      if (!isProductPolicy(item)) {
        addContract(item);
        continue;
      }
      const exchange = item.instrument?.exchange ?? "";
      for (const row of listed) {
        if (row.instrument?.exchange === exchange && rowProduct(row) === item.product) {
          addContract({ ...item, instrument: row.instrument });
        }
      }
      for (const pos of positions ?? []) {
        const sym = pos.instrument?.symbol ?? "";
        if (
          pos.instrument?.exchange === exchange &&
          sym.startsWith(item.product) &&
          /^\d{3,4}$/.test(sym.slice(item.product.length))
        ) {
          addContract({ ...item, instrument: pos.instrument });
        }
      }
    }
    return result;
  }, [policyContracts, listed, positions]);
  const traded = order.contract
    ? contracts.find(item => key(item.instrument) === order.contract)
    : contracts[0];
  const exchange = traded?.instrument?.exchange ?? "";
  const symbol = traded?.instrument?.symbol ?? "";
  const tradedKey = traded ? key(traded.instrument) : "";
  const explicit = Boolean(order.contract);
  useEffect(() => {
    if (!tradedKey) return;
    if (explicit) onContract?.(tradedKey);
    else (onDefaultContract ?? onContract)?.(tradedKey);
  }, [tradedKey, explicit, onContract, onDefaultContract]);
  const explicitBuckets = explicitCloseBuckets(snapshot, exchange);
  const session = record.session;
  const offset =
    order.offset === "open"
      ? "open"
      : explicitBuckets
        ? order.offset === "close"
          ? "close_today"
          : order.offset
        : "close";
  // Lots of the contract's long or short position free to close now.
  const closableBuckets = (side: Side) => {
    const position = session?.positions.find(
      item => traded && key(item.instrument) === key(traded.instrument) && item.side === side,
    );
    return position && session
      ? closableLots(session, position, explicitBuckets)
      : { today: 0, yesterday: 0, total: 0 };
  };
  const closable = (side: Side) => {
    const buckets = closableBuckets(side);
    if (!explicitBuckets || offset === "open") return buckets.total;
    return offset === "close_today"
      ? buckets.today
      : offset === "close_yesterday"
        ? buckets.yesterday
        : buckets.total;
  };
  const formatClosable = (labelKey: string, side: Side) => {
    const buckets = closableBuckets(side);
    const active = closable(side);
    if (explicitBuckets && buckets.today > 0 && buckets.yesterday > 0)
      return `${t(labelKey, { n: active })} (${t("今 {t} / 昨 {y}", { t: buckets.today, y: buckets.yesterday })})`;
    return t(labelKey, { n: active });
  };
  const market = useMarket();
  const rows = market?.board.rows;
  const catalog = market?.board.catalog;
  const quoteRow = rows?.find(row => key(row.instrument) === key(traded?.instrument));
  const quote = quoteRow?.quote;
  const quoteProblem = quoteIssue(market, quoteRow, now);
  const quoteUsable = quoteProblem === undefined;
  // A preset applies once; selling takes the best bid and buying the best ask, if quoted.
  const applied = useRef<Preset>(undefined);
  useEffect(() => {
    if (!preset || applied.current === preset) return;
    applied.current = preset;
    const row = rows?.find(row => key(row.instrument) === preset.contract);
    const book = usableQuote(market, row, now) ? row?.quote : undefined;
    const price = (preset.side === Side.SELL ? book?.bids[0] : book?.asks[0])?.price?.text;
    setPending(undefined);
    setSuggested(preset.side);
    setOrder({ ...preset, price: price ?? "" });
    onPresetApplied?.();
  }, [preset, market, rows, now, onPresetApplied]);
  const offsetLabels = {
    open: "开仓",
    close_today: "平今",
    close_yesterday: "平昨",
    close: "平仓",
  };
  const offsetOptions: readonly (keyof typeof offsetValues)[] = explicitBuckets
    ? ["open", "close_today", "close_yesterday"]
    : ["open", "close"];
  const maxLots = Number(decimalText(record.session?.policy?.limits?.maxOrderLots));
  const totalLots = /^[1-9][0-9]*$/.test(order.quantity) ? BigInt(order.quantity) : 0n;
  const step =
    offset !== "open" && Number.isFinite(maxLots) && maxLots >= 1
      ? BigInt(Math.floor(maxLots))
      : totalLots;
  const count = step > 0n ? (totalLots + step - 1n) / step : 1n;
  const fill = (price: string | undefined) => price && setOrder(current => ({ ...current, price }));
  const submit = (side: Side, form: HTMLFormElement | null) => {
    if (!scope.current.open || submittingRef.current || !form?.reportValidity() || !traded) return;
    if (confirm && pending !== side) return setPending(side);
    setPending(undefined);
    setSuggested(undefined);
    const contractInstrument = traded.instrument;
    const sentContract = key(contractInstrument);
    const targetOffset = offsetValues[offset];
    const limitPrice = order.price;
    if (totalLots <= 0n) return;
    const owner = scope.current;
    const ticket: ManualTicket = {
      id: crypto.randomUUID(),
      created: Date.now(),
      account: identity,
      accountId: record.id,
      destination: destination ?? identity,
      slot: JSON.stringify([identity, sentContract, side, targetOffset]),
      exchange,
      symbol,
      side,
      offset: targetOffset,
      price: limitPrice,
      total: totalLots,
      step,
      issued: 0n,
      acknowledged: 0n,
    };
    clear();
    activeTickets.add(ticket.id);
    submittingRef.current = true;
    setSubmitting(true);
    void (async () => {
      try {
        while (owner.open && ticketLots(ticket, ticket.acknowledged) < totalLots) {
          ticket.issued++;
          await writeTicket(ticket, ticket.issued === 1n ? "start" : "progress");
          if (!owner.open) {
            ticket.issued--;
            await writeTicket(ticket, "progress");
            break;
          }
          const ref = ticketReference(ticket, ticket.issued);
          const leg = ticketLots(ticket, ticket.issued) - ticketLots(ticket, ticket.acknowledged);
          const sent = await command(
            run,
            record,
            () => ({
              case: "submitOrder",
              value: {
                orderId: ref.orderId,
                instrument: contractInstrument,
                side,
                offset: targetOffset,
                lots: decimal(String(leg)),
                price: decimal(limitPrice),
              },
            }),
            ref.requestId,
          );
          if (!sent) {
            if (connection) {
              const receipt = await readTicketReceipt(connection, record.id, ref);
              await writeTicket({ ...ticket, checkedEvidence: receipt.evidence }, "verify");
            }
            return;
          }
          ticket.acknowledged = ticket.issued;
          await writeTicket(ticket, "progress");
          const remaining = totalLots - ticketLots(ticket, ticket.acknowledged);
          // A row chosen beside the ticket may have moved it to another contract meanwhile.
          if (owner.open && count > 1n && remaining > 0n)
            setOrder(current =>
              (current.contract || sentContract) === sentContract
                ? { ...current, quantity: String(remaining) }
                : current,
            );
        }
        if (owner.open) onSent();
      } catch (reason) {
        if (owner.open) fail(reason);
      } finally {
        activeTickets.delete(ticket.id);
        window.dispatchEvent(new Event(ticketChanged));
        submittingRef.current = false;
        setSubmitting(false);
      }
    })();
  };
  const locked = busy || submitting;
  const tickText = traded?.priceTick?.text;
  const closableTarget =
    offset === "open"
      ? 0
      : suggested
        ? closable(suggested === Side.SELL ? Side.BUY : Side.SELL)
        : Math.max(closable(Side.BUY), closable(Side.SELL));
  const stepBy = (direction: 1 | -1) => {
    const next = stepPrice(
      order.price,
      tickText,
      direction,
      quoteUsable ? quote?.last?.text : undefined,
    );
    if (next) setOrder(current => ({ ...current, price: next }));
  };
  const most = Math.max(
    1,
    ...[...(quote?.asks ?? []), ...(quote?.bids ?? [])].map(item => Number(item.lots ?? 0)),
  );
  const depth = (lots: bigint | undefined) =>
    ({ "--depth": `${(Number(lots ?? 0) / most) * 100}%` }) as CSSProperties;

  const ask1 = quote?.asks[0]?.price?.text;
  const bid1 = quote?.bids[0]?.price?.text;
  const spread = useMemo(() => {
    if (!ask1 || !bid1) return undefined;
    const diff = Number(ask1) - Number(bid1);
    if (!Number.isFinite(diff) || diff < 0) return undefined;
    const tick = Number(tickText ?? 0);
    if (tick > 0) {
      const ticks = Math.round(diff / tick);
      return t("价差 {ticks} 跳", { ticks: String(ticks) });
    }
    return t("价差 {value}", { value: String(Number(diff.toFixed(6))) });
  }, [ask1, bid1, tickText]);

  const estimate = useMemo(() => {
    if (!traded || totalLots <= 0n || totalLots > 1_000_000n) return undefined;
    const priceNum = Number(order.price.trim() || (quoteUsable ? (quote?.last?.text ?? "") : ""));
    const multiplier = Number(traded.multiplier?.text ?? 0);
    if (
      !Number.isFinite(priceNum) ||
      priceNum <= 0 ||
      !Number.isFinite(multiplier) ||
      multiplier <= 0
    )
      return undefined;
    const lotsNum = Number(totalLots);
    const notional = lotsNum * priceNum * multiplier;
    if (!Number.isFinite(notional) || notional <= 0) return undefined;
    const costRow = session?.costs.find(
      item => item.state === CostsState.READY && key(item.instrument) === tradedKey,
    );
    const marginPerLot = Number(costRow?.costs?.marginPerLot?.text ?? 0);
    const marginRate = Number(costRow?.costs?.marginRate?.text ?? 0);
    const margin =
      costRow?.costs && (marginPerLot > 0 || marginRate > 0)
        ? lotsNum * marginPerLot + notional * marginRate
        : undefined;
    return { notional, margin };
  }, [traded, totalLots, order.price, quoteUsable, quote?.last?.text, session?.costs, tradedKey]);

  const quickPrices = [
    { label: "买一", price: bid1, tone: "bid" as const },
    { label: "卖一", price: ask1, tone: "ask" as const },
    { label: "涨停", price: quote?.upperLimit?.text, tone: "up" as const },
    { label: "跌停", price: quote?.lowerLimit?.text, tone: "down" as const },
  ];

  const trimmedPrice = order.price.trim();
  const hasDeepLevels = Boolean(
    quote && [1, 2, 3, 4].some(l => Boolean(quote.asks[l]?.price || quote.bids[l]?.price)),
  );
  const askLevels = hasDeepLevels ? [4, 3, 2, 1, 0] : [0];
  const bidLevels = hasDeepLevels ? [0, 1, 2, 3, 4] : [0];

  return (
    <form
      ref={formRef}
      className="order-ticket-form"
      data-suggested={suggested !== undefined || undefined}
      aria-label={t("CTP 委托")}
      onSubmit={event => event.preventDefault()}
    >
      <ActionError error={receiptError} namespace="asterion.terminal.trading" />
      <fieldset disabled={locked || pending !== undefined}>
        <div className="futures-fields">
          <label className="ticket-field-wide">
            {t("合约")}
            <select
              aria-label={t("委托合约")}
              required
              value={traded ? key(traded.instrument) : ""}
              onChange={event => {
                const nextContract = event.target.value;
                setPending(undefined);
                setSuggested(undefined);
                setOrder(current => ({
                  ...current,
                  contract: nextContract,
                  price: nextContract === key(traded?.instrument) ? current.price : "",
                }));
              }}
            >
              {!traded && (
                <option value="" disabled>
                  {order.contract ? order.contract.replace(".", " · ") : t("请选择合约")}
                </option>
              )}
              {contracts.map(item => {
                const name = item.instrument ? contractName(item.instrument, catalog) : undefined;
                return (
                  <option key={key(item.instrument)} value={key(item.instrument)}>
                    {item.instrument?.exchange} · {item.instrument?.symbol}
                    {name ? ` · ${name}` : ""}
                  </option>
                );
              })}
            </select>
          </label>
        </div>
        <div className="order-book" role="group" aria-label={t("五档行情")}>
          {quote ? (
            <>
              {askLevels.map(level => {
                const ask = quote.asks[level];
                const matched = Boolean(trimmedPrice && ask?.price?.text === trimmedPrice);
                return (
                  <button
                    key={`ask${level}`}
                    type="button"
                    className="order-ask"
                    data-matched={matched || undefined}
                    data-tone={priceTone(ask?.price, quote.previousSettlement)}
                    style={depth(ask?.lots)}
                    disabled={!quoteUsable || !ask?.price}
                    onClick={() => fill(ask?.price?.text)}
                  >
                    <span>{t("卖{n}", { n: level + 1 })}</span>
                    <span>{ask?.price?.text ?? "—"}</span>
                    <span>{ask?.price ? String(ask.lots ?? "") : ""}</span>
                  </button>
                );
              })}
              <div className="order-mid">
                <button
                  type="button"
                  className="order-last"
                  data-tone={priceTone(quote.last, quote.previousSettlement)}
                  disabled={!quoteUsable || !quote.last}
                  onClick={() => fill(quote.last?.text)}
                >
                  {t("最新 {price}", { price: quote.last?.text ?? "—" })}
                </button>
                {spread && <span className="order-spread">{spread}</span>}
              </div>
              {bidLevels.map(level => {
                const bid = quote.bids[level];
                const matched = Boolean(trimmedPrice && bid?.price?.text === trimmedPrice);
                return (
                  <button
                    key={`bid${level}`}
                    type="button"
                    className="order-bid"
                    data-first-bid={level === 0 || undefined}
                    data-matched={matched || undefined}
                    data-tone={priceTone(bid?.price, quote.previousSettlement)}
                    style={depth(bid?.lots)}
                    disabled={!quoteUsable || !bid?.price}
                    onClick={() => fill(bid?.price?.text)}
                  >
                    <span>{t("买{n}", { n: level + 1 })}</span>
                    <span>{bid?.price?.text ?? "—"}</span>
                    <span>{bid?.price ? String(bid.lots ?? "") : ""}</span>
                  </button>
                );
              })}
            </>
          ) : (
            <p className="subtle">{t("无行情")}</p>
          )}
        </div>
        {quote && (
          <p role="status" className={quoteUsable ? "subtle ticket-quote-time" : "alert"}>
            {quote.exchangeMs === undefined
              ? t("报价时间未知")
              : t("报价时间 {time}", {
                  time: new Date(Number(quote.exchangeMs)).toLocaleTimeString("sv-SE", {
                    timeZone: "Asia/Shanghai",
                    hour12: false,
                  }),
                })}
            {quoteProblem && ` · ${t(quoteProblem)}`}
          </p>
        )}
        <div className="futures-fields">
          <div className="ticket-offset-group" role="group" aria-label={t("开平仓")}>
            {offsetOptions.map(option => (
              <button
                key={option}
                type="button"
                aria-pressed={offset === option}
                onClick={() => {
                  setSuggested(undefined);
                  setOrder(current => ({ ...current, offset: option }));
                }}
              >
                {t(offsetLabels[option])}
              </button>
            ))}
          </div>
          <label className="ticket-field-wide">
            {t("委托手数")}
            <input
              aria-label={t("委托手数")}
              inputMode="numeric"
              pattern="[1-9][0-9]*"
              value={order.quantity}
              onChange={event => setOrder({ ...order, quantity: event.target.value })}
              required
            />
          </label>
          <div className="ticket-quick-lots" role="group" aria-label={t("快捷手数")}>
            {["1", "5", "10"].map(lots => (
              <button
                key={lots}
                type="button"
                aria-pressed={order.quantity === lots}
                onClick={() => setOrder(current => ({ ...current, quantity: lots }))}
              >
                {lots}
              </button>
            ))}
            {closableTarget > 0 && (
              <button
                type="button"
                aria-pressed={order.quantity === String(closableTarget)}
                onClick={() =>
                  setOrder(current => ({ ...current, quantity: String(closableTarget) }))
                }
              >
                {t("全部可平")}
              </button>
            )}
          </div>
          <label className="ticket-field-wide">
            {t("限价")}
            <span className="ticket-stepper">
              <input
                aria-label={t("限价")}
                inputMode="decimal"
                pattern="\s*\d+(\.\d{1,8})?\s*"
                value={order.price}
                placeholder={
                  traded ? t("最小变动 {tick}", { tick: decimalText(traded.priceTick) }) : ""
                }
                onChange={event => setOrder({ ...order, price: event.target.value })}
                required
              />
              {tickText && (
                <>
                  <button
                    type="button"
                    aria-label={t("减一跳")}
                    title={t("减一跳")}
                    disabled={!order.price.trim() && !(quoteUsable && quote?.last?.text)}
                    onClick={() => stepBy(-1)}
                  >
                    −
                  </button>
                  <button
                    type="button"
                    aria-label={t("加一跳")}
                    title={t("加一跳")}
                    disabled={!order.price.trim() && !(quoteUsable && quote?.last?.text)}
                    onClick={() => stepBy(1)}
                  >
                    +
                  </button>
                </>
              )}
            </span>
          </label>
          {quote && (
            <div className="ticket-quick-prices" role="group" aria-label={t("快捷填价")}>
              {quickPrices.map(item => (
                <button
                  key={item.label}
                  type="button"
                  data-tone={item.tone}
                  title={item.price ? `${t(item.label)} ${item.price}` : undefined}
                  disabled={!quoteUsable || !item.price}
                  onClick={() => fill(item.price)}
                >
                  {t(item.label)}
                </button>
              ))}
            </div>
          )}
        </div>
        {!traded && order.contract && (
          <p className="alert" role="alert">
            {t("合约 {contract} 不在此账户的可交易合约中", { contract: order.contract })}
          </p>
        )}
        {traded && session && (
          <p className="ticket-capacity" aria-label={t("可开与可平手数")}>
            {[
              t("可开 {n}", { n: openableLots(session, key(traded.instrument)) }),
              formatClosable("可平多 {n}", Side.BUY),
              formatClosable("可平空 {n}", Side.SELL),
            ].join(" · ")}
          </p>
        )}
        {estimate && (
          <p className="ticket-estimate" aria-label={t("预估敞口")}>
            <span>{t("名义 {value}", { value: formatMoney(estimate.notional) })}</span>
            {estimate.margin !== undefined && (
              <span>{t("预估保证金 {value}", { value: formatMoney(estimate.margin) })}</span>
            )}
          </p>
        )}
        {suggested !== undefined && symbol && (
          <p className="ticket-preset-hint">
            {t("已预填平仓：{side} {symbol} {lots} 手（{offset}）", {
              side: t(suggested === Side.BUY ? "买入" : "卖出"),
              symbol,
              lots: order.quantity,
              offset: t(offsetLabels[offset]),
            })}
          </p>
        )}
        <div className="source-actions">
          {[Side.BUY, Side.SELL].map(side => (
            <button
              key={side}
              type="button"
              className={side === Side.BUY ? "order-buy" : "order-sell"}
              data-suggested={suggested === side || undefined}
              disabled={!traded}
              onClick={event => submit(side, event.currentTarget.form)}
            >
              {t(side === Side.BUY ? "买入" : "卖出")}{" "}
              <small>{symbol ? `${symbol} · ${accountName}` : accountName}</small>
            </button>
          ))}
        </div>
      </fieldset>
      {pending !== undefined && (
        <dialog
          ref={confirmDialog}
          className="order-confirm"
          role="alertdialog"
          aria-label={t("确认委托")}
          onCancel={event => {
            event.preventDefault();
            if (!locked) setPending(undefined);
          }}
          onClose={event => {
            if (!event.currentTarget.open && !locked) setPending(undefined);
          }}
        >
          <p>
            {count > 1n
              ? t(
                  "{side} {contract} {offset} {lots} 手（拆分为 {count} 笔），限价 {price}，账户 {account}",
                  {
                    side: t(pending === Side.BUY ? "买入" : "卖出"),
                    contract: `${exchange} · ${symbol}`,
                    offset: t(offsetLabels[offset]),
                    lots: order.quantity,
                    count: String(count),
                    price: order.price,
                    account: accountName,
                  },
                )
              : t("{side} {contract} {offset} {lots} 手，限价 {price}，账户 {account}", {
                  side: t(pending === Side.BUY ? "买入" : "卖出"),
                  contract: `${exchange} · ${symbol}`,
                  offset: t(offsetLabels[offset]),
                  lots: order.quantity,
                  price: order.price,
                  account: accountName,
                })}
          </p>
          <button
            type="button"
            className="danger"
            disabled={locked}
            onClick={() => submit(pending, formRef.current)}
          >
            {t("确认发送")}
          </button>
          <button type="button" autoFocus disabled={locked} onClick={() => setPending(undefined)}>
            {t("取消")}
          </button>
        </dialog>
      )}
    </form>
  );
}

// Read-only five-level book shown in the side rail while an automated strategy owns orders.
export function LiveOrderBook({ contract, priceTick }: { contract: string; priceTick?: string }) {
  const market = useMarket();
  const row = market?.board.rows.find(item => key(item.instrument) === contract);
  const quote = row?.quote;
  if (!contract || !quote) return null;
  const most = Math.max(
    1,
    ...[...(quote.asks ?? []), ...(quote.bids ?? [])].map(item => Number(item.lots ?? 0)),
  );
  const depth = (lots: bigint | undefined) =>
    ({ "--depth": `${(Number(lots ?? 0) / most) * 100}%` }) as CSSProperties;
  const hasDeep = [1, 2, 3, 4].some(l => Boolean(quote.asks[l]?.price || quote.bids[l]?.price));
  const askLevels = hasDeep ? [4, 3, 2, 1, 0] : [0];
  const bidLevels = hasDeep ? [0, 1, 2, 3, 4] : [0];
  const ask1 = quote.asks[0]?.price?.text;
  const bid1 = quote.bids[0]?.price?.text;
  const spread = (() => {
    if (!ask1 || !bid1) return undefined;
    const diff = Number(ask1) - Number(bid1);
    if (!Number.isFinite(diff) || diff < 0) return undefined;
    const tick = Number(priceTick ?? 0);
    if (tick > 0) return t("价差 {ticks} 跳", { ticks: String(Math.round(diff / tick)) });
    return t("价差 {value}", { value: String(Number(diff.toFixed(6))) });
  })();
  return (
    <section className="order-book order-book-readonly" aria-label={t("五档行情")}>
      <div className="order-book-head">
        <code>{row?.instrument?.symbol}</code>
        {spread && <span className="order-spread">{spread}</span>}
      </div>
      {askLevels.map(level => {
        const ask = quote.asks[level];
        return (
          <div
            key={`ask${level}`}
            className="order-book-row order-ask"
            data-tone={priceTone(ask?.price, quote.previousSettlement)}
            style={depth(ask?.lots)}
          >
            <span>{t("卖{n}", { n: level + 1 })}</span>
            <span>{ask?.price?.text ?? "—"}</span>
            <span>{ask?.price ? String(ask.lots ?? "") : ""}</span>
          </div>
        );
      })}
      <div className="order-mid">
        <span className="order-last" data-tone={priceTone(quote.last, quote.previousSettlement)}>
          {t("最新 {price}", { price: quote.last?.text ?? "—" })}
        </span>
      </div>
      {bidLevels.map(level => {
        const bid = quote.bids[level];
        return (
          <div
            key={`bid${level}`}
            className="order-book-row order-bid"
            data-first-bid={level === 0 || undefined}
            data-tone={priceTone(bid?.price, quote.previousSettlement)}
            style={depth(bid?.lots)}
          >
            <span>{t("买{n}", { n: level + 1 })}</span>
            <span>{bid?.price?.text ?? "—"}</span>
            <span>{bid?.price ? String(bid.lots ?? "") : ""}</span>
          </div>
        );
      })}
    </section>
  );
}
