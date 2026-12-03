import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { expect, test, vi } from "vitest";
import { lab } from "../../src/bridge/lab";
import { Period } from "../../src/generated/asterion/common_pb";
import {
  RunDetailSchema,
  RunSummarySchema,
  RunState,
  RunsSchema,
  SweepRunsSchema,
} from "../../src/generated/asterion/lab_pb";
import type { TerminalContext } from "../../src/host/feature-registry";
import { createWorkspaceDrafts, WorkspaceDraftScope } from "../../src/host/workspace/drafts";
import { Runs } from "./Runs";

vi.mock("../../src/bridge/lab", () => ({
  lab: vi.fn(),
}));
vi.mock("../../src/i18n", async original => ({
  ...(await original<typeof import("../../src/i18n")>()),
  translate: (_namespace: string, key: string, values?: Record<string, unknown>) =>
    key.replace(/\{(\w+)\}/g, (_, name: string) => String(values?.[name])),
}));
vi.mock("@asterion/terminal/charts/PriceChart", () => ({ PriceChart: () => null }));

const run = (id: string, sharpe: number, extra: object = {}) => ({
  id,
  strategy: "ma_cross.MaCross",
  state: RunState.SUCCEEDED,
  symbols: ["SHFE/rb"],
  firstDay: "2026-01-05",
  lastDay: "2026-02-13",
  period: Period.DAY,
  metrics: { sharpe, total_return: sharpe / 10, fills: 4 },
  params: { fast: { value: { case: "integer" as const, value: 2n } } },
  ...extra,
});
function serve(runs: ReturnType<typeof run>[]) {
  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    switch (operation?.case) {
      case "listRuns": {
        const {
          offset = 0,
          limit = 50,
          search = "",
          orderBy,
          ascending,
          strategy,
        } = operation.value;
        const selected = create(RunsSchema, { runs } as never).runs.filter(
          item =>
            (!strategy || strategy === item.strategy) &&
            [item.label, item.id, ...item.symbols]
              .join(" ")
              .toLowerCase()
              .includes(search.toLowerCase()),
        );
        if (orderBy && orderBy !== "started")
          selected.sort(
            (a, b) =>
              ((a.metrics[orderBy] ?? 0) - (b.metrics[orderBy] ?? 0)) * (ascending ? 1 : -1),
          );
        return create(RunsSchema, {
          runs: selected.slice(offset, offset + limit),
          hasMore: selected.length > offset + limit,
          strategies: ["ma_cross.MaCross"],
        }) as never;
      }
      case "getRunSummary":
        return create(
          RunSummarySchema,
          runs.find(item => item.id === operation.value.id) as never,
        ) as never;
      case "getSweep":
        return create(SweepRunsSchema, {
          runs: runs.filter(item => (item as { sweepId?: string }).sweepId === operation.value.id),
          selectedId: "",
          active: false,
        } as never) as never;
      case "getRun":
        return create(RunDetailSchema, {
          summary: runs.find(item => item.id === operation.value.id),
          record: JSON.stringify({
            strategy: { id: "ma_cross.MaCross", commit: "commit", changes: "" },
            params: {},
            costs: { deposit: "1000000" },
            engine: { version: "test" },
            data: {
              dataset_version: "a".repeat(64),
              symbols: ["SHFE/rb"],
              begin_day: "2026-01-05",
              end_day: "2026-02-13",
              bars: { period: "day" },
            },
          }),
        } as never) as never;
    }
    return {} as never;
  });
}
const view = (params?: Record<string, string>) => {
  const navigate = vi.fn();
  render(
    <WorkspaceDraftScope store={createWorkspaceDrafts()} namespace="workspace.lab-runs">
      <Runs {...({ workspaceParams: params, navigate } as unknown as TerminalContext)} />
    </WorkspaceDraftScope>,
  );
  return navigate;
};
const names = () =>
  within(screen.getByRole("table", { name: "回测记录" }))
    .getAllByRole("row")
    .slice(1)
    .map(row => within(row).getAllByRole("button")[0]!.textContent);

