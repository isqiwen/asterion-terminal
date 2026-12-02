import { HistoryPages } from "./AccountRecords";
import { useSequentialPoll } from "../../src/host/polling";
import { useEffect, useState } from "react";
import { tradingCall } from "../../src/bridge/trading";
import { Side } from "../../src/generated/asterion/common_pb";
import {
  CancelDispatch,
  ReceiptEvidence,
  type Account,
  type OrderReceipt,
  type OrderReceipts,
  type StrategyRunSummary,
} from "../../src/generated/asterion/trading_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import { offsets, statuses, t } from "./live-shared";
import {
  activeTickets,
  readTicketReceipt,
  listTickets,
  ticketAccount,
  ticketChanged,
  ticketLots,
  ticketReference,
  writeTicket,
  type ManualTicket,
} from "./manual-ticket";

function ReceiptStatus({ row }: { row: OrderReceipt }) {
  const label =
    row.evidence === ReceiptEvidence.BROKER
      ? (statuses[row.state] ?? "柜台状态待核对")
      : row.evidence === ReceiptEvidence.NOT_SENT
        ? "已确认未发送"
        : row.evidence === ReceiptEvidence.VERIFIED_ABSENT
          ? "已人工核实无此单"
          : row.evidence === ReceiptEvidence.RECORDED
            ? "已记账，委托状态待柜台确认"
            : "账本尚无记录，发送结果待核对";
  return (
    <span>
      {t(label)}
      {row.filledLots &&
        ` · ${t("成交 {filled}/{lots} 手", { filled: row.filledLots.text, lots: row.lots?.text ?? "—" })}`}
      {row.orderError !== 0 && ` · ${t("委托错误 {code}", { code: row.orderError })}`}
      {row.cancel === CancelDispatch.RECORDED && ` · ${t("撤单已记账，发送待核对")}`}
      {row.cancel === CancelDispatch.ACKNOWLEDGED && ` · ${t("撤单请求已由 SDK 接收")}`}
      {row.cancel === CancelDispatch.UNCONFIRMED && ` · ${t("撤单发送未获确认")}`}
      {row.dispatchError !== 0 && ` · ${t("撤单发送码 {code}", { code: row.dispatchError })}`}
      {row.lastBrokerCancelError !== undefined &&
        ` · ${row.lastBrokerCancelError ? t("上次柜台拒撤 {code}", { code: row.lastBrokerCancelError }) : t("柜台已拒撤，未提供错误码")}`}
    </span>
  );
}

