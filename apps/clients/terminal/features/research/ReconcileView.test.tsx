import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { beforeEach, expect, test, vi } from "vitest";
import type { TradingConnection } from "../../src/bridge/client";
import { lab } from "../../src/bridge/lab";
import { tradingCall } from "../../src/bridge/trading";
import { Offset, Period, Side } from "../../src/generated/asterion/common_pb";
import { ReconcileResultSchema } from "../../src/generated/asterion/lab_pb";
import { BarSchema, InstanceSchema } from "../../src/generated/asterion/strategy_pb";
import {
  DaySchema,
  RecordedBarsSchema,
  StrategiesSchema,
  StrategyRunSchema,
  StrategyRunsSchema,
} from "../../src/generated/asterion/trading_pb";
import { ReconcileView } from "./ReconcileView";
import { readConditions } from "./research-lab";
import { registerTerminalFeatures } from "../../src/host/feature-registry";
import { feature } from "./feature";

vi.mock("../../src/bridge/lab", () => ({ lab: vi.fn() }));
vi.mock("../../src/bridge/trading", () => ({ tradingCall: vi.fn() }));
registerTerminalFeatures([feature]);

beforeEach(() => {
  localStorage.clear();
  vi.mocked(lab).mockReset();
  vi.mocked(tradingCall).mockReset();
});

const account: TradingConnection = {
  id: "acct-sim",
  instance: "SimNow-1",
  host: "127.0.0.1",
  port: 7443,
  fingerprint: "fp",
  revision: "1",
};