test("a cancelled sweep shows its interrupted status in history and its report", async () => {
  serve([
    run("cancelled-0", 1, {
      sweepId: "cancelled",
      sweepSize: 12,
      sweepSucceeded: 0,
      state: RunState.INTERRUPTED,
    }),
  ]);
  view();
  expect(await screen.findByText("已中断 0 / 12")).toBeTruthy();
  fireEvent.click(screen.getByRole("row", { name: /已中断 0 \/ 12/ }));
  expect(await screen.findByText("已中断 0 / 1")).toBeTruthy();
  expect(screen.queryByText("已完成 0 / 12")).toBeNull();
});

test("records say what each run ran, sort by a figure and narrow by search", async () => {
  serve([run("r1", 1, { label: "快线" }), run("r2", 2, { symbols: ["DCE/i"] })]);
  view();
  await screen.findByRole("table", { name: "回测记录" });
  expect(screen.getByRole("row", { name: /快线/ }).textContent).toContain(
    "2026-01-05 – 2026-02-13",
  );
  expect(screen.getByRole("row", { name: /快线/ }).textContent).toContain("fast=2");
  fireEvent.click(screen.getByRole("button", { name: "夏普比率" }));
  await waitFor(() => expect(names()).toEqual(["r2", "快线"]));
  expect(screen.getByRole("columnheader", { name: "夏普比率" }).getAttribute("aria-sort")).toBe(
    "descending",
  );
  fireEvent.click(screen.getByRole("button", { name: "夏普比率" }));
  await waitFor(() => expect(names()).toEqual(["快线", "r2"]));
  fireEvent.change(screen.getByLabelText("搜索名称或品种"), { target: { value: "dce" } });
  await waitFor(() => expect(names()).toEqual(["r2"]));
});

test("records page through history and a new search starts from its first page", async () => {
  serve(Array.from({ length: 51 }, (_, index) => run(`r${index}`, index)));
  view();
  await screen.findByRole("table", { name: "回测记录" });
  expect(names()).toHaveLength(50);
  expect(screen.getByText("第 1–50 条")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await waitFor(() => expect(names()).toEqual(["r50"]));
  expect(screen.getByText("第 51–51 条")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("搜索名称或品种"), { target: { value: "r0" } });
  await waitFor(() => expect(names()).toEqual(["r0"]));
  expect(screen.queryByRole("button", { name: "上一页" })).toBeNull();
});

test("selected runs open side by side", async () => {
  serve([run("r1", 1), run("r2", 2), run("r3", 3)]);
  view();
  await screen.findByRole("table", { name: "回测记录" });
  const compare = screen.getByRole("button", { name: "比较所选（0）" });
  expect(compare.hasAttribute("disabled")).toBe(true);
  for (const id of ["r1", "r3"]) fireEvent.click(screen.getByLabelText(`比较 ${id}`));
  fireEvent.click(screen.getByRole("button", { name: "清空选择" }));
  expect(screen.queryByRole("button", { name: "清空选择" })).toBeNull();
  for (const id of ["r1", "r3"]) fireEvent.click(screen.getByLabelText(`比较 ${id}`));
  fireEvent.click(screen.getByRole("button", { name: "比较所选（2）" }));
  await screen.findByRole("columnheader", { name: "r3" });
  expect(screen.getByRole("columnheader", { name: "r1" })).toBeTruthy();
});

test("clicking a record row opens its report", async () => {
  serve([run("r1", 1, { label: "快线" })]);
  view();
  const row = await screen.findByRole("row", { name: /快线/ });
  fireEvent.click(row);
  await screen.findByRole("heading", { name: "快线" });
});

test("a report submits both capacity axes against its frozen run", async () => {
  serve([run("seed", 1)]);
  view({ run: "seed" });
  fireEvent.click(await screen.findByRole("button", { name: "容量曲线" }));
  fireEvent.change(screen.getByLabelText("个人资金档位（元）"), {
    target: { value: "50000，300000" },
  });
  fireEvent.change(screen.getByLabelText("同向外部委托档位（倍）"), { target: { value: "1,10" } });
  fireEvent.change(screen.getByLabelText("滑点档位（跳）"), { target: { value: "1 2" } });
  fireEvent.click(screen.getByRole("button", { name: "生成曲线" }));
  await waitFor(() =>
    expect(lab).toHaveBeenCalledWith({
      case: "startSweep",
      value: expect.objectContaining({
        capacityCurve: {
          runId: "seed",
          deposits: [{ text: "50000" }, { text: "300000" }],
          competingFlowMultiples: [1, 10],
        },
        slippageTicks: [1, 2],
      }),
    }),
  );
});

test("a rolling account has its own report without single-configuration actions", async () => {
  serve([run("scan-rolling", 1, { sweepId: "scan" })]);
  view();
  fireEvent.click(await screen.findByRole("row", { name: /scan-rolling/ }));
  await screen.findByRole("heading", { name: "月度收益" });
  expect(screen.queryByRole("button", { name: "去部署" })).toBeNull();
  expect(screen.queryByRole("button", { name: "容量曲线" })).toBeNull();
});

test("a run opened from the strategy view shows its report and takes a name", async () => {
  serve([run("r1", 1)]);
  const navigate = view({ run: "r1" });
  await screen.findByRole("heading", { name: "r1" });
  fireEvent.click(screen.getByRole("button", { name: "带入策略配置" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-strategies", {
    params: { loadRun: "r1" },
  });
  fireEvent.click(screen.getByRole("button", { name: "去部署" }));
  expect(navigate).toHaveBeenCalledWith("workspace.trading-strategies", {
    params: { run: "r1" },
  });
  fireEvent.click(screen.getByRole("button", { name: "重命名" }));
  fireEvent.change(screen.getByLabelText("名称"), { target: { value: "快线" } });
  fireEvent.click(screen.getByRole("button", { name: "保存" }));
  await waitFor(() =>
    expect(vi.mocked(lab)).toHaveBeenCalledWith({
      case: "renameRun",
      value: { id: "r1", label: "快线" },
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "← 回测记录" }));
  await screen.findByRole("table", { name: "回测记录" });
});

test("a run is deleted only on the second click", async () => {
  serve([run("r1", 1)]);
  view();
  fireEvent.click(await screen.findByRole("button", { name: "删除 r1" }));
  expect(vi.mocked(lab).mock.calls.some(([call]) => call?.case === "deleteRun")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "确认删除 r1" }));
  await waitFor(() =>
    expect(vi.mocked(lab)).toHaveBeenCalledWith({ case: "deleteRun", value: { id: "r1" } }),
  );
});

