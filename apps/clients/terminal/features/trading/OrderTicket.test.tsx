import { create } from "@bufbuild/protobuf";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
import { WorkspaceActiveContext } from "../../src/host/polling";
import { ManualReceipts } from "./OrderReceipts";
import { listTickets, writeTicket, type ManualTicket } from "./manual-ticket";
import { OrderTicket } from "./OrderTicket";
import { feature } from "./feature";
import { registerTerminalFeatures } from "../../src/host/feature-registry";
import { AccountSchema, CostsState, OrderState } from "../../src/generated/asterion/trading_pb";
import type { TradingCall } from "../../src/bridge/trading";
import { useMarket } from "../../src/host/market";
import { BoardSchema, FeedState, Subscription } from "../../src/generated/asterion/market_pb";
import { Offset, Side } from "../../src/generated/asterion/common_pb";

vi.mock("../../src/host/market", () => {
  const mockedUseMarket = vi.fn();
  return {
    useMarket: mockedUseMarket,
    useMarketCatalog: () => mockedUseMarket()?.board.catalog,
  };
});
beforeEach(() => vi.mocked(useMarket).mockReturnValue(null));

registerTerminalFeatures([feature]);

test("disconnected or aged quotes cannot fill prices while manual limit orders remain available", async () => {
  vi.useFakeTimers();
  const now = Date.now();
  const market = {
    board: create(BoardSchema, {
      feed: { state: FeedState.CONNECTED },
      rows: [
        {
          instrument: { exchange: "SHFE", symbol: "rb2701" },
          subscription: Subscription.ACTIVE,
          quote: {
            last: { text: "3000" },
            exchangeMs: BigInt(now),
            receivedMs: BigInt(now),
            bids: [{ price: { text: "2999" } }],
            asks: [{ price: { text: "3001" } }],
          },
        },
      ],
    }),
    online: true,
    ticks: new Map(),
    generation: 1,
    interrupted: false,
    lastReceivedMs: now,
  };
  vi.mocked(useMarket).mockImplementation(() => market);
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [{ instrument: { exchange: "SHFE", symbol: "rb2701" } }],
        limits: { maxOrderLots: { text: "5" } },
      },
    },
  });
  const run = vi.fn(async () => true);
  const props = {
    record,
    snapshot: null,
    busy: false,
    accountName: "sim",
    confirm: false,
    run,
    onSent: () => {},
  };
  const page = render(<OrderTicket {...props} />);
  const price = screen.getByRole("textbox", { name: "限价" }) as HTMLInputElement;
  const bid = () => screen.getByRole("button", { name: /买1/ }) as HTMLButtonElement;
  fireEvent.click(bid());
  expect(price.value).toBe("2999");
  market.online = false;
  page.rerender(<OrderTicket {...props} />);
  expect(bid().disabled).toBe(true);
  expect(screen.getByRole("status").textContent).toContain("报价已过期");
  market.online = true;
  page.rerender(<OrderTicket {...props} />);
  expect(bid().disabled).toBe(false);
  await act(() => vi.advanceTimersByTimeAsync(31000));
  expect(bid().disabled).toBe(true);
  page.rerender(
    <OrderTicket
      {...props}
      preset={{ contract: "SHFE.rb2701", offset: "close_today", quantity: "1", side: Side.SELL }}
    />,
  );
  expect(price.value).toBe("");
  fireEvent.click(bid());
  expect(price.value).toBe("");
  fireEvent.change(price, { target: { value: "2998" } });
  vi.useRealTimers();
  fireEvent.click(screen.getByRole("button", { name: /卖出/ }));
  await waitFor(() => expect(run).toHaveBeenCalledOnce());
});

test("the contract selected from Market is the contract sent by the ticket", async () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: ["au2612", "rb2701"].map(symbol => ({
          instrument: { exchange: "SHFE", symbol },
          priceTick: { text: "1" },
        })),
        limits: { maxOrderLots: { text: "5" } },
      },
    },
  });
  const operations: TradingCall[] = [];
  const run = vi.fn(async (operation: TradingCall | (() => TradingCall)) => {
    operations.push(typeof operation === "function" ? operation() : operation);
    return true;
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={run}
      onSent={() => {}}
      initialContract="SHFE.rb2701"
    />,
  );
  fireEvent.change(screen.getByRole("textbox", { name: "限价" }), { target: { value: "3000" } });
  fireEvent.click(screen.getByRole("button", { name: /买入/ }));
  await waitFor(() => expect(operations).toHaveLength(1));
  const sent = operations[0];
  expect(
    sent.case === "sendCommand" &&
      sent.value.action?.case === "submitOrder" &&
      sent.value.action.value.instrument?.symbol,
  ).toBe("rb2701");
});

