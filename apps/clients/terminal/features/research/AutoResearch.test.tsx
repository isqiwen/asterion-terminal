import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { create } from "@bufbuild/protobuf";
import { expect, test, vi } from "vitest";
import { lab } from "../../src/bridge/lab";
import {
  ResearchEventSchema,
  ResearchGraveyardSchema,
  ResearchHypothesisSchema,
  ResearchSeatSchema,
  ResearchSessionDetailSchema,
  ResearchSessionSummarySchema,
  ResearchSessionsSchema,
} from "../../src/generated/asterion/lab_pb";
import type { TerminalContext } from "../../src/host/feature-registry";
import { AutoResearch } from "./AutoResearch";
import { extractHandoffs } from "./FleetConstellation";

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
            seat: "agent-lead",
            role: "coordinator",
            state: "idle",
            hypothesisId: "",
            task: "Legacy coordinator row",
            updatedMs: now,
          },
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
            id: 11n,
            seat: "Codex",
            kind: "hub",
            summary: "Codex stopped",
            detailJson: '{"runner_finished_ms":1}',
            timeMs: now,
          },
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
    if (operation?.case === "listResearchGraveyard") {
      return create(ResearchGraveyardSchema, {
        entries: [
          {
            sessionId: "rs-trend-1",
            sessionTitle: "金属趋势研究",
            derivedCount: 2,
            hypothesis: {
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
              createdMs: now - 600_000n,
              updatedMs: now,
            },
          },
        ],
      }) as never;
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

  // Switch top-level view to cross-topic Global Graveyard, filter by cause, and jump into topic
  fireEvent.click(
    within(screen.getByRole("group", { name: "视图切换" })).getByRole("button", {
      name: /墓地/,
    }),
  );
  const globalList = await screen.findByRole("list", { name: "证伪墓地" });
  expect(within(globalList).getByText("高频反转因子")).toBeTruthy();
  expect(within(globalList).getByText("Wiped out at 2-tick slippage")).toBeTruthy();
  expect(within(globalList).getByText("衍生 2 个后续假设")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "cost_killed (1)" }));
  expect(within(globalList).getByText("高频反转因子")).toBeTruthy();
  fireEvent.click(within(globalList).getByRole("button", { name: "金属趋势研究 →" }));

  // Inside topic detail (Live tab): 4-quadrant constellation excludes coordinator & graveyard cards
  const constellation = await screen.findByLabelText("代理席位");
  await waitFor(() => expect(within(constellation).getByText("H-001")).toBeTruthy());
  expect(within(constellation).queryByText("H-002")).toBeNull();
  expect(within(constellation).queryByText("agent-lead")).toBeNull();
  expect(within(constellation).getByText("THINKER")).toBeTruthy();
  expect(within(constellation).getByText("BARRIER")).toBeTruthy();
  expect(within(constellation).getByText("BUILDER")).toBeTruthy();
  expect(within(constellation).getByText("RED TEAM")).toBeTruthy();
  expect(screen.getByText("12 / 50")).toBeTruthy();
  expect(screen.getByText("d8574294")).toBeTruthy();
  expect(screen.getByText("≥ 2026-01-20")).toBeTruthy();
  expect(within(constellation).getByText("redteam")).toBeTruthy();
  expect(screen.getByText("Codex 已停止")).toBeTruthy();

  // Filter event feed to Checker runs only on the Live tab
  fireEvent.click(screen.getByRole("button", { name: "Checker 验收" }));
  expect(screen.getByText("Red-Team ACCEPTED H-001 (5/5 checks)")).toBeTruthy();
  expect(screen.queryByText("Parked H-002 in Graveyard after slippage stress")).toBeNull();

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

  // Switch to Hypotheses tab to inspect table and click through to Lab factor report & sweep
  fireEvent.click(
    within(screen.getByRole("group", { name: "课题视图" })).getByRole("button", { name: /假设/ }),
  );
  expect(screen.getByText("跨品种展期动量")).toBeTruthy();
  expect(screen.getByText("cost_killed")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "因子报告" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-factors", {
    params: { factorResult: "fac-001" },
  });

  fireEvent.click(screen.getByRole("button", { name: "扫描" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-runs", {
    params: { sweep: "sw-001" },
  });

  // Switch to full-width per-topic Graveyard post-mortem cards
  fireEvent.click(
    within(screen.getByRole("group", { name: "课题视图" })).getByRole("button", { name: /墓地/ }),
  );
  expect(screen.queryByText("跨品种展期动量")).toBeNull();
  const topicGraves = screen.getByRole("list", { name: "证伪墓地" });
  expect(within(topicGraves).getByText("高频反转因子")).toBeTruthy();
  expect(within(topicGraves).getByText("Short-term mean reversion.")).toBeTruthy();
  expect(within(topicGraves).getByText("Wiped out at 2-tick slippage")).toBeTruthy();
  expect(within(topicGraves).getByText("已归档，避免重复试错")).toBeTruthy();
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

test("starts and stops CLI runners with selected model and can restart completed topics", async () => {
  localStorage.clear();
  localStorage.setItem(
    "asterion.preferences",
    JSON.stringify({ aiRunner: "antigravity", aiModels: { antigravity: "gemini-4-neon-high" } }),
  );
  localStorage.setItem(
    "asterion.ai-models-cache",
    JSON.stringify({
      antigravity: [{ id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" }],
    }),
  );
  const now = BigInt(Date.now());
  const topic = create(ResearchSessionSummarySchema, {
    id: "rs-launch-1",
    title: "黑色系展期动量",
    goal: "测试一键启动与模型选择",
    datasetVersion: "abcdef1234567890",
    holdoutBegin: "2026-01-20",
    trialBudget: 40,
    trialsUsed: 0,
    status: "completed",
    createdMs: now,
    updatedMs: now,
  });

  const runners = [
    {
      id: "antigravity" as const,
      name: "Antigravity",
      available: true,
      mcpConfigured: true,
      executable: "/home/test/.gemini/bin/agy",
    },
    {
      id: "claude" as const,
      name: "Claude Code",
      available: true,
      mcpConfigured: true,
      executable: "/usr/local/bin/claude",
    },
  ];
  let currentRuns: Array<{
    topicId: string;
    runnerId: "antigravity" | "claude";
    runnerName: string;
    model: string;
    state: "running" | "stopped";
    pid: number;
    startedMs: number;
    finishedMs: number;
    exitCode: number | null;
    logPath: string;
    lastLine: string;
    error: string;
  }> = [];

  const aiState = vi.fn().mockImplementation(async () => ({ runners, runs: currentRuns }));
  const aiModels = vi
    .fn()
    .mockImplementation(async (id: string) =>
      id === "antigravity"
        ? [{ id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" }]
        : [{ id: "claude-opus-5-5@xhigh", label: "Claude Opus 5.5 (XHigh)" }],
    );
  const aiStart = vi.fn().mockImplementation(async params => {
    const picked = runners.find(r => r.id === params.runnerId) ?? runners[0];
    const started = {
      topicId: params.topic.id,
      runnerId: picked.id,
      runnerName: picked.name,
      model: params.model || "",
      state: "running" as const,
      pid: 4242,
      startedMs: Date.now(),
      finishedMs: 0,
      exitCode: null,
      logPath: "/tmp/ai.log",
      lastLine: "thinker-1 connected",
      error: "",
    };
    currentRuns = [started];
    return { runners, runs: currentRuns, started };
  });
  const aiStop = vi.fn().mockImplementation(async () => {
    currentRuns = currentRuns.map(r => ({ ...r, state: "stopped" as const }));
    return { runners, runs: currentRuns };
  });
  const aiOpenLog = vi.fn().mockResolvedValue(undefined);
  const openLogs = vi.fn().mockResolvedValue(undefined);

  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: [topic] }) as never;
    }
    if (operation?.case === "getResearchSession") {
      return create(ResearchSessionDetailSchema, { session: topic }) as never;
    }
    if (operation?.case === "updateResearchSessionStatus") {
      return create(ResearchSessionSummarySchema, {
        ...topic,
        status: operation.value.status ?? topic.status,
      }) as never;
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
    aiModels,
    aiStart,
    aiStop,
    aiOpenLog,
    openLogs,
  });

  try {
    render(<AutoResearch {...makeContext()} />);

    // Completed topic still exposes Start, and toolbar exposes CLI + live model selection
    const modelSelect = await screen.findByLabelText("AI 模型");
    await waitFor(() => expect(screen.getByText("Gemini 4 Neon (High)")).toBeTruthy());
    fireEvent.change(modelSelect, { target: { value: "gemini-4-neon-high" } });

    const startBtn = await screen.findByRole("button", { name: "启动" });
    fireEvent.click(startBtn);
    await waitFor(() =>
      expect(lab).toHaveBeenCalledWith({
        case: "updateResearchSessionStatus",
        value: { sessionId: "rs-launch-1", status: "active" },
      }),
    );
    await waitFor(() =>
      expect(aiStart).toHaveBeenCalledWith(
        expect.objectContaining({
          runnerId: "antigravity",
          model: "gemini-4-neon-high",
          topic: expect.objectContaining({ id: "rs-launch-1" }),
        }),
      ),
    );

    // Row transitions to live Stop action while running
    expect(await screen.findByRole("button", { name: "停止" })).toBeTruthy();

    // Open topic detail: shows clean runner + model status and immediate booting feedback before seats register
    fireEvent.click(screen.getByText("黑色系展期动量"));
    expect(await screen.findByText("Antigravity · gemini-4-neon-high")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "复制指令" })).toBeNull();
    expect(screen.getByText("运行中")).toBeTruthy();
    expect(screen.getByText("Antigravity 正在连接并调度席位…")).toBeTruthy();
    expect(screen.queryByText("暂无审验与协作事件")).toBeNull();
    expect(screen.getAllByText("connecting").length).toBe(4);
    expect(screen.queryByText("thinker-1 connected")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "日志" }));
    expect(aiOpenLog).toHaveBeenCalledWith("rs-launch-1");

    fireEvent.click(screen.getByRole("button", { name: "停止" }));
    await waitFor(() => expect(aiStop).toHaveBeenCalledWith("rs-launch-1"));

    // Switch CLI to Claude Code and select its model + effort entry
    fireEvent.change(await screen.findByLabelText("AI 启动器"), { target: { value: "claude" } });
    await waitFor(() => expect(screen.getByText("Claude Opus 5.5 (XHigh)")).toBeTruthy());
    fireEvent.change(screen.getByLabelText("AI 模型"), {
      target: { value: "claude-opus-5-5@xhigh" },
    });
    fireEvent.click(screen.getByRole("button", { name: "启动" }));
    await waitFor(() =>
      expect(aiStart).toHaveBeenLastCalledWith(
        expect.objectContaining({ runnerId: "claude", model: "claude-opus-5-5@xhigh" }),
      ),
    );
  } finally {
    vi.unstubAllGlobals();
  }
});

