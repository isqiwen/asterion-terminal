import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { lab } from "../../src/bridge/lab";
import type {
  ResearchEvent,
  ResearchHypothesis,
  ResearchSessionDetail,
  ResearchSessionSummary,
} from "../../src/generated/asterion/lab_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useSequentialPoll, useWorkspaceActive } from "../../src/host/polling";
import { getLocale, type MessageValues, translate } from "../../src/i18n";
import { backdropDismiss, useModalDialog } from "../../src/ui/dialog";
import { StatusBadge, type Tone } from "../../src/ui/StatusBadge";
import { Tag } from "../../src/ui/Tag";
import "./auto-research.css";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

const POLL_MS = 2500;

function buildAiBrief(session: ResearchSessionSummary): string {
  const remaining = Math.max(0, session.trialBudget - session.trialsUsed);
  const english = getLocale() === "en-US";
  if (english) {
    return [
      `Continue Asterion Lab research session \`${session.id}\` (${session.title}) via the \`asterion-lab\` MCP server.`,
      session.goal ? `Goal: ${session.goal}` : "",
      `Pinned dataset_version: ${session.datasetVersion}`,
      session.holdoutBegin
        ? `Sealed holdout_begin: ${session.holdoutBegin} (keep all exploration strictly before this date; use allow_holdout=true only for final lab_red_team_audit).`
        : "",
      `Trial budget: ${session.trialsUsed}/${session.trialBudget} used (${remaining} remaining).`,
      `Workflow: call ledger_search_graveyard first, update seat states via ledger_update_seat, advance hypotheses through Thinker -> Barrier (lab_barrier_check) -> Builder (lab_run_backtest / lab_run_sweep) -> Red Team (lab_red_team_audit), and record every rejected idea in Graveyard with failure_tags.`,
    ]
      .filter(Boolean)
      .join("\n");
  }
  return [
    `通过 \`asterion-lab\` MCP 接入并推进研究会话 \`${session.id}\`（${session.title}）。`,
    session.goal ? `研究目标：${session.goal}` : "",
    `固定数据版本：${session.datasetVersion}`,
    session.holdoutBegin
      ? `留出封存边界：${session.holdoutBegin}（所有探索任务必须严格早于该日期，仅最终红队审计允许传 allow_holdout=true）。`
      : "",
    `试错预算：已用 ${session.trialsUsed} / ${session.trialBudget}（剩余 ${remaining} 次）。`,
    `流程要求：先查 ledger_search_graveyard 避开历史死路，通过 ledger_update_seat 实时上报席位状态，严格按 Thinker → Barrier（lab_barrier_check）→ Builder（lab_run_backtest / lab_run_sweep）→ Red Team（lab_red_team_audit）推进，所有证伪假设必须带 failure_tags 写入墓地。`,
  ]
    .filter(Boolean)
    .join("\n");
}

const FUNNEL_STAGES = [
  "proposed",
  "screening",
  "building",
  "red_team",
  "candidate",
  "rejected",
] as const;

type StageKey = (typeof FUNNEL_STAGES)[number];
type StageFilter = "all" | "active" | StageKey;
type FeedFilter = "all" | "checker" | "hub";

function stageLabel(stage: string): string {
  switch (stage) {
    case "proposed":
      return t("提案");
    case "screening":
      return t("筛查");
    case "building":
      return t("构建");
    case "red_team":
      return t("红队");
    case "candidate":
      return t("候选");
    case "rejected":
      return t("墓地");
    default:
      return stage;
  }
}

function stageTone(stage: string): Tone {
  if (stage === "candidate") return "ok";
  if (stage === "rejected") return "danger";
  if (stage === "screening" || stage === "building" || stage === "red_team") return "attention";
  return "neutral";
}

function sessionStatusLabel(status: string): string {
  if (status === "active") return t("进行中");
  if (status === "paused") return t("已暂停");
  if (status === "completed") return t("已完成");
  return status;
}

function sessionStatusTone(status: string): Tone {
  if (status === "active") return "ok";
  if (status === "paused") return "attention";
  return "neutral";
}