test("an unavailable requested contract is not replaced by the first allowed one", () => {
  const run = vi.fn();
  const record = create(AccountSchema, {
    session: {
      policy: {
        contracts: [{ instrument: { exchange: "SHFE", symbol: "au2612" } }],
      },
    },
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={run}
      onSent={() => {}}
      initialContract="SHFE.rb2701"
    />,
  );
  const contract = screen.getByRole("combobox", { name: "委托合约" }) as HTMLSelectElement;
  expect(contract.value).toBe("");
  expect(screen.getByRole("alert").textContent).toContain(
    "合约 SHFE.rb2701 不在此账户的可交易合约中",
  );
  fireEvent.change(screen.getByRole("textbox", { name: "限价" }), { target: { value: "3000" } });
  const buy = screen.getByRole("button", { name: /买入/ }) as HTMLButtonElement;
  expect(buy.disabled).toBe(true);
  fireEvent.click(buy);
  expect(run).not.toHaveBeenCalled();
});

test("a large close previews its exact quantity without expanding all legs", () => {
  const record = create(AccountSchema, {
    session: {
      policy: {
        contracts: [{ instrument: { exchange: "DCE", symbol: "m2701" } }],
        limits: { maxOrderLots: { text: "5" } },
      },
    },
  });
  const run = vi.fn();
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={true}
      run={run}
      onSent={() => {}}
    />,
  );
  fireEvent.click(
    within(screen.getByRole("group", { name: "开平仓" })).getByRole("button", { name: "平今" }),
  );
  fireEvent.change(screen.getByRole("textbox", { name: "委托手数" }), {
    target: { value: "999999999999999999" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "限价" }), { target: { value: "3000" } });
  fireEvent.click(screen.getByRole("button", { name: /卖出/ }));
  expect(screen.getByRole("alertdialog").textContent).toContain(
    "999999999999999999 手（拆分为 200000000000000000 笔）",
  );
  fireEvent.click(screen.getByRole("button", { name: "取消" }));
  expect(run).not.toHaveBeenCalled();
});

test("the ticket shows how many lots may open and how many each position may close", () => {
  const m = { exchange: "DCE", symbol: "m2701" };
  const record = create(AccountSchema, {
    session: {
      policy: {
        contracts: [{ instrument: m }],
        limits: {
          maxOrderLots: { text: "5" },
          maxContractLots: { text: "6" },
          maxGrossLots: { text: "10" },
          maxWorkingOrders: 3,
        },
      },
      positions: [{ instrument: m, side: Side.BUY, todayLots: { text: "2" } }],
      workingOrders: [
        {
          id: "closing",
          instrument: m,
          side: Side.SELL,
          offset: Offset.CLOSE_TODAY,
          state: OrderState.ACCEPTED,
          lots: { text: "1" },
        },
      ],
    },
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={vi.fn()}
      onSent={() => {}}
    />,
  );
  // The contract limit leaves 4 of 6; a working close of today's lots takes one long lot.
  expect(screen.getByLabelText("可开与可平手数").textContent).toBe("可开 4 · 可平多 1 · 可平空 0");
});

test("a contract chosen beside the ticket moves it, clears the price and names it on the buttons", () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [
          { instrument: { exchange: "SHFE", symbol: "rb2610" } },
          { instrument: { exchange: "DCE", symbol: "i2701" } },
        ],
        limits: { maxOrderLots: { text: "5" } },
      },
    },
  });
  const run = vi.fn(async () => true);
  const onContract = vi.fn();
  const props = {
    record,
    snapshot: null,
    busy: false,
    accountName: "sim",
    confirm: false,
    run,
    onSent: () => {},
    onContract,
  };
  const page = render(<OrderTicket {...props} initialContract="SHFE.rb2610" />);
  const price = screen.getByRole("textbox", { name: "限价" }) as HTMLInputElement;
  fireEvent.change(price, { target: { value: "3500" } });
  expect(screen.getByRole("button", { name: "买入 rb2610 · sim" })).toBeTruthy();

  page.rerender(<OrderTicket {...props} initialContract="DCE.i2701" />);
  expect(price.value).toBe("");
  expect(screen.getByRole("button", { name: "买入 i2701 · sim" })).toBeTruthy();
  expect(onContract).toHaveBeenLastCalledWith("DCE.i2701");

  // A contract the account may not trade leaves nothing to send.
  page.rerender(<OrderTicket {...props} initialContract="CZCE.MA701" />);
  fireEvent.change(price, { target: { value: "2400" } });
  fireEvent.click(screen.getByRole("button", { name: "买入 sim" }));
  expect(run).not.toHaveBeenCalled();
});

