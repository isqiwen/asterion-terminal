import { tradingCall } from "../../src/bridge/trading";
import type { TradingConnection } from "../../src/bridge/client";
import type { Offset, Side } from "../../src/generated/asterion/common_pb";
import { ReceiptEvidence, type Account } from "../../src/generated/asterion/trading_pb";
import { t } from "./live-shared";

export type ManualTicket = {
  id: string;
  account: string;
  accountId: string;
  destination: string;
  slot: string;
  created: number;
  reviewed?: boolean;
  checkedEvidence?: ReceiptEvidence;
  exchange: string;
  symbol: string;
  side: Side;
  offset: Offset;
  price: string;
  total: bigint;
  step: bigint;
  issued: bigint;
  acknowledged: bigint;
};

export const ticketAccount = (account: Account) =>
  JSON.stringify([
    account.environment,
    account.broker?.brokerId,
    account.broker?.userId,
    account.id,
  ]);

export const ticketDestination = (connection: TradingConnection) =>
  JSON.stringify([connection.fingerprint, connection.instance]);

export const ticketReference = (ticket: ManualTicket, leg: bigint) => ({
  requestId: `R.${ticket.id}.${leg}`,
  orderId: `O.${ticket.id}.${leg}`,
});

export async function readTicketReceipt(
  connection: string,
  accountId: string,
  reference: ReturnType<typeof ticketReference>,
) {
  const page = await tradingCall(connection, {
    case: "getOrderReceipts",
    value: { accountId, selection: { case: "leg", value: reference } },
  });
  const row = page.receipts[0];
  if (
    row?.reference?.orderId !== reference.orderId ||
    row.reference.requestId !== reference.requestId
  )
    throw new Error(t("回执身份不匹配"));
  return row;
}

export function ticketLots(ticket: ManualTicket, legs: bigint) {
  const quantity = legs * ticket.step;
  return quantity > ticket.total ? ticket.total : quantity;
}

export const activeTickets = new Set<string>();
export const ticketChanged = "asterion-ticket-receipts";

async function database() {
  return new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open("asterion-manual-tickets", 1);
    open.onupgradeneeded = () => {
      const store = open.result.createObjectStore("tickets", { keyPath: "id" });
      store.createIndex("account", ["account", "open", "created"]);
      store.createIndex("destination", ["destination", "open", "created"]);
      store.createIndex("activeSlot", "activeSlot", { unique: true });
    };
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
}

export async function listTickets(
  indexName: "account" | "destination",
  scope: string,
  offset: number,
  limit: number,
) {
  const db = await database();
  try {
    return await new Promise<{ rows: ManualTicket[]; total: number }>((resolve, reject) => {
      const tx = db.transaction("tickets");
      const index = tx.objectStore("tickets").index(indexName);
      const range = IDBKeyRange.bound([scope, 0, 0], [scope, 1, Number.MAX_SAFE_INTEGER]);
      const count = index.count(range);
      const cursor = index.openCursor(range, "prev");
      const rows: ManualTicket[] = [];
      let skip = offset;
      cursor.onsuccess = () => {
        const next = cursor.result;
        if (!next) return;
        if (skip) {
          next.advance(skip);
          skip = 0;
          return;
        }
        rows.push(next.value);
        if (rows.length < limit) next.continue();
      };
      tx.oncomplete = () => resolve({ rows, total: count.result });
      tx.onabort = () => reject(tx.error);
    });
  } finally {
    db.close();
  }
}

// The transaction commits before the corresponding RPC can leave the desktop.
export async function writeTicket(
  ticket: ManualTicket,
  action: "start" | "progress" | "verify" | "review",
) {
  if (
    action === "verify" &&
    (!ticket.checkedEvidence || ticket.checkedEvidence === ReceiptEvidence.RECORDED)
  )
    return;
  const db = await database();
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction("tickets", "readwrite", { durability: "strict" });
      const store = tx.objectStore("tickets");
      const open =
        action !== "review" &&
        ticket.issued > 0n &&
        ticketLots(ticket, ticket.acknowledged) < ticket.total;
      const record = {
        ...ticket,
        reviewed: action === "review" || ticket.issued === 0n,
        open: Number(open),
        activeSlot: open ? ticket.slot : undefined,
      };
      if (action === "start") store.add(record);
      else {
        const read = store.get(ticket.id);
        read.onsuccess = () => {
          const previous = read.result as
            (ManualTicket & { open: number; activeSlot?: string }) | undefined;
          if (!previous) tx.abort();
          else if (action === "verify") {
            if (previous.issued === ticket.issued && previous.acknowledged < previous.issued) {
              const updated = { ...previous, checkedEvidence: ticket.checkedEvidence };
              if (ticket.checkedEvidence === ReceiptEvidence.NOT_SENT)
                store.put({ ...updated, reviewed: true, open: 0, activeSlot: undefined });
              else store.put(updated);
            }
          } else if (previous.reviewed) tx.abort();
          else if (action === "review")
            store.put({ ...previous, reviewed: true, open: 0, activeSlot: undefined });
          else store.put(record);
        };
      }
      tx.oncomplete = () => resolve();
      tx.onabort = () =>
        reject(
          tx.error?.name === "ConstraintError"
            ? new Error(t("请先核对该合约同方向、同开平的上一批委托"))
            : (tx.error ?? new Error(t("委托批次已改变，请重新核对"))),
        );
    });
  } finally {
    db.close();
    window.dispatchEvent(new Event(ticketChanged));
  }
}