function formatClock(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "--:--:--";
  const d = new Date(n);
  return d.toLocaleTimeString(undefined, { hour12: false });
}

function formatRelative(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "";
  const sec = Math.max(0, Math.floor((Date.now() - n) / 1000));
  if (sec < 60) return t("{n}s 前", { n: sec });
  const min = Math.floor(sec / 60);
  if (min < 60) return t("{n}m 前", { n: min });
  const hr = Math.floor(min / 60);
  return t("{n}h 前", { n: hr });
}

const METRIC_PRIORITY = [
  "dsr",
  "sharpe",
  "oos_sharpe",
  "pbo",
  "icir",
  "total_return",
  "max_drawdown",
  "calmar",
] as const;

function orderedMetrics(metrics: Record<string, number>): [string, number][] {
  const rank = (key: string) => {
    const idx = METRIC_PRIORITY.indexOf(key as (typeof METRIC_PRIORITY)[number]);
    return idx === -1 ? METRIC_PRIORITY.length : idx;
  };
  return Object.entries(metrics)
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .slice(0, 4);
}

function formatMetricBadge(key: string, value: number): string {
  if (key === "total_return" || key === "max_drawdown") {
    return `${key === "total_return" ? "RET" : "DD"} ${(value * 100).toFixed(1)}%`;
  }
  const labels: Record<string, string> = {
    dsr: "DSR",
    sharpe: "SR",
    oos_sharpe: "OOS",
    pbo: "PBO",
    icir: "ICIR",
    calmar: "CAL",
  };
  return `${labels[key] ?? key.toUpperCase()} ${value.toFixed(2)}`;
}

function NewSessionDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (session: ResearchSessionSummary) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [title, setTitle] = useState("");
  const [goal, setGoal] = useState("");
  const [holdoutBegin, setHoldoutBegin] = useState("");
  const [trialBudget, setTrialBudget] = useState("50");
  const [saving, setSaving] = useState(false);
  const acted = useActionError();

  useModalDialog(ref, true);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const cleanTitle = title.trim();
    if (!cleanTitle) {
      acted.fail(new Error(t("请填写研究主题")));
      return;
    }
    const budget = Number.parseInt(trialBudget, 10);
    if (!Number.isFinite(budget) || budget < 1) {
      acted.fail(new Error(t("试错预算须为正整数")));
      return;
    }
    setSaving(true);
    let created: ResearchSessionSummary | null = null;
    const ok = await acted.attempt(async () => {
      created = await lab({
        case: "createResearchSession",
        value: {
          title: cleanTitle,
          goal: goal.trim(),
          datasetVersion: "",
          holdoutBegin: holdoutBegin.trim(),
          trialBudget: budget,
          sessionId: "",
        },
      });
    });
    setSaving(false);
    if (ok && created) onCreated(created);
  };

  return (
    <dialog
      ref={ref}
      className="auto-dialog"
      aria-labelledby="auto-new-session-title"
      onCancel={event => {
        event.preventDefault();
        if (!saving) onClose();
      }}
      onClick={backdropDismiss(onClose, saving)}
    >
      <h2 id="auto-new-session-title">{t("新建研究会话")}</h2>
      <form className="auto-dialog-form" onSubmit={event => void submit(event)}>
        <label className="auto-dialog-field">
          {t("研究主题")}
          <input
            type="text"
            required
            placeholder={t("例如：黑色系展期动量探索")}
            value={title}
            onChange={e => setTitle(e.target.value)}
          />
        </label>
        <label className="auto-dialog-field">
          {t("研究目标")}
          <input
            type="text"
            placeholder={t("目标品种、周期与假设方向（可选）")}
            value={goal}
            onChange={e => setGoal(e.target.value)}
          />
        </label>
        <div className="auto-dialog-grid">
          <label className="auto-dialog-field">
            {t("留出封存起始日")}
            <input
              type="text"
              placeholder="YYYY-MM-DD"
              value={holdoutBegin}
              onChange={e => setHoldoutBegin(e.target.value)}
            />
          </label>
          <label className="auto-dialog-field">
            {t("试错预算")}
            <input
              type="number"
              min={1}
              max={10000}
              value={trialBudget}
              onChange={e => setTrialBudget(e.target.value)}
            />
          </label>
        </div>
        <ActionError error={acted.error} />
        <div className="auto-dialog-actions">
          <button type="button" disabled={saving} onClick={onClose}>
            {t("取消")}
          </button>
          <button type="submit" className="primary" disabled={saving}>
            {t("创建会话")}
          </button>
        </div>
      </form>
    </dialog>
  );
}