test("reopening a studied holdout carries the research question into a fresh date selection", async () => {
  const studied = create(ResearchSessionSummarySchema, {
    id: "rs-studied",
    title: "螺纹趋势",
    status: "completed",
    trialBudget: 10,
    trialsUsed: 10,
    holdoutBegin: "2026-05-01",
    openedHoldoutEnd: "2026-05-29",
  });
  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: [studied] }) as never;
    }
    return create(ResearchGraveyardSchema) as never;
  });
  render(<AutoResearch {...makeContext()} />);
  fireEvent.click(await screen.findByRole("button", { name: "重开" }));
  expect(screen.getByDisplayValue("螺纹趋势")).toBeTruthy();
  expect((screen.getByLabelText("留出封存起始日") as HTMLInputElement).value).toBe("");
  expect(
    vi.mocked(lab).mock.calls.some(([operation]) => operation?.case === "createResearchSession"),
  ).toBe(false);
});

test("reopens a budget-exhausted topic in one click with fresh budget and launches the active CLI", async () => {
  localStorage.clear();
  localStorage.setItem(
    "asterion.preferences",
    JSON.stringify({ aiRunner: "codex", aiModels: { codex: "gpt-5.4" } }),
  );
  const now = BigInt(Date.now());
  const exhausted = create(ResearchSessionSummarySchema, {
    id: "rs-exhausted-1",
    title: "黑色与有色截面展期动量融合",
    goal: "探索展期收益与动量复合因子",
    datasetVersion: "774d4eb912345678",
    holdoutBegin: "2026-01-01",
    trialBudget: 25,
    trialsUsed: 25,
    status: "completed",
    createdMs: now,
    updatedMs: now,
  });
  const reopened = create(ResearchSessionSummarySchema, {
    ...exhausted,
    id: "rs-reopened-2",
    trialsUsed: 0,
    status: "active",
  });
  const runners = [
    {
      id: "codex" as const,
      name: "Codex",
      available: true,
      mcpConfigured: true,
      executable: "/usr/local/bin/codex",
    },
  ];
  const aiStart = vi.fn().mockImplementation(async params => {
    const started = {
      topicId: params.topic.id,
      runnerId: "codex" as const,
      runnerName: "Codex",
      model: params.model || "",
      state: "running" as const,
      pid: 5150,
      startedMs: Date.now(),
      finishedMs: 0,
      exitCode: null,
      logPath: "/tmp/ai-reopen.log",
      lastLine: "",
      error: "",
    };
    return { runners, runs: [started], started };
  });

  vi.mocked(lab).mockReset();
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listResearchSessions") {
      return create(ResearchSessionsSchema, { sessions: [exhausted] }) as never;
    }
    if (operation?.case === "getResearchSession") {
      const target = operation.value.sessionId === reopened.id ? reopened : exhausted;
      return create(ResearchSessionDetailSchema, { session: target }) as never;
    }
    if (operation?.case === "createResearchSession") {
      return reopened as never;
    }
    throw new Error(`unexpected call: ${String(operation?.case)}`);
  });

  vi.stubGlobal("asterionDesktop", {
    mcpStatus: vi.fn().mockResolvedValue([
      {
        id: "codex",
        name: "Codex",
        configPath: "/home/test/.codex/config.toml",
        detected: true,
        state: "configured",
        error: "",
      },
    ]),
    aiState: vi.fn().mockResolvedValue({ runners, runs: [] }),
    aiModels: vi.fn().mockResolvedValue([
      { id: "gpt-5.4@medium", label: "GPT-5.4 (Medium)" },
      { id: "gpt-5.4@xhigh", label: "GPT-5.4 (XHigh)" },
    ]),
    aiStart,
    aiStop: vi.fn().mockResolvedValue({ runners, runs: [] }),
    aiOpenLog: vi.fn().mockResolvedValue(undefined),
    openLogs: vi.fn().mockResolvedValue(undefined),
  });

  try {
    render(<AutoResearch {...makeContext()} />);

    // Exhausted topic in list shows Reopen instead of Start
    expect(await screen.findByRole("button", { name: "重开" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "启动" })).toBeNull();

    // Open detail: replaces Start with Reopen, hides Reset/Resume, and freezes constellation animation
    fireEvent.click(screen.getByText("黑色与有色截面展期动量融合"));
    const detailReopen = await screen.findByRole("button", { name: "重开" });
    expect(screen.queryByRole("button", { name: "启动" })).toBeNull();
    expect(screen.queryByRole("button", { name: "恢复" })).toBeNull();
    expect(document.querySelectorAll("animateMotion").length).toBe(0);

    // Stale bare Codex slug is dropped once effort-expanded models load, leaving no phantom option
    const modelSelect = await screen.findByLabelText("AI 模型");
    await waitFor(() => expect(within(modelSelect).getByText("GPT-5.4 (XHigh)")).toBeTruthy());
    expect(within(modelSelect).queryByRole("option", { name: "gpt-5.4" })).toBeNull();
    fireEvent.change(modelSelect, {
      target: { value: "gpt-5.4@xhigh" },
    });

    fireEvent.click(detailReopen);
    await waitFor(() =>
      expect(lab).toHaveBeenCalledWith({
        case: "createResearchSession",
        value: {
          title: exhausted.title,
          goal: exhausted.goal,
          datasetVersion: exhausted.datasetVersion,
          holdoutBegin: exhausted.holdoutBegin,
          trialBudget: 25,
        },
      }),
    );
    await waitFor(() =>
      expect(aiStart).toHaveBeenCalledWith(
        expect.objectContaining({
          runnerId: "codex",
          model: "gpt-5.4@xhigh",
          topic: expect.objectContaining({ id: "rs-reopened-2", trialsUsed: 0, trialBudget: 25 }),
        }),
      ),
    );
  } finally {
    vi.unstubAllGlobals();
  }
});