test("reconciles paginated live records, renders diffs, and applies slippage to backtest conditions", async () => {
  const inst = { exchange: "SHFE", symbol: "rb2605" };
  const configuration = create(InstanceSchema, {
    id: "inst-1",
    packageName: "ma_cross.MaCross",
    packageVersion: "20260101-000000",
    period: Period.DAY,
    instruments: [inst],
    warmup: { datasetVersion: "a".repeat(64), sha256: "b".repeat(64) },
  });
  const bar = create(BarSchema, {
    instrument: inst,
    tradingDay: "2026-01-05",
    endMs: 1767596400000n,
    open: { text: "3500" },
    high: { text: "3520" },
    low: { text: "3490" },
    close: { text: "3510" },
    volume: 100n,
  });
  const recordedBars = Array.from({ length: 501 }, (_, index) =>
    create(BarSchema, { ...bar, endMs: bar.endMs + BigInt(index) * 60000n }),
  );
  const steps = Array.from({ length: 10_001 }, (_, index) => {
    const sequence = BigInt(index + 1);
    return {
      input: { sequence, bars: [{ ...bar, endMs: bar.endMs + BigInt(index) * 60000n }] },
      decision: { sequence, ready: true },
    };
  });
  const accountBars = [
    create(BarSchema, { ...bar, endMs: bar.endMs - 60000n }),
    ...recordedBars,
    create(BarSchema, { ...bar, endMs: bar.endMs + BigInt(steps.length) * 60000n }),
  ];
  const trades = Array.from({ length: 201 }, (_, index) => ({
    id: `trd-${index}`,
    orderId: `ord-${index}`,
    strategyInstance: configuration.id,
    instrument: inst,
    side: Side.BUY,
    offset: Offset.OPEN,
    lots: { text: "2" },
    price: { text: "3512" },
    tradingDay: "2026-01-05",
  }));
  trades.push({ ...trades[0]!, id: "manual", strategyInstance: "" });
  trades.push({ ...trades[0]!, id: "other", strategyInstance: "inst-2" });

  vi.mocked(tradingCall).mockImplementation(async (_account, op) => {
    switch (op.case) {
      case "getStrategies":
        return create(StrategiesSchema, {
          packages: [
            {
              name: "ma_cross.MaCross",
              version: "20260101-000000",
              research: { runId: "bt-1", datasetVersion: "a".repeat(64) },
            },
          ],
          instance: { instance: configuration, completedSteps: 1n },
        }) as never;
      case "listStrategyRuns":
        return create(StrategyRunsSchema, {
          runs: [
            {
              id: "inst-1",
              packageName: "ma_cross.MaCross",
              packageVersion: "20260101-000000",
              period: Period.DAY,
              steps: BigInt(steps.length),
              firstDay: "2026-01-05",
              lastDay: "2026-01-05",
              active: true,
            },
            {
              id: "absent",
              packageName: "ma_cross.MaCross",
              packageVersion: "20251231-000000",
              period: Period.DAY,
              steps: 12n,
              firstDay: "2026-01-02",
              lastDay: "2026-01-02",
              active: false,
            },
          ],
        }) as never;
      case "getStrategyRun":
        return create(StrategyRunSchema, {
          configuration,
          steps: steps.slice(
            Number(op.value.afterSequence),
            Number(op.value.afterSequence) + op.value.limit!,
          ),
        }) as never;
      case "getRecordedBars":
        if (!op.value.limit || op.value.limit > 500)
          throw new Error("recorded bar pages contain 1 to 500 bars");
        return create(RecordedBarsSchema, {
          bars: accountBars
            .filter(item => item.endMs > (op.value.afterEndMs ?? 0n))
            .slice(0, op.value.limit),
        }) as never;
      case "getDay":
        expect(op.value.settledOnly).toBe(true);
        if (!op.value.limit || op.value.limit > 200)
          throw new Error("trade pages contain 1 to 200 records");
        if (op.value.tradingDay === "2026-01-04") {
          return create(DaySchema, { total: 1 }) as never;
        }
        if (op.value.tradingDay === "2026-01-02") {
          return create(DaySchema, {
            tradingDays: ["2026-01-02", "2026-01-04", "2026-01-05"],
            total: 0,
            close: {
              tradingDay: "2026-01-02",
              funds: { preBalance: { text: "500000" }, balance: { text: "500000" } },
              positions: [
                {
                  instrument: inst,
                  side: Side.BUY,
                  todayLots: { text: "0" },
                  yesterdayLots: { text: "2" },
                  cost: { text: "70000" },
                },
                {
                  instrument: { exchange: "DCE", symbol: "m2609" },
                  side: Side.SELL,
                  todayLots: { text: "1" },
                  yesterdayLots: { text: "0" },
                  cost: { text: "30000" },
                },
              ],
            },
          }) as never;
        }
        return create(DaySchema, {
          tradingDays: ["2026-01-02", "2026-01-04", "2026-01-05"],
          total: trades.length,
          trades: trades.slice(op.value.offset ?? 0, (op.value.offset ?? 0) + op.value.limit),
          close: {
            tradingDay: "2026-01-05",
            funds: {
              preBalance: { text: "500000" },
              balance: { text: "500180" },
              commission: { text: "12.5" },
              margin: { text: "14040" },
            },
          },
        }) as never;
    }
    return {} as never;
  });

  const report = {
    ok: false,
    metadata: {
      instance_id: "inst-1",
      run_id: "bt-1",
      package: "ma_cross.MaCross/20260101-000000",
      dataset_version: "a".repeat(64),
      period: "day",
      symbols: ["SHFE/rb/2026-05"],
      slippage_ticks: 0,
      initial_equity: "500000",
      initial_positions: 1,
      window_begin_day: "2026-01-05",
      window_end_day: "2026-01-05",
      fill_window_begin: "2026-01-05",
    },
    summary: {
      bars: {
        matched: 1,
        missing_in_live: 0,
        extra_in_live: 0,
        mismatched: 0,
        max_close_diff: "0",
        max_volume_diff: "0",
        ok: true,
      },
      recorded_bars: {
        matched: 1,
        missing_in_live: 0,
        extra_in_live: 0,
        mismatched: 0,
        max_close_diff: "0",
        max_volume_diff: "0",
        ok: true,
      },
      decisions: {
        matched: 1,
        missing_in_live: 0,
        extra_in_live: 0,
        mismatched: 0,
        ok: true,
      },
      fills: {
        live_fill_count: 1,
        backtest_fill_count: 1,
        matched: 0,
        live_only: 0,
        backtest_only: 0,
        mismatched: 1,
        max_price_diff: "2",
        mean_adverse_price: "2",
        slippage_samples: 1,
        mean_slippage_ticks: 1.5,
        median_slippage_ticks: 1.5,
        p90_slippage_ticks: 1.8,
        max_slippage_ticks: 2.0,
        ok: false,
      },
      account: {
        days: 2,
        matched_days: [],
        pending_days: [],
        missing_in_live: ["2026-01-06"],
        missing_in_backtest: [],
        matched: 0,
        mismatched: 1,
        live_commission: "12.5",
        backtest_commission: "10",
        commission_diff: "2.5",
        live_net_pnl: "180",
        backtest_net_pnl: "182.5",
        net_pnl_diff: "-2.5",
        latest_live_margin: "14040",
        latest_backtest_margin: "14040",
        margin_diff: "0",
        latest_live_balance: "500180",
        latest_backtest_balance: "500182.5",
        balance_diff: "-2.5",
        ok: false,
      },
    },
    bar_diffs: [
      {
        kind: "field_mismatch",
        end_ms: Number(bar.endMs),
        trading_day: bar.tradingDay,
        symbol: "SHFE/rb",
        contract: "SHFE/rb/2026-05",
        far_contract: "SHFE/rb/2026-10",
        fields: { far_close: { live: null, backtest: "3550" } },
      },
    ],
    recorded_bar_diffs: [],
    decision_diffs: [],
    fill_diffs: [
      {
        kind: "fill_mismatch",
        trading_day: "2026-01-05",
        contract: "SHFE/rb/2026-05",
        side: "buy",
        offset: "open",
        live_qty: "2",
        backtest_qty: "2",
        live_vwap: "3512",
        backtest_vwap: "3510",
        price_delta: "2",
        adverse_price: "2",
        adverse_ticks: 2.0,
      },
    ],
    account_diffs: [
      {
        trading_day: "2026-01-05",
        live_commission: "12.5",
        backtest_commission: "10",
        commission_delta: "2.5",
        live_margin: "14040",
        backtest_margin: "14040",
        margin_delta: "0",
        live_net_pnl: "180",
        backtest_net_pnl: "182.5",
        net_pnl_delta: "-2.5",
        live_balance: "500180",
        backtest_balance: "500182.5",
        balance_delta: "-2.5",
      },
    ],
  };

  vi.mocked(lab).mockResolvedValue(
    create(ReconcileResultSchema, {
      ok: false,
      report: JSON.stringify(report),
    }) as never,
  );

  const openRun = vi.fn();
  render(
    <ReconcileView
      accounts={[account]}
      repository="/tmp/repo"
      initialAccount="acct-sim"
      autoStart
      back={vi.fn()}
      openRun={openRun}
    />,
  );

  await screen.findByText("发现差异");
  expect(vi.mocked(lab)).toHaveBeenCalledWith(
    expect.objectContaining({
      case: "reconcileLive",
      value: expect.objectContaining({
        runId: "bt-1",
        repository: "/tmp/repo",
        recordedBars,
      }),
    }),
  );
  const reconciliation = vi.mocked(lab).mock.calls[0]?.[0];
  expect(reconciliation?.case).toBe("reconcileLive");
  if (reconciliation?.case === "reconcileLive") {
    expect(reconciliation.value.liveFills).toHaveLength(201);
    expect(reconciliation.value.steps).toHaveLength(steps.length);
    expect(reconciliation.value.dayAccounts).toHaveLength(2);
    expect(reconciliation.value.dayAccounts?.[0]?.tradingDay).toBe("2026-01-02");
    expect(reconciliation.value.dayAccounts?.[0]?.positions).toHaveLength(1);
    expect(reconciliation.value.dayAccounts?.[1]?.tradingDay).toBe("2026-01-05");
  }
  expect(screen.getByText("+1.50 / +1.80 跳")).toBeTruthy();
  expect(screen.getByText("成交与滑点差异（1）")).toBeTruthy();
  expect(screen.getByText("账户结算与费用差异（1）")).toBeTruthy();
  expect(screen.getByText("费用差 2.5 · 权益差 -2.5")).toBeTruthy();
  expect(screen.getByText("缺柜台结算 · 2026-01-06")).toBeTruthy();
  expect(screen.getByText("远月 · SHFE/rb/2026-10")).toBeTruthy();
  expect(screen.getByText("far_close: — / 3550")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "应用实盘滑点到回测条件（2 跳）" }));
  await waitFor(() => expect(screen.getByText("已将回测条件滑点更新为 2 跳")).toBeTruthy());
  expect(readConditions().current?.slippage).toBe("2");

  fireEvent.click(screen.getByRole("button", { name: "查看对照回测" }));
  expect(openRun).toHaveBeenCalledWith("bt-1");

  const selector = screen.getByRole("combobox", { name: "策略实例" });
  await waitFor(() => expect(selector.querySelectorAll("option").length).toBeGreaterThanOrEqual(3));
  fireEvent.change(selector, {
    target: { value: "absent" },
  });
  expect(screen.queryByRole("button", { name: "复制摘要" })).toBeNull();
  vi.mocked(tradingCall).mockRejectedValueOnce(new Error("no recorded strategy instance: absent"));
  fireEvent.click(screen.getByRole("button", { name: "开始对账" }));
  expect((await screen.findByRole("alert")).textContent).toContain(
    "no recorded strategy instance: absent",
  );
  expect(screen.queryByText("发现差异")).toBeNull();
  expect(screen.queryByRole("button", { name: "查看对照回测" })).toBeNull();
});