// Read-only real-time observatory for external AI research sessions running against Lab.
export function AutoResearch(context: TerminalContext) {
  const [sessions, setSessions] = useState<ResearchSessionSummary[] | null>(null);
  const [selectedId, setSelectedId] = useState<string>("");
  const [detail, setDetail] = useState<ResearchSessionDetail | null>(null);
  const [stageFilter, setStageFilter] = useState<StageFilter>("all");
  const [feedFilter, setFeedFilter] = useState<FeedFilter>("all");
  const [search, setSearch] = useState("");
  const [selectedHypId, setSelectedHypId] = useState<string>("");
  const [creating, setCreating] = useState(false);
  const [updatingStatus, setUpdatingStatus] = useState(false);
  const [copiedPrompt, setCopiedPrompt] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [mcpConfigured, setMcpConfigured] = useState<boolean | null>(() =>
    typeof window.asterionDesktop?.mcpStatus === "function" ? null : false,
  );
  const workspaceActive = useWorkspaceActive();
  const acted = useActionError();

  useEffect(() => {
    const readStatus = window.asterionDesktop?.mcpStatus;
    if (typeof readStatus !== "function") {
      setMcpConfigured(false);
      return;
    }
    if (!workspaceActive) return;
    let active = true;
    const check = () => {
      void readStatus()
        .then(clients => {
          if (active) setMcpConfigured(clients.some(client => client.state === "configured"));
        })
        .catch(() => {
          if (active) setMcpConfigured(false);
        });
    };
    check();
    window.addEventListener("focus", check);
    return () => {
      active = false;
      window.removeEventListener("focus", check);
    };
  }, [workspaceActive]);

  const needsMcpSetup = mcpConfigured === false;

  const refresh = useCallback(
    async (isActive: () => boolean) => {
      try {
        const listed = await lab({ case: "listResearchSessions", value: { limit: 50 } });
        if (!isActive()) return false;
        setSessions(listed.sessions);
        acted.clear();
        const nextId =
          selectedId && listed.sessions.some(s => s.id === selectedId)
            ? selectedId
            : (listed.sessions[0]?.id ?? "");
        if (nextId !== selectedId) setSelectedId(nextId);
        if (!nextId) {
          setDetail(null);
          return true;
        }
        const loaded = await lab({
          case: "getResearchSession",
          value: { sessionId: nextId, eventLimit: 120 },
        });
        if (!isActive()) return false;
        setDetail(loaded);
        return true;
      } catch (error) {
        if (!isActive()) return false;
        acted.fail(error);
        return true;
      }
    },
    [selectedId, acted],
  );

  useSequentialPoll(refresh, POLL_MS, true, [selectedId, reloadNonce]);

  useEffect(() => {
    if (!copiedPrompt) return;
    const timer = window.setTimeout(() => setCopiedPrompt(false), 1800);
    return () => window.clearTimeout(timer);
  }, [copiedPrompt]);

  const session = detail?.session ?? sessions?.find(s => s.id === selectedId) ?? null;

  const copyPrompt = async () => {
    if (!session) return;
    try {
      await navigator.clipboard.writeText(buildAiBrief(session));
      setCopiedPrompt(true);
    } catch {
      /* Clipboard may be unavailable in headless contexts. */
    }
  };

  const changeStatus = async (status: "active" | "paused" | "completed") => {
    if (!session) return;
    setUpdatingStatus(true);
    const ok = await acted.attempt(async () => {
      await lab({
        case: "updateResearchSessionStatus",
        value: { sessionId: session.id, status },
      });
    });
    setUpdatingStatus(false);
    if (ok) setReloadNonce(n => n + 1);
  };

  const handleCreated = (created: ResearchSessionSummary) => {
    setCreating(false);
    setSelectedId(created.id);
    setSelectedHypId("");
    setReloadNonce(n => n + 1);
  };

  const latestChecker = useMemo<ResearchEvent | null>(() => {
    if (!detail) return null;
    return detail.events.find(ev => ev.kind === "checker" || ev.kind === "verdict") ?? null;
  }, [detail]);

  const filteredHypotheses = useMemo<ResearchHypothesis[]>(() => {
    if (!detail) return [];
    const q = search.trim().toLowerCase();
    return detail.hypotheses.filter(h => {
      if (stageFilter === "active") {
        if (h.stage === "candidate" || h.stage === "rejected") return false;
      } else if (stageFilter !== "all" && h.stage !== stageFilter) {
        return false;
      }
      if (!q) return true;
      const hay = [
        h.id,
        h.title,
        h.family,
        h.thesis,
        h.verdictReason,
        h.moduleRef,
        ...h.failureTags,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [detail, stageFilter, search]);

  const filteredEvents = useMemo<ResearchEvent[]>(() => {
    if (!detail) return [];
    if (feedFilter === "checker") {
      return detail.events.filter(ev => ev.kind === "checker" || ev.kind === "verdict");
    }
    if (feedFilter === "hub") {
      return detail.events.filter(ev => ev.kind === "hub" || ev.kind === "note");
    }
    return detail.events;
  }, [detail, feedFilter]);

  const openArtifact = (item: { runId?: string; sweepId?: string; factorId?: string }) => {
    if (item.sweepId) {
      context.navigate("workspace.lab-runs", { params: { sweep: item.sweepId } });
    } else if (item.runId) {
      context.navigate("workspace.lab-runs", { params: { run: item.runId } });
    } else if (item.factorId) {
      context.navigate("workspace.lab-factors", { params: { factorResult: item.factorId } });
    }
  };

  const toggleFunnelStage = (stage: StageKey) => {
    setStageFilter(prev => (prev === stage ? "all" : stage));
  };

  if (sessions !== null && sessions.length === 0) {
    return (
      <section className="auto-research" aria-label={t("自动研究")}>
        <ActionError error={acted.error} />
        <div className="auto-empty">
          <p className="auto-empty-status">{t("尚无 AI 自动研究会话")}</p>
          <div className="auto-empty-actions">
            <button type="button" className="primary" onClick={() => setCreating(true)}>
              {t("新建会话")}
            </button>
            {needsMcpSetup && (
              <button type="button" onClick={() => context.openSettings("lab")}>
                {t("MCP 接入设置")}
              </button>
            )}
          </div>
        </div>
        {creating && (
          <NewSessionDialog onClose={() => setCreating(false)} onCreated={handleCreated} />
        )}
      </section>
    );
  }

  const budgetRatio =
    session && session.trialBudget > 0 ? Math.min(1, session.trialsUsed / session.trialBudget) : 0;
  const budgetTone = budgetRatio >= 1 ? "danger" : budgetRatio >= 0.75 ? "attention" : "ok";
  const maxStageCount = session
    ? Math.max(1, ...FUNNEL_STAGES.map(stage => session.stageCounts[stage] ?? 0))
    : 1;
  const isLive = Boolean(session && session.status === "active" && session.seatsActive > 0);

  return (
    <section className="auto-research" aria-label={t("自动研究")}>
      <ActionError error={acted.error} />

      {session && (
        <>
          {/* Top telemetry bar */}
          <header className="auto-head">
            <div className="auto-head-left">
              <select
                className="auto-session-select"
                aria-label={t("研究会话")}
                value={selectedId}
                onChange={e => {
                  setSelectedId(e.target.value);
                  setSelectedHypId("");
                }}
              >
                {(sessions ?? []).map(item => (
                  <option key={item.id} value={item.id}>
                    {item.title} ({item.id})
                  </option>
                ))}
              </select>
              <StatusBadge tone={sessionStatusTone(session.status)}>
                {sessionStatusLabel(session.status)}
              </StatusBadge>
              <span className="auto-meta-pill" title={session.datasetVersion}>
                {t("版本")} <strong>{session.datasetVersion.slice(0, 8)}</strong>
              </span>
              {session.holdoutBegin && (
                <span className="auto-meta-pill">
                  {t("留出封存")} <strong>≥ {session.holdoutBegin}</strong>
                </span>
              )}
              <span className="auto-live-indicator">
                <span className="auto-live-dot" data-live={isLive ? "true" : "false"} />
                {isLive ? "LIVE" : formatRelative(session.updatedMs)}
              </span>
              <div className="auto-head-actions">
                <button type="button" onClick={() => setCreating(true)}>
                  {t("新建会话")}
                </button>
                <button type="button" onClick={() => void copyPrompt()}>
                  {copiedPrompt ? t("已复制") : t("复制给 AI")}
                </button>
                {session.status === "active" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("paused")}
                  >
                    {t("暂停")}
                  </button>
                )}
                {session.status === "paused" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("active")}
                  >
                    {t("恢复")}
                  </button>
                )}
                {session.status !== "completed" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("completed")}
                  >
                    {t("结束")}
                  </button>
                )}
                {needsMcpSetup && (
                  <button
                    type="button"
                    className="lab-link"
                    onClick={() => context.openSettings("lab")}
                  >
                    {t("MCP 接入")}
                  </button>
                )}
              </div>
            </div>

            <div className="auto-kpis">
              <div className="auto-budget">
                <div className="auto-budget-row">
                  <span>{t("试错预算")}</span>
                  <strong>
                    {session.trialsUsed} / {session.trialBudget}
                  </strong>
                </div>
                <div className="auto-budget-track">
                  <div
                    className="auto-budget-fill"
                    data-tone={budgetTone}
                    style={{ width: `${Math.round(budgetRatio * 100)}%` }}
                  />
                </div>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value">
                  {session.seatsActive}
                  <span className="auto-kpi-sub">/ {session.seatsTotal}</span>
                </span>
                <span className="auto-kpi-label">{t("活跃席位")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value" data-tone="ok">
                  {session.stageCounts.candidate ?? 0}
                </span>
                <span className="auto-kpi-label">{t("候选策略")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value" data-tone="danger">
                  {session.stageCounts.rejected ?? 0}
                </span>
                <span className="auto-kpi-label">{t("证伪墓地")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value">
                  {session.checkerAccepted}
                  <span className="auto-kpi-sub">/ {session.checkerRejected}</span>
                </span>
                <span className="auto-kpi-label">{t("通过 / 驳回")}</span>
              </div>
            </div>
          </header>

          {/* Live Fleet & Hypothesis Funnel */}
          <div className="auto-fleet">
            <div className="auto-seats-grid" aria-label={t("代理席位")}>
              {detail && detail.seats.length > 0 ? (
                detail.seats.map(seat => (
                  <div
                    key={seat.seat}
                    className="auto-seat-card"
                    data-state={seat.state}
                    title={seat.task || undefined}
                  >
                    <div className="auto-seat-head">
                      <span className="auto-seat-name">
                        <span className="auto-seat-dot" data-state={seat.state} />
                        {seat.seat}
                      </span>
                      <span className="auto-seat-role">{seat.role.replace("_", " ")}</span>
                    </div>
                    <span className="auto-seat-task">
                      {seat.hypothesisId ? `${seat.hypothesisId} · ` : ""}
                      {seat.task || seat.state}
                    </span>
                  </div>
                ))
              ) : (
                <div className="auto-seat-empty">{t("暂无在线席位")}</div>
              )}
            </div>

            <div className="auto-core">
              <div className="auto-core-ring" data-active={isLive ? "true" : "false"}>
                <span className="auto-core-title">LAB</span>
                <span className="auto-core-sub">CHECKER</span>
              </div>
              {latestChecker && (
                <button
                  type="button"
                  className="auto-core-verdict"
                  data-accepted={
                    latestChecker.accepted === undefined
                      ? undefined
                      : latestChecker.accepted
                        ? "true"
                        : "false"
                  }
                  onClick={() => openArtifact(latestChecker)}
                  title={latestChecker.summary}
                >
                  {latestChecker.accepted === true
                    ? "✓"
                    : latestChecker.accepted === false
                      ? "✕"
                      : "·"}{" "}
                  {latestChecker.hypothesisId ||
                    latestChecker.runId ||
                    latestChecker.factorId ||
                    latestChecker.seat}{" "}
                  · {formatRelative(latestChecker.timeMs)}
                </button>
              )}
            </div>

            <div className="auto-funnel" aria-label={t("假设漏斗")}>
              {FUNNEL_STAGES.map(stage => {
                const count = session.stageCounts[stage] ?? 0;
                const pct = count > 0 ? Math.max(8, Math.round((count / maxStageCount) * 100)) : 0;
                return (
                  <button
                    key={stage}
                    type="button"
                    className="auto-funnel-row"
                    aria-pressed={stageFilter === stage}
                    onClick={() => toggleFunnelStage(stage)}
                  >
                    <span className="auto-funnel-label">{stageLabel(stage)}</span>
                    <span className="auto-funnel-bar">
                      <span
                        className="auto-funnel-fill"
                        data-stage={stage}
                        style={{ width: `${pct}%` }}
                      />
                    </span>
                    <span className="auto-funnel-count">{count}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Lower split deck: Hypotheses & Graveyard + Checker/Hub live stream */}
          <div className="auto-deck">
            <div className="auto-pane">
              <div className="auto-pane-bar">
                <div className="auto-pane-tabs" role="group" aria-label={t("假设筛选")}>
                  {(
                    [
                      ["all", t("全部")],
                      ["candidate", t("候选")],
                      ["active", t("进行中")],
                      ["rejected", t("墓地")],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className="auto-tab"
                      aria-pressed={stageFilter === key}
                      onClick={() => setStageFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <input
                  type="search"
                  className="auto-search"
                  aria-label={t("搜索假设与失败标签")}
                  placeholder={t("搜索假设 / 标签...")}
                  value={search}
                  onChange={e => setSearch(e.target.value)}
                />
              </div>

              <div className="auto-pane-scroll">
                {filteredHypotheses.length > 0 ? (
                  <table className="auto-table">
                    <thead>
                      <tr>
                        <th>ID</th>
                        <th>{t("假设")}</th>
                        <th>{t("阶段")}</th>
                        <th>{t("核心指标")}</th>
                        <th>{t("报告 / 证伪标签")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredHypotheses.map(h => {
                        const expanded = selectedHypId === h.id;
                        const metricEntries = orderedMetrics(h.metrics);
                        return (
                          <Fragment key={h.id}>
                            <tr
                              className="auto-hyp-row"
                              data-selected={expanded ? "true" : "false"}
                              onClick={() => setSelectedHypId(expanded ? "" : h.id)}
                            >
                              <td>
                                <span className="auto-hyp-id">{h.id}</span>
                                {h.parentId && (
                                  <span className="auto-hyp-parent">↳ {h.parentId}</span>
                                )}
                              </td>
                              <td title={h.verdictReason || h.thesis || undefined}>
                                <span className="auto-hyp-title">{h.title}</span>
                                {h.family && <span className="auto-hyp-family">{h.family}</span>}
                              </td>
                              <td>
                                <StatusBadge tone={stageTone(h.stage)}>
                                  {stageLabel(h.stage)}
                                </StatusBadge>
                              </td>
                              <td>
                                <div className="auto-metrics-cell">
                                  {metricEntries.length > 0
                                    ? metricEntries.map(([k, v]) => (
                                        <span key={k}>{formatMetricBadge(k, v)}</span>
                                      ))
                                    : "—"}
                                </div>
                              </td>
                              <td>
                                <div className="auto-links-cell" onClick={e => e.stopPropagation()}>
                                  {h.failureTags.map(tag => (
                                    <Tag key={tag} danger>
                                      {tag}
                                    </Tag>
                                  ))}
                                  {h.factorId && (
                                    <button
                                      type="button"
                                      className="lab-link"
                                      onClick={() =>
                                        context.navigate("workspace.lab-factors", {
                                          params: { factorResult: h.factorId },
                                        })
                                      }
                                    >
                                      {t("因子报告")}
                                    </button>
                                  )}
                                  {h.runId && (
                                    <button
                                      type="button"
                                      className="lab-link"
                                      onClick={() =>
                                        context.navigate("workspace.lab-runs", {
                                          params: { run: h.runId },
                                        })
                                      }
                                    >
                                      {t("回测")}
                                    </button>
                                  )}
                                  {h.sweepId && (
                                    <button
                                      type="button"
                                      className="lab-link"
                                      onClick={() =>
                                        context.navigate("workspace.lab-runs", {
                                          params: { sweep: h.sweepId },
                                        })
                                      }
                                    >
                                      {t("扫描")}
                                    </button>
                                  )}
                                </div>
                              </td>
                            </tr>
                            {expanded && (
                              <tr className="auto-detail-row">
                                <td colSpan={5}>
                                  <div className="auto-detail-block">
                                    {h.thesis && (
                                      <div className="auto-detail-line">
                                        <span className="auto-detail-key">{t("逻辑")}</span>
                                        <span className="auto-detail-val">{h.thesis}</span>
                                      </div>
                                    )}
                                    {h.verdictReason && (
                                      <div className="auto-detail-line">
                                        <span className="auto-detail-key">{t("裁决")}</span>
                                        <span className="auto-detail-val">{h.verdictReason}</span>
                                      </div>
                                    )}
                                    {h.moduleRef && (
                                      <div className="auto-detail-line">
                                        <span className="auto-detail-key">{t("源码")}</span>
                                        <span className="auto-detail-val">{h.moduleRef}</span>
                                      </div>
                                    )}
                                  </div>
                                </td>
                              </tr>
                            )}
                          </Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                ) : (
                  <div className="auto-pane-empty">{t("暂无匹配假设")}</div>
                )}
              </div>
            </div>

            <div className="auto-pane">
              <div className="auto-pane-bar">
                <div className="auto-pane-tabs" role="group" aria-label={t("事件筛选")}>
                  {(
                    [
                      ["all", t("全部事件")],
                      ["checker", t("Checker 验收")],
                      ["hub", t("Hub 动态")],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className="auto-tab"
                      aria-pressed={feedFilter === key}
                      onClick={() => setFeedFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="auto-pane-scroll">
                {filteredEvents.length > 0 ? (
                  <ul className="auto-event-list">
                    {filteredEvents.map(ev => {
                      const hasLink = Boolean(ev.runId || ev.sweepId || ev.factorId);
                      return (
                        <li key={String(ev.id)} className="auto-event-item">
                          <span className="auto-event-time">{formatClock(ev.timeMs)}</span>
                          <div className="auto-event-body">
                            <span className="auto-event-seat">{ev.seat}</span>
                            {ev.hypothesisId && <Tag>{ev.hypothesisId}</Tag>}
                            <span className="auto-event-summary">{ev.summary}</span>
                            {hasLink && (
                              <button
                                type="button"
                                className="lab-link"
                                onClick={() => openArtifact(ev)}
                              >
                                {ev.sweepId || ev.runId || ev.factorId}
                              </button>
                            )}
                          </div>
                          {ev.accepted !== undefined && (
                            <span
                              className="auto-event-verdict"
                              data-accepted={ev.accepted ? "true" : "false"}
                            >
                              {ev.accepted ? "accepted" : "rejected"}
                            </span>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <div className="auto-pane-empty">{t("暂无审验与协作事件")}</div>
                )}
              </div>
            </div>
          </div>
        </>
      )}
      {creating && (
        <NewSessionDialog onClose={() => setCreating(false)} onCreated={handleCreated} />
      )}
    </section>
  );
}
