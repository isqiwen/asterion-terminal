import { create } from "@bufbuild/protobuf";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { tradingCall } from "../../src/bridge/trading";
import { Offset, Side } from "../../src/generated/asterion/common_pb";
import {
  CancelDispatch,
  OrderReceiptsSchema,
  OrderState,
  ReceiptEvidence,
  StrategyRunsSchema,
} from "../../src/generated/asterion/trading_pb";
import { registerTerminalFeatures } from "../../src/host/feature-registry";
import { feature } from "./feature";
import { InstanceOrderReceipts, ManualReceipts, PastInstanceReceipts } from "./OrderReceipts";
import { ticketReference, writeTicket } from "./manual-ticket";

registerTerminalFeatures([feature]);

vi.mock("../../src/bridge/trading", () => ({ tradingCall: vi.fn(), tradingRequest: vi.fn() }));

test("a disconnected broker keeps a previously confirmed leg in the batch total", async () => {
  const ticket = {
    id: "batch",
    account: "account",
    accountId: "record",
    destination: "pin",
    slot: "close",
    created: 1,
    exchange: "SHFE",
    symbol: "rb2610",
    side: Side.SELL,
    offset: Offset.CLOSE_TODAY,
    price: "3500",
    total: 2n,
    step: 1n,
    issued: 1n,
    acknowledged: 0n,
  };
  await writeTicket(ticket, "start");
  const reference = ticketReference(ticket, 1n);
  vi.mocked(tradingCall)
    .mockReset()
    .mockResolvedValueOnce(
      create(OrderReceiptsSchema, {
        receipts: [{ reference, evidence: ReceiptEvidence.BROKER, state: OrderState.ACCEPTED }],
      }),
    )
    .mockResolvedValueOnce(
      create(OrderReceiptsSchema, {
        receipts: [{ reference, evidence: ReceiptEvidence.RECORDED }],
      }),
    );
  render(<ManualReceipts connection="account" destination="pin" />);
  const check = await screen.findByRole("button", { name: "核对回执" });
  fireEvent.click(check);
  const summary = /已回执 1 手 · 待核对 0 手 · 未发送 1 手/;
  await screen.findByText(summary);
  await waitFor(() => expect((check as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(check);
  await screen.findByText("已记账，委托状态待柜台确认");
  await waitFor(() => expect((check as HTMLButtonElement).disabled).toBe(false));
  expect(screen.getByText(summary)).toBeTruthy();
});

test("a stopped instance shows a still-working broker rejection until the terminal order is confirmed", async () => {
  const order = {
    reference: { orderId: "resting" },
    instrument: { exchange: "SHFE", symbol: "rb2610" },
    brokerKey: "1.2.3",
    tradingDay: "2026-08-24",
    lots: { text: "3" },
    filledLots: { text: "1" },
    evidence: ReceiptEvidence.BROKER,
    cancel: CancelDispatch.ACKNOWLEDGED,
    lastBrokerCancelError: 26,
  };
  vi.mocked(tradingCall)
    .mockResolvedValueOnce(
      create(OrderReceiptsSchema, {
        total: 1,
        outstanding: 1,
        receipts: [{ ...order, state: OrderState.PARTIALLY_FILLED }],
      }),
    )
    .mockResolvedValueOnce(
      create(OrderReceiptsSchema, {
        total: 1,
        outstanding: 0,
        receipts: [{ ...order, state: OrderState.CANCELLED }],
      }),
    );
  render(<InstanceOrderReceipts connection="connection" accountId="account" instance="stopped" />);
  const panel = screen.getByRole("region", { name: "实例委托与撤单回执" });
  await waitFor(() => expect(panel.textContent).toContain("上次柜台拒撤 26"));
  for (const value of [
    "待核对挂单 1 笔",
    "resting",
    "1.2.3",
    "2026-08-24",
    "部分成交",
    "成交 1/3 手",
  ])
    expect(panel.textContent).toContain(value);
  fireEvent.click(screen.getByRole("button", { name: "核对回执" }));
  await waitFor(() => expect(panel.textContent).toContain("已撤单"));
  expect(panel.textContent).toContain("待核对挂单 0 笔");
  expect(
    vi.mocked(tradingCall).mock.calls.every(([, query]) => query.case === "getOrderReceipts"),
  ).toBe(true);
});

test("reopening an older instance looks up its original orders on the selected account", async () => {
  vi.mocked(tradingCall)
    .mockReset()
    .mockResolvedValueOnce(
      create(StrategyRunsSchema, {
        runs: [
          { id: "old", packageName: "cta" },
          { id: "new", active: true },
        ],
      }),
    )
    .mockResolvedValueOnce(
      create(OrderReceiptsSchema, {
        total: 1,
        outstanding: 1,
        receipts: [
          {
            reference: { orderId: "old.resting" },
            evidence: ReceiptEvidence.RECORDED,
          },
        ],
      }),
    );
  render(<PastInstanceReceipts accountId="original" connection="pin" latest="new" />);
  fireEvent.click(screen.getByText("历史实例回执"));
  const option = await screen.findByRole("option", { name: "old · cta" });
  fireEvent.change(option.parentElement!, { target: { value: "old" } });
  expect(await screen.findByText("old.resting")).toBeTruthy();
  expect(vi.mocked(tradingCall).mock.calls.at(-1)).toEqual([
    "pin",
    {
      case: "getOrderReceipts",
      value: {
        accountId: "original",
        selection: { case: "strategyInstance", value: "old" },
        offset: 0,
        limit: 10,
      },
    },
  ]);
});