test("a split order still going out keeps its remaining lots off another contract", async () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [
          { instrument: { exchange: "SHFE", symbol: "rb2610" } },
          { instrument: { exchange: "DCE", symbol: "i2701" } },
        ],
        limits: { maxOrderLots: { text: "2" } },
      },
    },
  });
  let release = (_: boolean) => {};
  const run = vi
    .fn()
    .mockImplementationOnce(() => new Promise<boolean>(done => (release = done)))
    .mockResolvedValue(false);
  const preset = {
    contract: "SHFE.rb2610",
    offset: "close" as const,
    quantity: "3",
    side: Side.SELL,
  };
  const props = {
    record,
    snapshot: null,
    busy: false,
    accountName: "sim",
    confirm: false,
    run,
    onSent: () => {},
    preset,
  };
  const page = render(<OrderTicket {...props} initialContract="SHFE.rb2610" />);
  fireEvent.change(screen.getByRole("textbox", { name: "限价" }), { target: { value: "3500" } });
  fireEvent.click(screen.getByRole("button", { name: "卖出 rb2610 · sim" }));
  await waitFor(() => expect(run).toHaveBeenCalledOnce());
  page.rerender(<OrderTicket {...props} initialContract="DCE.i2701" />);
  await act(async () => release(true));
  await waitFor(() => expect(run).toHaveBeenCalledTimes(2));
  expect((screen.getByRole("textbox", { name: "委托手数" }) as HTMLInputElement).value).toBe("3");
});

test("tick steppers adjust limit price by exact priceTick and quick lots update quantity without submitting", () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [
          {
            instrument: { exchange: "SHFE", symbol: "au2612" },
            priceTick: { text: "0.02" },
          },
        ],
        limits: { maxOrderLots: { text: "10" } },
      },
    },
  });
  const run = vi.fn();
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={run}
      onSent={() => {}}
    />,
  );
  const price = screen.getByRole("textbox", { name: "限价" }) as HTMLInputElement;
  const qty = screen.getByRole("textbox", { name: "委托手数" }) as HTMLInputElement;
  fireEvent.change(price, { target: { value: "612.1" } });
  fireEvent.click(screen.getByRole("button", { name: "加一跳" }));
  expect(price.value).toBe("612.12");
  fireEvent.click(screen.getByRole("button", { name: "减一跳" }));
  expect(price.value).toBe("612.1");
  fireEvent.click(screen.getByRole("button", { name: "5" }));
  expect(qty.value).toBe("5");
  expect(run).not.toHaveBeenCalled();
});

test("quick price chips fill limit prices and the ticket estimates notional and margin", () => {
  const now = Date.now();
  vi.mocked(useMarket).mockReturnValue({
    board: create(BoardSchema, {
      feed: { state: FeedState.CONNECTED },
      rows: [
        {
          instrument: { exchange: "SHFE", symbol: "rb2701" },
          subscription: Subscription.ACTIVE,
          quote: {
            last: { text: "3500" },
            upperLimit: { text: "3710" },
            lowerLimit: { text: "3290" },
            exchangeMs: BigInt(now),
            receivedMs: BigInt(now),
            bids: [{ price: { text: "3499" } }],
            asks: [{ price: { text: "3501" } }],
          },
        },
      ],
    }),
    online: true,
    ticks: new Map(),
    generation: 1,
    interrupted: false,
    lastReceivedMs: now,
  });
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [
          {
            instrument: { exchange: "SHFE", symbol: "rb2701" },
            priceTick: { text: "1" },
            multiplier: { text: "10" },
          },
        ],
        limits: { maxOrderLots: { text: "5" } },
      },
      costs: [
        {
          instrument: { exchange: "SHFE", symbol: "rb2701" },
          state: CostsState.READY,
          costs: { marginPerLot: { text: "0" }, marginRate: { text: "0.1" } },
        },
      ],
    },
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={vi.fn()}
      onSent={() => {}}
    />,
  );
  expect(screen.getByText("价差 2 跳")).toBeTruthy();
  const price = screen.getByRole("textbox", { name: "限价" }) as HTMLInputElement;
  fireEvent.click(screen.getByRole("button", { name: "涨停" }));
  expect(price.value).toBe("3710");
  expect(screen.getByLabelText("预估敞口").textContent).toContain("名义 37,100.00");
  expect(screen.getByLabelText("预估敞口").textContent).toContain("预估保证金 3,710.00");
  fireEvent.click(screen.getByRole("button", { name: "跌停" }));
  expect(price.value).toBe("3290");
});