function TicketReceipt({ ticket, connection }: { ticket: ManualTicket; connection: string }) {
  const [selected, setSelected] = useState<bigint>();
  const [row, setRow] = useState<OrderReceipt>();
  const [verified, setVerified] = useState(false);
  const [checking, setChecking] = useState(false);
  const { error, attempt } = useActionError();
  const issuedLots = ticketLots(ticket, ticket.issued);
  const ackLots = ticketLots(ticket, ticket.acknowledged);
  const incomplete = ackLots < ticket.total && !ticket.reviewed;
  const leg = selected ?? (ticket.issued || 1n);
  const ref = ticketReference(ticket, leg);
  const active = activeTickets.has(ticket.id);
  const uncertain = issuedLots - ackLots;
  const evidence = ticket.checkedEvidence;
  const confirmed = evidence === ReceiptEvidence.BROKER;
  const unsent = evidence === ReceiptEvidence.NOT_SENT;
  const absent = evidence === ReceiptEvidence.VERIFIED_ABSENT;
  const summary =
    t("已回执 {ack} 手 · 待核对 {unknown} 手 · 未发送 {unsent} 手", {
      ack: String(confirmed ? issuedLots : ackLots),
      unknown: String(confirmed || unsent || absent ? 0n : uncertain),
      unsent: String(ticket.total - issuedLots + (unsent ? uncertain : 0n)),
    }) + (absent ? " · " + t("已核实无单 {lots} 手", { lots: String(uncertain) }) : "");
  return (
    <details className="order-receipt" open={incomplete || undefined}>
      <summary>
        {ticket.symbol} · {t(ticket.side === Side.BUY ? "买入" : "卖出")}
        {t(offsets[ticket.offset]!)} · {summary}
      </summary>
      <p>
        {ticket.accountId} · {ticket.exchange} · {ticket.symbol} · {t("限价")} {ticket.price} ·{" "}
        {new Date(ticket.created).toLocaleString()}
      </p>
      {ticket.issued > 0n && (
        <>
          <div className="source-actions">
            <button
              type="button"
              aria-label={t("上一腿")}
              disabled={leg <= 1n}
              onClick={() => setSelected(leg - 1n)}
            >
              ‹
            </button>
            <span>
              {t("第 {leg} 笔 · {lots} 手", {
                leg: String(leg),
                lots: String(ticketLots(ticket, leg) - ticketLots(ticket, leg - 1n)),
              })}
            </span>
            <button
              type="button"
              aria-label={t("下一腿")}
              disabled={leg >= ticket.issued}
              onClick={() => setSelected(leg + 1n)}
            >
              ›
            </button>
            <button
              type="button"
              disabled={checking}
              onClick={() => {
                setChecking(true);
                void attempt(async () => {
                  const found = await readTicketReceipt(connection, ticket.accountId, ref);
                  setRow(found);
                  if (!active && leg === ticket.issued && ticket.acknowledged < leg)
                    await writeTicket({ ...ticket, checkedEvidence: found.evidence }, "verify");
                }).finally(() => setChecking(false));
              }}
            >
              {t("核对回执")}
            </button>
          </div>
          <p>
            {t("请求号")} <code>{ref.requestId}</code>
            <br />
            {t("委托号")} <code>{ref.orderId}</code>
          </p>
          {row?.reference?.orderId === ref.orderId && (
            <p role="status">
              <ReceiptStatus row={row} />
              {row.brokerKey && ` · ${row.tradingDay} · ${row.brokerKey}`}
            </p>
          )}
        </>
      )}
      {incomplete && !active && (
        <div>
          <label>
            <input
              type="checkbox"
              checked={verified}
              onChange={event => setVerified(event.target.checked)}
            />
            {t("已在柜台逐笔核对，结束本批并保留未发送手数")}
          </label>
          <button
            type="button"
            disabled={!verified || checking}
            onClick={() => void attempt(() => writeTicket(ticket, "review"))}
          >
            {t("结束本批")}
          </button>
        </div>
      )}
      <ActionError error={error} namespace="asterion.terminal.trading" />
    </details>
  );
}

export function ManualReceipts({
  record,
  connection,
  destination,
}: {
  record?: Account;
  connection: string;
  destination?: string;
}) {
  const scope = record ? ticketAccount(record) : destination;
  const index = record ? "account" : "destination";
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<Awaited<ReturnType<typeof listTickets>>>();
  const { error, fail } = useActionError();
  useEffect(() => {
    if (!scope) return;
    let lastRead = 0;
    const read = () => {
      const readId = ++lastRead;
      void listTickets(index, scope, offset, 5).then(
        result => {
          if (readId === lastRead) setPage(result);
        },
        reason => {
          if (readId === lastRead) fail(reason);
        },
      );
    };
    read();
    window.addEventListener(ticketChanged, read);
    return () => {
      lastRead++;
      window.removeEventListener(ticketChanged, read);
    };
  }, [index, scope, offset, fail]);
  if (!page?.total && !error) return null;
  return (
    <section className="order-receipts" aria-label={t("手工委托回执")}>
      <strong>{t("手工委托回执")}</strong>
      <ActionError error={error} namespace="asterion.terminal.trading" />
      {page?.rows.map(ticket => (
        <TicketReceipt key={ticket.id} ticket={ticket} connection={connection} />
      ))}
      <HistoryPages
        label="手工委托回执"
        offset={offset}
        total={page?.total ?? 0}
        size={5}
        change={setOffset}
      />
    </section>
  );
}

