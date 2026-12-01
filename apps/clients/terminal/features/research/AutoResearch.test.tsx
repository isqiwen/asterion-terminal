import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { expect, test, vi } from "vitest";
import { lab } from "../../src/bridge/lab";
import {
  ResearchSessionDetailSchema,
  ResearchSessionSummarySchema,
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

function makeContext(navigate = vi.fn(), openSettings = vi.fn()): TerminalContext {
  return {
    navigate,
    snapshot: () => null,
    openSettings,
  } as unknown as TerminalContext;
}

test("empty state opens lab MCP settings and creating a topic opens its live detail view", async () => {
  const created = create(ResearchSessionSummarySchema, {
    id: "rs-new-1",
    title: "黑色系展期动量",
    goal: "探索期限结构",
    datasetVersion: "abcdef1234567890",
    holdoutBegin: "2026-01-20",
    trialBudget: 30,
    trialsUsed: 0,
    status: "active",
    createdMs: BigInt(Date.now()),
    updatedMs: BigInt(Date.now()),
  });

  let createdOnce = false;
  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: createdOnce ? [created] : [] }) as never;
    }
    if (operation?.case === "createResearchSession") {
      createdOnce = true;
      return created as never;
    }
    if (operation?.case === "getResearchSession") {
      return create(ResearchSessionDetailSchema, { session: created }) as never;
    }
    throw new Error(`unexpected call: ${String(operation?.case)}`);
  });

  const openSettings = vi.fn();
  render(<AutoResearch {...makeContext(vi.fn(), openSettings)} />);

  expect(await screen.findByText("尚无 AI 研究课题")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "MCP 接入设置" }));
  expect(openSettings).toHaveBeenCalledWith("lab");

  fireEvent.click(screen.getByRole("button", { name: "新建课题" }));
  fireEvent.change(screen.getByLabelText("课题主题"), { target: { value: "黑色系展期动量" } });
  fireEvent.change(screen.getByLabelText("留出封存起始日"), { target: { value: "2026-01-20" } });
  fireEvent.change(screen.getByLabelText("试错预算"), { target: { value: "30" } });
  fireEvent.click(screen.getByRole("button", { name: "创建课题" }));

  await waitFor(() =>
    expect(lab).toHaveBeenCalledWith({
      case: "createResearchSession",
      value: {
        title: "黑色系展期动量",
        goal: "",
        datasetVersion: "",
        holdoutBegin: "2026-01-20",
        trialBudget: 30,
        sessionId: "",
      },
    }),
  );
  // Creating a topic opens its detail view directly; back button returns to list
  expect(await screen.findByText("0 / 30")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "← 课题列表" }));
  expect(await screen.findByRole("table", { name: "研究课题" })).toBeTruthy();
});