test("future-dated broker quotes report ahead-of-clock time rather than stale and default fallback uses onDefaultContract", () => {
  const now = Date.now();
  vi.mocked(useMarket).mockReturnValue({
    board: create(BoardSchema, {
      feed: { state: FeedState.CONNECTED },
      rows: [
        {
          instrument: { exchange: "CFFEX", symbol: "IC2612" },
          subscription: Subscription.ACTIVE,
          quote: {
            last: { text: "5730.6" },
            exchangeMs: BigInt(now + 360_000),
            receivedMs: BigInt(now),
            bids: [{ price: { text: "5730.4" } }],
            asks: [{ price: { text: "5731.2" } }],
          },
        },
      ],
    }),
    online: true,
    ticks: new Map(),
    generation: 1,
    interrupted: false,
    lastReceivedMs: now,
  });
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [{ instrument: { exchange: "CFFEX", symbol: "IC2612" } }],
        limits: { maxOrderLots: { text: "5" } },
      },
    },
  });
  const onContract = vi.fn();
  const onDefaultContract = vi.fn();
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={vi.fn()}
      onSent={() => {}}
      onContract={onContract}
      onDefaultContract={onDefaultContract}
    />,
  );
  expect(onContract).not.toHaveBeenCalled();
  expect(onDefaultContract).toHaveBeenCalledWith("CFFEX.IC2612");
  expect(screen.getByRole("status").textContent).toContain("来源时间超前");
  expect((screen.getByRole("button", { name: /买1/ }) as HTMLButtonElement).disabled).toBe(true);
});

test("all-closable shortcut uses the selected SHFE close_today or close_yesterday bucket instead of total lots", () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [
          { instrument: { exchange: "SHFE", symbol: "rb2610" }, priceTick: { text: "1" } },
        ],
        limits: { maxOrderLots: { text: "10" }, maxContractLots: { text: "10" } },
      },
      positions: [
        {
          instrument: { exchange: "SHFE", symbol: "rb2610" },
          side: Side.BUY,
          todayLots: { text: "2" },
          yesterdayLots: { text: "3" },
        },
      ],
    },
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={vi.fn()}
      onSent={() => {}}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "平今" }));
  expect(screen.getByLabelText("可开与可平手数").textContent).toContain("可平多 2 (今 2 / 昨 3)");
  fireEvent.click(screen.getByRole("button", { name: "全部可平" }));
  expect((screen.getByLabelText("委托手数") as HTMLInputElement).value).toBe("2");

  fireEvent.click(screen.getByRole("button", { name: "平昨" }));
  expect(screen.getByLabelText("可开与可平手数").textContent).toContain("可平多 3 (今 2 / 昨 3)");
  fireEvent.click(screen.getByRole("button", { name: "全部可平" }));
  expect((screen.getByLabelText("委托手数") as HTMLInputElement).value).toBe("3");
});