export function InstanceOrderReceipts({
  accountId,
  connection,
  instance,
  showEmpty = false,
}: {
  accountId: string;
  connection: string;
  instance: string;
  showEmpty?: boolean;
}) {
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<OrderReceipts>();
  const [refresh, setRefresh] = useState(0);
  const [failed, setFailed] = useState(false);
  useSequentialPoll(
    async isActive => {
      try {
        const result = await tradingCall(connection, {
          case: "getOrderReceipts",
          value: {
            accountId,
            selection: { case: "strategyInstance", value: instance },
            offset,
            limit: 10,
          },
        });
        if (isActive()) {
          setPage(result);
          setFailed(false);
        }
        return result.outstanding > 0;
      } catch {
        if (isActive()) setFailed(true);
        return true;
      }
    },
    3000,
    true,
    [accountId, connection, instance, offset, refresh],
  );
  if (page?.total === 0 && !failed) return showEmpty ? <p>{t("该实例没有委托记录")}</p> : null;
  return (
    <section className="order-receipts" aria-label={t("实例委托与撤单回执")}>
      <strong>
        {t("实例委托与撤单回执")} · {instance}
      </strong>
      {failed ? (
        <p role="alert">{t("回执读取失败，柜台状态待核对")}</p>
      ) : !page ? (
        <p role="status">{t("正在核对实例委托")}</p>
      ) : null}
      {page && <p role="status">{t("待核对挂单 {count} 笔", { count: page.outstanding })}</p>}
      {page?.receipts.map(row => (
        <div className="order-receipt" key={row.reference?.orderId}>
          <strong>{row.instrument?.symbol}</strong> · <code>{row.reference?.orderId}</code>
          <div>
            <ReceiptStatus row={row} />
            {row.brokerKey && ` · ${row.tradingDay} · ${row.brokerKey}`}
          </div>
        </div>
      ))}
      <HistoryPages
        label="实例委托与撤单回执"
        offset={offset}
        total={page?.total ?? 0}
        size={10}
        change={setOffset}
      />
      <button type="button" onClick={() => setRefresh(value => value + 1)}>
        {t("核对回执")}
      </button>
    </section>
  );
}

export function PastInstanceReceipts({
  accountId,
  connection,
  latest,
}: {
  accountId: string;
  connection: string;
  latest: string;
}) {
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<StrategyRunSummary[]>();
  const [selected, setSelected] = useState("");
  const { error, attempt } = useActionError();
  useEffect(() => {
    if (!open) return;
    let active = true;
    void attempt(async () => {
      const result = await tradingCall(connection, { case: "listStrategyRuns", value: {} });
      if (active) setRuns(result.runs.filter(run => run.id !== latest && !run.active));
    });
    return () => {
      active = false;
    };
  }, [open, latest, connection, attempt]);
  return (
    <details className="order-receipts" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{t("历史实例回执")}</summary>
      {open && (
        <>
          <ActionError error={error} namespace="asterion.terminal.trading" />
          {runs?.length ? (
            <>
              <select
                aria-label={t("历史实例回执")}
                value={selected}
                onChange={event => setSelected(event.target.value)}
              >
                <option value="">{t("选择策略实例")}</option>
                {runs.map(run => (
                  <option key={run.id} value={run.id}>
                    {run.id} · {run.packageName}
                  </option>
                ))}
              </select>
              {selected && (
                <InstanceOrderReceipts
                  key={selected}
                  accountId={accountId}
                  connection={connection}
                  instance={selected}
                  showEmpty
                />
              )}
            </>
          ) : (
            runs && <p>{t("暂无历史实例")}</p>
          )}
        </>
      )}
    </details>
  );
}