test("topic list filters/deletes topics and opens live detail with fleet, graveyard, and report links", async () => {
  const now = BigInt(Date.now() - 15_000);
  const activeTopic = {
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
  const doneTopic = {
    ...activeTopic,
    id: "rs-old-2",
    title: "化工反转归档",
    goal: "Completed archive",
    status: "completed",
    seatsActive: 0,
    trialsUsed: 20,
    trialBudget: 20,
  };
  let stored = [activeTopic, doneTopic];

  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: stored }) as never;
    }
    if (operation?.case === "getResearchSession") {
      return create(ResearchSessionDetailSchema, {
        session: activeTopic,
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
    if (operation?.case === "updateResearchSessionStatus") {
      return create(ResearchSessionSummarySchema, {
        ...activeTopic,
        status: operation.value.status,
      }) as never;
    }
    if (operation?.case === "deleteResearchSession") {
      stored = stored.filter(item => item.id !== operation.value.sessionId);
      return {} as never;
    }
    throw new Error(`unexpected call: ${String(operation?.case)}`);
  });

  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });

  const navigate = vi.fn();
  render(<AutoResearch {...makeContext(navigate)} />);

  // Topic list shows both topics with status filters
  const table = await screen.findByRole("table", { name: "研究课题" });
  expect(within(table).getByText("金属趋势研究")).toBeTruthy();
  expect(within(table).getByText("化工反转归档")).toBeTruthy();

  // Filter list to completed topics only, then back to all
  fireEvent.click(screen.getByRole("button", { name: "已完成 (1)" }));
  expect(within(table).queryByText("金属趋势研究")).toBeNull();
  expect(within(table).getByText("化工反转归档")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "全部 (2)" }));

  // Delete archived topic via two-step confirmation
  fireEvent.click(screen.getByRole("button", { name: "删除 化工反转归档" }));
  fireEvent.click(screen.getByRole("button", { name: "确认删除 化工反转归档" }));
  await waitFor(() =>
    expect(lab).toHaveBeenCalledWith({
      case: "deleteResearchSession",
      value: { sessionId: "rs-old-2" },
    }),
  );

  // Open the active topic detail dashboard
  fireEvent.click(within(table).getByText("金属趋势研究"));
  expect(await screen.findByText("跨品种展期动量")).toBeTruthy();
  expect(screen.getByText("12 / 50")).toBeTruthy();
  expect(screen.getByText("d8574294")).toBeTruthy();
  expect(screen.getByText("≥ 2026-01-20")).toBeTruthy();
  expect(screen.getAllByText("redteam-1").length).toBeGreaterThanOrEqual(2);
  expect(screen.getByText("cost_killed")).toBeTruthy();

  // Copy AI brief includes topic ID, pinned dataset version, and sealed holdout boundary
  fireEvent.click(screen.getByRole("button", { name: "复制指令" }));
  await waitFor(() => {
    const prompt = writeText.mock.calls.at(-1)?.[0] as string;
    expect(prompt).toContain("rs-trend-1");
    expect(prompt).toContain("2026-01-20");
    expect(prompt).toContain("d8574294");
  });

  // Pause active topic
  fireEvent.click(screen.getByRole("button", { name: "暂停" }));
  await waitFor(() =>
    expect(lab).toHaveBeenCalledWith({
      case: "updateResearchSessionStatus",
      value: { sessionId: "rs-trend-1", status: "paused" },
    }),
  );

  // Click through to Lab factor report & sweep
  fireEvent.click(screen.getByRole("button", { name: "因子报告" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-factors", {
    params: { factorResult: "fac-001" },
  });

  fireEvent.click(screen.getByRole("button", { name: "扫描" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-runs", {
    params: { sweep: "sw-001" },
  });

  // Filter table to Graveyard only and expand verdict reason
  fireEvent.click(
    within(screen.getByRole("group", { name: "假设筛选" })).getByRole("button", { name: "墓地" }),
  );
  expect(screen.queryByText("跨品种展期动量")).toBeNull();
  fireEvent.click(screen.getByText("高频反转因子"));
  expect(screen.getByText("Wiped out at 2-tick slippage")).toBeTruthy();

  // Filter event feed to Checker runs only
  fireEvent.click(screen.getByRole("button", { name: "Checker 验收" }));
  expect(screen.getByText("Red-Team ACCEPTED H-001 (5/5 checks)")).toBeTruthy();
  expect(screen.queryByText("Parked H-002 in Graveyard after slippage stress")).toBeNull();
});

test("hides MCP setup prompts once at least one external AI client is configured", async () => {
  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockResolvedValue(create(ResearchSessionsSchema, { sessions: [] }) as never);
  vi.stubGlobal("asterionDesktop", {
    mcpStatus: vi.fn().mockResolvedValue([
      {
        id: "antigravity",
        name: "Antigravity",
        configPath: "/home/test/.gemini/config/mcp_config.json",
        detected: true,
        state: "configured",
        error: "",
      },
    ]),
  });
  try {
    render(<AutoResearch {...makeContext()} />);
    expect(await screen.findByRole("button", { name: "新建课题" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "MCP 接入设置" })).toBeNull();
  } finally {
    vi.unstubAllGlobals();
  }
});

