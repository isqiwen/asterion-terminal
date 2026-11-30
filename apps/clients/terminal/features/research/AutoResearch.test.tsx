import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { expect, test, vi } from "vitest";
import { lab } from "../../src/bridge/lab";
import {
  ResearchSessionDetailSchema,
  ResearchSessionsSchema,
} from "../../src/generated/asterion/lab_pb";
import type { TerminalContext } from "../../src/host/feature-registry";
import { AutoResearch } from "./AutoResearch";

vi.mock("../../src/bridge/lab", () => ({
  lab: vi.fn(),
}));
vi.mock("../../src/i18n", async original => ({
  ...(await original<typeof import("../../src/i18n")>()),
  translate: (_namespace: string, key: string, values?: Record<string, unknown>) =>
    key.replace(/\{(\w+)\}/g, (_, name: string) => String(values?.[name])),
}));

function makeContext(navigate = vi.fn()): TerminalContext {
  return {
    navigate,
    snapshot: () => null,
    openSettings: vi.fn(),
  } as unknown as TerminalContext;
}

test("shows crisp empty state with copyable MCP command when no sessions exist", async () => {
  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockResolvedValue(create(ResearchSessionsSchema, { sessions: [] }) as never);

  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });

  render(<AutoResearch {...makeContext()} />);

  expect(await screen.findByText("尚无 AI 自动研究会话")).toBeTruthy();
  expect(screen.getByText("python3 -I -B -m asterion_lab.mcp")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "复制" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith("python3 -I -B -m asterion_lab.mcp"));
});

test("renders live fleet, trial budget, graveyard filter, and navigates to Lab reports", async () => {
  const now = BigInt(Date.now() - 15_000);
  const summary = {
    id: "rs-trend-1",
    title: "金属趋势研究",
    goal: "Explore trend and carry",
    datasetVersion: "d8574294f70e90ea3f0e0bb459878e2bb2bbd59d0820d8ac7f780ea24a3b7501",
    holdoutBegin: "2026-01-20",
    trialBudget: 50,
    trialsUsed: 12,
    status: "active",
    createdMs: now,
    updatedMs: now,
    stageCounts: {
      proposed: 0,
      screening: 0,
      building: 0,
      red_team: 0,
      candidate: 1,
      rejected: 1,
    },
    seatsTotal: 2,
    seatsActive: 1,
    checkerAccepted: 3,
    checkerRejected: 1,
  };

  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: [summary] }) as never;
    }
    if (operation?.case === "getResearchSession") {
      return create(ResearchSessionDetailSchema, {
        session: summary,
        seats: [
          {
            seat: "redteam-1",
            role: "red_team",
            state: "working",
            hypothesisId: "H-001",
            task: "Running DSR + slippage audit",
            updatedMs: now,
          },
          {
            seat: "thinker-1",
            role: "thinker",
            state: "idle",
            hypothesisId: "",
            task: "",
            updatedMs: now,
          },
        ],
        hypotheses: [
          {
            id: "H-001",
            parentId: "",
            title: "跨品种展期动量",
            thesis: "Backwardated contracts with positive momentum outperform.",
            family: "carry",
            stage: "candidate",
            verdictReason: "Passed DSR=0.97 & 2-tick slippage",
            failureTags: [],
            moduleRef: "strategies/carry_mom.py",
            factorId: "fac-001",
            runId: "bt-001",
            sweepId: "sw-001",
            metrics: { dsr: 0.97, sharpe: 1.85 },
            createdMs: now,
            updatedMs: now,
          },
          {
            id: "H-002",
            parentId: "H-001",
            title: "高频反转因子",
            thesis: "Short-term mean reversion.",
            family: "reversion",
            stage: "rejected",
            verdictReason: "Wiped out at 2-tick slippage",
            failureTags: ["cost_killed"],
            moduleRef: "factors/rev_bad.py",
            factorId: "",
            runId: "bt-002",
            sweepId: "",
            metrics: { sharpe: -0.4 },
            createdMs: now,
            updatedMs: now,
          },
        ],
        events: [
          {
            id: 10n,
            hypothesisId: "H-001",
            seat: "redteam-1",
            kind: "verdict",
            summary: "Red-Team ACCEPTED H-001 (5/5 checks)",
            detailJson: "{}",
            runId: "bt-001",
            factorId: "",
            sweepId: "sw-001",
            accepted: true,
            timeMs: now,
          },
          {
            id: 9n,
            hypothesisId: "H-002",
            seat: "thinker-1",
            kind: "hub",
            summary: "Parked H-002 in Graveyard after slippage stress",
            detailJson: "{}",
            runId: "",
            factorId: "",
            sweepId: "",
            timeMs: now,
          },
        ],
      }) as never;
    }
    throw new Error(`unexpected call: ${String(operation?.case)}`);
  });

  const navigate = vi.fn();
  render(<AutoResearch {...makeContext(navigate)} />);

  expect(await screen.findByText("12 / 50")).toBeTruthy();
  expect(screen.getByText("d8574294")).toBeTruthy();
  expect(screen.getByText("≥ 2026-01-20")).toBeTruthy();
  expect(screen.getAllByText("redteam-1").length).toBeGreaterThanOrEqual(2);
  expect(screen.getByText("跨品种展期动量")).toBeTruthy();
  expect(screen.getByText("cost_killed")).toBeTruthy();

  // Click through to Lab factor report & backtest run
  fireEvent.click(screen.getByRole("button", { name: "因子报告" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-factors", {
    params: { factorResult: "fac-001" },
  });

  fireEvent.click(screen.getByRole("button", { name: "扫描" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-runs", {
    params: { sweep: "sw-001" },
  });

  // Filter table to Graveyard only
  fireEvent.click(
    within(screen.getByRole("group", { name: "假设筛选" })).getByRole("button", { name: "墓地" }),
  );
  expect(screen.queryByText("跨品种展期动量")).toBeNull();
  expect(screen.getByText("高频反转因子")).toBeTruthy();

  // Expand row details to verify verdict reason is displayed
  fireEvent.click(screen.getByText("高频反转因子"));
  expect(screen.getByText("Wiped out at 2-tick slippage")).toBeTruthy();

  // Filter event feed to Checker runs only
  fireEvent.click(screen.getByRole("button", { name: "Checker 验收" }));
  expect(screen.getByText("Red-Team ACCEPTED H-001 (5/5 checks)")).toBeTruthy();
  expect(screen.queryByText("Parked H-002 in Graveyard after slippage stress")).toBeNull();
});