test("drawdown sorts lowest first and a sweep with two swept parameters plus a fixed one shows its heatmap", async () => {
  serve([
    run("s1-1", 1, {
      sweepId: "s1",
      metrics: { sharpe: 1, max_drawdown: 0.25, fills: 2 },
      params: {
        fast: { value: { case: "integer" as const, value: 5n } },
        slow: { value: { case: "integer" as const, value: 20n } },
        lots: { value: { case: "integer" as const, value: 1n } },
      },
    }),
    run("s1-2", 2, {
      sweepId: "s1",
      metrics: { sharpe: 2, max_drawdown: 0.08, fills: 2 },
      params: {
        fast: { value: { case: "integer" as const, value: 10n } },
        slow: { value: { case: "integer" as const, value: 40n } },
        lots: { value: { case: "integer" as const, value: 1n } },
      },
    }),
  ]);
  view({ sweep: "s1" });
  const heatmap = await screen.findByRole("table", { name: "参数热力图" });
  expect(heatmap.textContent).toContain("fast \\ slow");
  expect(screen.getByText("已完成 2 / 2")).toBeTruthy();
  fireEvent.change(screen.getByLabelText("按指标"), { target: { value: "max_drawdown" } });
  const rankedTable = screen.getAllByRole("table")[1]!;
  expect(within(rankedTable).getByRole("columnheader", { name: "总收益" })).toBeTruthy();
  expect(within(rankedTable).getByRole("columnheader", { name: "夏普比率" })).toBeTruthy();
  const rankedRows = within(rankedTable).getAllByRole("row").slice(1);
  expect(rankedRows[0]!.textContent).toContain("8.00%");
  fireEvent.click(within(heatmap).getByRole("button", { name: "8.00%" }));
  await screen.findByRole("heading", { name: "s1-2" });
});
