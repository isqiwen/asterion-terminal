import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { beforeEach, expect, test, vi } from "vitest";
import type { TradingConnection } from "../../src/bridge/client";
import { lab } from "../../src/bridge/lab";
import { tradingCall } from "../../src/bridge/trading";
import { ReconcileResultSchema } from "../../src/generated/asterion/lab_pb";
import { StrategyRunsSchema } from "../../src/generated/asterion/trading_pb";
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
  vi.mocked(tradingCall).mockResolvedValue(
    create(StrategyRunsSchema, {
      runs: [{ id: "inst-1", steps: 10001n, active: true }, { id: "absent" }],
    }) as never,
  );

  const report = {
    ok: false,
    totals: { fill_diffs: 1, account_diffs: 1, bar_diffs: 1 },
    statement_diffs: [],
    opening_positions: [],
    matched_fills: [],
    unfilled_orders: [],
    other_fills: [],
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
      statement: { status: "pending" },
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
        p90_relative_ticks: 0,
        slippage_buckets: [0, 0, 1, 0],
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
        end_ms: 1767596400000,
        trading_day: "2026-01-05",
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
        absolute_ticks: 2,
        relative_ticks: 0,
        target_sequence: 12,
        orders: [],
        backtest_fills: [],
        live_fills: [
          { trade_id: "SHFE:42", order_id: "order-1", leg: 1, quantity: "1", price: "3512" },
        ],
      },
    ],
    account_diffs: [
      {
        trading_day: "2026-01-05",
        live_commission: "12.5",
        backtest_commission: "10",
        positions: [],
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

  vi.mocked(lab).mockImplementation(
    async op =>
      create(
        ReconcileResultSchema,
        op.case === "reconcileLive"
          ? { reportId: "r1" }
          : { pages: 2, report: JSON.stringify(report) },
      ) as never,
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
  expect(vi.mocked(lab)).toHaveBeenCalledWith({
    case: "reconcileLive",
    value: {
      tradingConnection: "acct-sim",
      instance: { id: "" },
      repository: "/tmp/repo",
      datasetVersion: "",
      runId: "",
      beginDay: "",
      endDay: "",
      settlementStatement: undefined,
    },
  });
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await waitFor(() =>
    expect(vi.mocked(lab)).toHaveBeenCalledWith({
      case: "getReconcilePage",
      value: { reportId: "r1", page: 1 },
    }),
  );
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
  vi.mocked(lab).mockRejectedValueOnce(new Error("no recorded strategy instance: absent"));
  fireEvent.click(screen.getByRole("button", { name: "开始对账" }));
  expect((await screen.findByRole("alert")).textContent).toContain(
    "no recorded strategy instance: absent",
  );
  expect(screen.queryByText("发现差异")).toBeNull();
  expect(screen.queryByRole("button", { name: "查看对照回测" })).toBeNull();
});

test("warmup-only clean reconciliation renders a single warmup badge without duplication", async () => {
  vi.mocked(lab).mockReset();
  vi.mocked(tradingCall).mockResolvedValue(
    create(StrategyRunsSchema, { runs: [{ id: "inst-w", steps: 2n }] }) as never,
  );
  const report = {
    ok: true,
    totals: { fill_diffs: 0, account_diffs: 0, bar_diffs: 0 },
    statement_diffs: [],
    opening_positions: [],
    matched_fills: [],
    unfilled_orders: [],
    other_fills: [],
    metadata: {
      instance_id: "inst-w",
      run_id: "",
      package: "ma_cross.MaCross/20260101-000000",
      dataset_version: "a".repeat(64),
      period: "day",
      symbols: ["SHFE/rb/2026-05"],
      slippage_ticks: 0,
      window_begin_day: "2026-01-05",
      window_end_day: "2026-01-06",
      fill_window_begin: "2026-01-05",
      warmup_only: true,
      opening_source: "warmup",
    },
    summary: {
      statement: { status: "pending" },
      bars: { matched: 2, missing_in_live: 0, extra_in_live: 0, mismatched: 0, ok: true },
      recorded_bars: { matched: 2, missing_in_live: 0, extra_in_live: 0, mismatched: 0, ok: true },
      decisions: { matched: 2, missing_in_live: 0, extra_in_live: 0, mismatched: 0, ok: true },
      fills: {
        live_fill_count: 0,
        backtest_fill_count: 0,
        matched: 0,
        mismatched: 0,
        missing_in_live: 0,
        extra_in_live: 0,
        ok: true,
      },
      account: { days: 0, matched: 0, mismatched: 0, missing: 0, pending_days: [], ok: true },
    },
    bar_diffs: [],
    recorded_bar_diffs: [],
    decision_diffs: [],
    fill_diffs: [],
    account_diffs: [],
  };
  vi.mocked(lab).mockImplementation(
    async op =>
      create(
        ReconcileResultSchema,
        op.case === "reconcileLive"
          ? { reportId: "r-w" }
          : { pages: 1, report: JSON.stringify(report) },
      ) as never,
  );
  render(
    <ReconcileView
      accounts={[account]}
      repository="/tmp/repo"
      initialAccount="acct-sim"
      initialInstance="inst-w"
      autoStart
      back={vi.fn()}
    />,
  );
  await screen.findByText("仅预热");
  expect(screen.getAllByText("仅预热")).toHaveLength(1);
});