test("extractHandoffs emits only clockwise pipeline and graveyard feedback arcs without diagonal artifacts", () => {
  const seatRoles = new Map([
    ["thinker", "thinker" as const],
    ["barrier", "barrier" as const],
    ["builder", "builder" as const],
    ["redteam", "red_team" as const],
  ]);
  const hyps = [
    create(ResearchHypothesisSchema, { id: "H-1", createdMs: 100n }),
    create(ResearchHypothesisSchema, { id: "H-pass", createdMs: 120n }),
    // Deriving from a non-rejected parent must not be misattributed to an unrelated rejection
    create(ResearchHypothesisSchema, { id: "H-child", parentId: "H-pass", createdMs: 420n }),
    create(ResearchHypothesisSchema, { id: "H-2", createdMs: 500n }),
  ];
  const events = [
    // Unrelated session-level notes interleaved across parallel roles must not create diagonal links
    create(ResearchEventSchema, { id: 1n, seat: "redteam", hypothesisId: "", timeMs: 110n }),
    create(ResearchEventSchema, { id: 2n, seat: "barrier", hypothesisId: "H-1", timeMs: 200n }),
    create(ResearchEventSchema, { id: 3n, seat: "builder", hypothesisId: "H-1", timeMs: 300n }),
    // Late barrier note on H-1 after builder started must not regress H-1 or link barrier <-> red_team
    create(ResearchEventSchema, { id: 4n, seat: "barrier", hypothesisId: "H-1", timeMs: 350n }),
    create(ResearchEventSchema, {
      id: 5n,
      seat: "redteam",
      hypothesisId: "H-1",
      accepted: false,
      timeMs: 400n,
    }),
    create(ResearchEventSchema, { id: 6n, seat: "barrier", hypothesisId: "", timeMs: 450n }),
    create(ResearchEventSchema, { id: 7n, seat: "barrier", hypothesisId: "H-2", timeMs: 600n }),
  ];
  const seats = [
    create(ResearchSeatSchema, {
      seat: "thinker",
      role: "thinker",
      state: "working",
      hypothesisId: "",
      updatedMs: 480n,
    }),
  ];

  expect(extractHandoffs(events, seats, hyps, seatRoles)).toEqual([
    { from: "thinker", to: "barrier" },
    { from: "red_team", to: "thinker" },
    { from: "builder", to: "red_team" },
    { from: "barrier", to: "builder" },
  ]);

  // Passing parent derivation alone (without an unparented post-rejection wave) emits no false graveyard arc
  expect(
    extractHandoffs(
      events.filter(ev => ev.hypothesisId !== "H-2"),
      seats,
      hyps.filter(h => h.id !== "H-2"),
      seatRoles,
    ),
  ).toEqual([
    { from: "builder", to: "red_team" },
    { from: "barrier", to: "builder" },
    { from: "thinker", to: "barrier" },
  ]);
});