test("leaving a split close ends dispatch after the in-flight leg and preserves the unsent balance", async () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: {
      policyRevision: "p1",
      policy: {
        contracts: [{ instrument: { exchange: "DCE", symbol: "i2701" } }],
        limits: { maxOrderLots: { text: "2" } },
      },
    },
  });
  let release!: (ok: boolean) => void;
  const run = vi.fn(
    () =>
      new Promise<boolean>(done => {
        release = done;
      }),
  );
  const props = {
    record,
    snapshot: null,
    busy: false,
    accountName: "sim",
    confirm: false,
    run,
    onSent: vi.fn(),
    preset: { contract: "DCE.i2701", offset: "close" as const, quantity: "5", side: Side.SELL },
  };
  const first = render(
    <WorkspaceActiveContext.Provider value={true}>
      <OrderTicket {...props} />
    </WorkspaceActiveContext.Provider>,
  );
  fireEvent.change(screen.getByLabelText("限价"), { target: { value: "700" } });
  fireEvent.click(screen.getByRole("button", { name: /卖出 i2701/ }));
  await waitFor(() => expect(run).toHaveBeenCalledOnce());
  first.rerender(
    <WorkspaceActiveContext.Provider value={false}>
      <OrderTicket {...props} />
      <ManualReceipts connection="sim" record={record} />
    </WorkspaceActiveContext.Provider>,
  );
  await act(async () => release(true));
  const interrupted = await screen.findByRole("region", { name: "手工委托回执" });
  await within(interrupted).findByRole("checkbox");
  expect(interrupted.textContent).toContain("已回执 2 手 · 待核对 0 手 · 未发送 3 手");
  first.unmount();
  render(
    <>
      <ManualReceipts connection="sim" record={record} />
      <OrderTicket {...props} />
    </>,
  );
  const ledger = await screen.findByRole("region", { name: "手工委托回执" });
  await waitFor(() =>
    expect(ledger.textContent).toContain("已回执 2 手 · 待核对 0 手 · 未发送 3 手"),
  );
  fireEvent.change(screen.getByLabelText("限价"), { target: { value: "700" } });
  fireEvent.click(screen.getByRole("button", { name: /卖出 i2701/ }));
  await screen.findByText("请先核对该合约同方向、同开平的上一批委托");
  expect(run).toHaveBeenCalledOnce();
  expect(props.onSent).not.toHaveBeenCalled();
  fireEvent.click(within(ledger).getByRole("checkbox"));
  fireEvent.click(within(ledger).getByRole("button", { name: "结束本批" }));
  await waitFor(() => expect(within(ledger).queryByRole("checkbox")).toBeNull());
  expect(run).toHaveBeenCalledOnce();
});

test("a failed local receipt write keeps the manual order off the wire", async () => {
  const record = create(AccountSchema, {
    id: "sim",
    session: { policy: { contracts: [{ instrument: { exchange: "SHFE", symbol: "rb2610" } }] } },
  });
  const run = vi.fn();
  vi.spyOn(indexedDB, "open").mockImplementation(() => {
    throw new Error("receipt storage unavailable");
  });
  render(
    <OrderTicket
      record={record}
      snapshot={null}
      busy={false}
      accountName="sim"
      confirm={false}
      run={run}
      onSent={vi.fn()}
    />,
  );
  fireEvent.change(screen.getByLabelText("限价"), { target: { value: "3500" } });
  fireEvent.click(screen.getByRole("button", { name: /买入 rb2610/ }));
  expect((await screen.findByRole("alert")).textContent).toContain("receipt storage unavailable");
  expect(run).not.toHaveBeenCalled();
});

test("aborting leg 1 before any RPC leaves the manual slot unlocked", async () => {
  const ticket: ManualTicket = {
    id: "zero-issued-ticket",
    account: "sim",
    accountId: "sim",
    destination: "sim",
    slot: JSON.stringify(["sim", "SHFE.rb2610", Side.BUY, Offset.OPEN]),
    created: Date.now(),
    exchange: "SHFE",
    symbol: "rb2610",
    side: Side.BUY,
    offset: Offset.OPEN,
    price: "3500",
    total: 5n,
    step: 2n,
    issued: 1n,
    acknowledged: 0n,
  };
  await writeTicket(ticket, "start");
  expect((await listTickets("account", "sim", 0, 10)).rows[0]?.reviewed).toBe(false);
  // Simulates tab switch/policy refresh during initial IndexedDB write before leg 1 is sent.
  ticket.issued = 0n;
  await writeTicket(ticket, "progress");
  expect((await listTickets("account", "sim", 0, 10)).rows[0]?.reviewed).toBe(true);
  // A subsequent ticket on the same slot can start immediately without a ConstraintError.
  await writeTicket({ ...ticket, id: "second-ticket", issued: 1n }, "start");
  expect((await listTickets("account", "sim", 0, 10)).total).toBe(2);
});