test("starts and stops headless CLI runners and opens Antigravity IDE directly from AI topics", async () => {
  const now = BigInt(Date.now());
  const topic = create(ResearchSessionSummarySchema, {
    id: "rs-launch-1",
    title: "黑色系展期动量",
    goal: "测试一键启动",
    datasetVersion: "abcdef1234567890",
    holdoutBegin: "2026-01-20",
    trialBudget: 40,
    trialsUsed: 0,
    status: "active",
    createdMs: now,
    updatedMs: now,
  });

  const runners = [
    {
      id: "claude" as const,
      name: "Claude Code",
      mode: "headless" as const,
      available: true,
      mcpConfigured: true,
      executable: "/usr/local/bin/claude",
    },
    {
      id: "antigravity-ide" as const,
      name: "Antigravity IDE",
      mode: "ide" as const,
      available: true,
      mcpConfigured: true,
      executable: "/usr/local/bin/antigravity-ide",
    },
  ];
  let currentRuns: Array<{
    topicId: string;
    runnerId: "claude" | "antigravity-ide";
    runnerName: string;
    mode: "headless" | "ide";
    state: "running" | "stopped" | "opened";
    pid: number;
    startedMs: number;
    finishedMs: number;
    exitCode: number | null;
    logPath: string;
    lastLine: string;
    error: string;
  }> = [];

  const aiState = vi.fn().mockImplementation(async () => ({ runners, runs: currentRuns }));
  const aiStart = vi.fn().mockImplementation(async params => {
    const picked = runners.find(r => r.id === params.runnerId) ?? runners[0];
    const started = {
      topicId: params.topic.id,
      runnerId: picked.id,
      runnerName: picked.name,
      mode: picked.mode,
      state: picked.mode === "ide" ? ("opened" as const) : ("running" as const),
      pid: 4242,
      startedMs: Date.now(),
      finishedMs: 0,
      exitCode: null,
      logPath: picked.mode === "headless" ? "/tmp/ai.log" : "",
      lastLine: picked.mode === "headless" ? "thinker-1 connected" : "",
      error: "",
    };
    currentRuns = [started];
    return { runners, runs: currentRuns, started };
  });
  const aiStop = vi.fn().mockImplementation(async () => {
    currentRuns = currentRuns.map(r => ({ ...r, state: "stopped" as const }));
    return { runners, runs: currentRuns };
  });
  const openLogs = vi.fn().mockResolvedValue(undefined);

  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: [topic] }) as never;
    }
    if (operation?.case === "getResearchSession") {
      return create(ResearchSessionDetailSchema, { session: topic }) as never;
    }
    throw new Error(`unexpected call: ${String(operation?.case)}`);
  });

  vi.stubGlobal("asterionDesktop", {
    mcpStatus: vi.fn().mockResolvedValue([
      {
        id: "antigravity",
        name: "Antigravity",
        configPath: "/home/test/.gemini/config/mcp_config.json",
        detected: true,
        state: "configured",
        error: "",
      },
    ]),
    aiState,
    aiStart,
    aiStop,
    openLogs,
  });

  try {
    render(<AutoResearch {...makeContext()} />);

    // Topic list shows one-click Start instead of Copy
    const startBtn = await screen.findByRole("button", { name: "启动" });
    fireEvent.click(startBtn);
    await waitFor(() =>
      expect(aiStart).toHaveBeenCalledWith(
        expect.objectContaining({
          runnerId: "claude",
          topic: expect.objectContaining({ id: "rs-launch-1" }),
        }),
      ),
    );

    // Row transitions to live Stop action while running
    expect(await screen.findByRole("button", { name: "停止" })).toBeTruthy();

    // Open topic detail: shows live runner strip + Logs + Stop button
    fireEvent.click(screen.getByText("黑色系展期动量"));
    expect(await screen.findByText(/Claude Code · PID 4242/)).toBeTruthy();
    expect(screen.getByText("thinker-1 connected")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "日志" }));
    expect(openLogs).toHaveBeenCalledOnce();

    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    await waitFor(() => expect(aiStop).toHaveBeenCalledWith("rs-launch-1"));

    // Switch launcher to Antigravity IDE and launch in one click
    const launcherSelect = await screen.findByLabelText("AI 启动器");
    fireEvent.change(launcherSelect, { target: { value: "antigravity-ide" } });
    fireEvent.click(screen.getByRole("button", { name: "打开 IDE" }));
    await waitFor(() =>
      expect(aiStart).toHaveBeenLastCalledWith(
        expect.objectContaining({ runnerId: "antigravity-ide" }),
      ),
    );
    expect(await screen.findByText("已打开 Antigravity IDE 并复制课题指令")).toBeTruthy();
  } finally {
    vi.unstubAllGlobals();
  }
});