test("retries model discovery after an empty response and keeps runner preference when creating a topic", async () => {
  localStorage.clear();
  localStorage.setItem("asterion.preferences", JSON.stringify({ aiRunner: "claude" }));
  vi.mocked(lab).mockReset();
  const createdTopic = create(ResearchSessionSummarySchema, {
    id: "rs-new-pref",
    title: "新课题",
    datasetVersion: "abcdef1234567890",
    trialBudget: 25,
    status: "active",
  });
  vi.mocked(lab).mockImplementation(async op => {
    if (op?.case === "listResearchSessions")
      return create(ResearchSessionsSchema, { sessions: [] }) as never;
    if (op?.case === "createResearchSession") return createdTopic as never;
    if (op?.case === "getResearchSession")
      return create(ResearchSessionDetailSchema, { session: createdTopic }) as never;
    return {} as never;
  });
  const aiModels = vi
    .fn()
    .mockImplementation(async (id: string) =>
      id === "antigravity"
        ? aiModels.mock.calls.filter(c => c[0] === "antigravity").length === 1
          ? []
          : [{ id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" }]
        : [],
    );
  const runners = [
    {
      id: "claude" as const,
      name: "Claude Code",
      available: true,
      mcpConfigured: true,
      executable: "/bin/claude",
    },
    {
      id: "antigravity" as const,
      name: "Antigravity",
      available: true,
      mcpConfigured: true,
      executable: "/bin/agy",
    },
  ];
  const aiStart = vi.fn().mockResolvedValue({
    runners,
    runs: [
      {
        topicId: "rs-new-pref",
        runnerId: "antigravity",
        runnerName: "Antigravity",
        model: "gemini-4-neon-high",
        state: "running",
        pid: 123,
        startedMs: Date.now(),
        finishedMs: 0,
        exitCode: null,
        logPath: "/tmp/ai.log",
        lastLine: "",
        error: "",
      },
    ],
  });
  vi.stubGlobal("asterionDesktop", {
    aiState: vi.fn().mockResolvedValue({ runners, runs: [] }),
    aiModels,
    aiStart,
    mcpStatus: vi.fn().mockResolvedValue([{ id: "claude", state: "configured", detected: true }]),
  });
  try {
    render(<AutoResearch {...makeContext()} />);
    await waitFor(() => expect(aiModels).toHaveBeenCalledWith("claude"));
    fireEvent.click(await screen.findByRole("button", { name: "新建课题" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("课题主题"), { target: { value: "新课题" } });
    // First switch to antigravity returns [] -> must NOT be permanently cached as loaded.
    fireEvent.change(within(dialog).getByLabelText("AI 启动器"), {
      target: { value: "antigravity" },
    });
    await waitFor(() =>
      expect(aiModels.mock.calls.filter(c => c[0] === "antigravity")).toHaveLength(1),
    );
    // Switch away and back -> retries aiModels("antigravity") and populates the model option.
    fireEvent.change(within(dialog).getByLabelText("AI 启动器"), { target: { value: "claude" } });
    fireEvent.change(within(dialog).getByLabelText("AI 启动器"), {
      target: { value: "antigravity" },
    });
    const modelSelect = within(dialog).getByLabelText("AI 模型");
    await waitFor(() => expect(within(modelSelect).getByText("Gemini 4 Neon (High)")).toBeTruthy());
    fireEvent.change(modelSelect, { target: { value: "gemini-4-neon-high" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "创建并启动" }));
    await waitFor(() => expect(aiStart).toHaveBeenCalled());
    const saved = JSON.parse(localStorage.getItem("asterion.preferences") ?? "{}");
    expect(saved.aiRunner).toBe("antigravity");
    expect(saved.aiModels?.antigravity).toBe("gemini-4-neon-high");
  } finally {
    vi.unstubAllGlobals();
  }
});
