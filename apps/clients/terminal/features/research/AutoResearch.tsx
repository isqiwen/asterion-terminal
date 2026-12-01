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
import { DeleteRecord } from "./LabParts";
import "./auto-research.css";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

const POLL_MS = 2500;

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
type TopicStatusFilter = "all" | "active" | "paused" | "completed";
type FeedFilter = "all" | "checker" | "hub";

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

function buildAiBrief(topic: ResearchSessionSummary): string {
  const remaining = Math.max(0, topic.trialBudget - topic.trialsUsed);
  const english = getLocale() === "en-US";
  if (english) {
    return [
      `Continue Asterion Lab research topic \`${topic.id}\` (${topic.title}) via the \`asterion-lab\` MCP server.`,
      topic.goal ? `Goal: ${topic.goal}` : "",
      `Pinned dataset_version: ${topic.datasetVersion}`,
      topic.holdoutBegin
        ? `Sealed holdout_begin: ${topic.holdoutBegin} (keep all exploration strictly before this date; use allow_holdout=true only for final lab_red_team_audit).`
        : "",
      `Trial budget: ${topic.trialsUsed}/${topic.trialBudget} used (${remaining} remaining).`,
      `Workflow: call ledger_search_graveyard first, update seat states via ledger_update_seat, advance hypotheses through Thinker -> Barrier (lab_barrier_check) -> Builder (lab_run_backtest / lab_run_sweep) -> Red Team (lab_red_team_audit), and record every rejected idea in Graveyard with failure_tags.`,
    ]
      .filter(Boolean)
      .join("\n");
  }
  return [
    `通过 \`asterion-lab\` MCP 接入并推进研究课题 \`${topic.id}\`（${topic.title}）。`,
    topic.goal ? `研究目标：${topic.goal}` : "",
    `固定数据版本：${topic.datasetVersion}`,
    topic.holdoutBegin
      ? `留出封存边界：${topic.holdoutBegin}（所有探索任务必须严格早于该日期，仅最终红队审计允许传 allow_holdout=true）。`
      : "",
    `试错预算：已用 ${topic.trialsUsed} / ${topic.trialBudget}（剩余 ${remaining} 次）。`,
    `流程要求：先查 ledger_search_graveyard 避开历史死路，通过 ledger_update_seat 实时上报席位状态，严格按 Thinker → Barrier（lab_barrier_check）→ Builder（lab_run_backtest / lab_run_sweep）→ Red Team（lab_red_team_audit）推进，所有证伪假设必须带 failure_tags 写入墓地。`,
  ]
    .filter(Boolean)
    .join("\n");
}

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

function topicStatusLabel(status: string): string {
  if (status === "active") return t("进行中");
  if (status === "paused") return t("已暂停");
  if (status === "completed") return t("已完成");
  return status;
}

function topicStatusTone(status: string): Tone {
  if (status === "active") return "ok";
  if (status === "paused") return "attention";
  return "neutral";
}

function budgetToneFor(ratio: number): "ok" | "attention" | "danger" {
  return ratio >= 1 ? "danger" : ratio >= 0.75 ? "attention" : "ok";
}

function formatClock(ms: bigint): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return "--:--:--";
  return new Date(n).toLocaleTimeString(undefined, { hour12: false });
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

function NewTopicDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (topic: ResearchSessionSummary) => void;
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
      acted.fail(new Error(t("请填写课题主题")));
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
      aria-labelledby="auto-new-topic-title"
      onCancel={event => {
        event.preventDefault();
        if (!saving) onClose();
      }}
      onClick={backdropDismiss(onClose, saving)}
    >
      <h2 id="auto-new-topic-title">{t("新建课题")}</h2>
      <form className="auto-dialog-form" onSubmit={event => void submit(event)}>
        <label className="auto-dialog-field">
          {t("课题主题")}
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
            {t("创建课题")}
          </button>
        </div>
      </form>
    </dialog>
  );
}

// Topic list <-> Topic detail observatory for external AI research running against Lab.
export function AutoResearch(context: TerminalContext) {
  const [topics, setTopics] = useState<ResearchSessionSummary[] | null>(null);
  const [openedId, setOpenedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ResearchSessionDetail | null>(null);
  const [topicStatusFilter, setTopicStatusFilter] = useState<TopicStatusFilter>("all");
  const [topicSearch, setTopicSearch] = useState("");
  const [stageFilter, setStageFilter] = useState<StageFilter>("all");
  const [feedFilter, setFeedFilter] = useState<FeedFilter>("all");
  const [search, setSearch] = useState("");
  const [selectedHypId, setSelectedHypId] = useState<string>("");
  const [creating, setCreating] = useState(false);
  const [updatingStatus, setUpdatingStatus] = useState(false);
  const [copiedId, setCopiedId] = useState<string>("");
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
        const listed = await lab({ case: "listResearchSessions", value: { limit: 100 } });
        if (!isActive()) return false;
        setTopics(listed.sessions);
        acted.clear();
        if (!openedId) {
          setDetail(null);
          return true;
        }
        if (!listed.sessions.some(item => item.id === openedId)) {
          setOpenedId(null);
          setDetail(null);
          return true;
        }
        const loaded = await lab({
          case: "getResearchSession",
          value: { sessionId: openedId, eventLimit: 120 },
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
    [openedId, acted],
  );

  useSequentialPoll(refresh, POLL_MS, true, [openedId, reloadNonce]);

  useEffect(() => {
    if (!copiedId) return;
    const timer = window.setTimeout(() => setCopiedId(""), 1800);
    return () => window.clearTimeout(timer);
  }, [copiedId]);

  const topic =
    openedId !== null ? (detail?.session ?? topics?.find(s => s.id === openedId) ?? null) : null;

  const copyPrompt = async (target: ResearchSessionSummary) => {
    try {
      await navigator.clipboard.writeText(buildAiBrief(target));
      setCopiedId(target.id);
    } catch {
      /* Clipboard may be unavailable in headless contexts. */
    }
  };

  const changeStatus = async (status: "active" | "paused" | "completed") => {
    if (!topic) return;
    setUpdatingStatus(true);
    const ok = await acted.attempt(async () => {
      await lab({
        case: "updateResearchSessionStatus",
        value: { sessionId: topic.id, status },
      });
    });
    setUpdatingStatus(false);
    if (ok) setReloadNonce(n => n + 1);
  };

  const deleteTopic = async (id: string) => {
    const ok = await acted.attempt(async () => {
      await lab({ case: "deleteResearchSession", value: { sessionId: id } });
    });
    if (!ok) return;
    setTopics(prev => (prev ? prev.filter(item => item.id !== id) : prev));
    if (openedId === id) {
      setOpenedId(null);
      setDetail(null);
      setSelectedHypId("");
    }
    setReloadNonce(n => n + 1);
  };

  const handleCreated = (created: ResearchSessionSummary) => {
    setCreating(false);
    setTopics(prev => [created, ...(prev ?? []).filter(item => item.id !== created.id)]);
    setOpenedId(created.id);
    setSelectedHypId("");
    setStageFilter("all");
    setFeedFilter("all");
    setSearch("");
    setReloadNonce(n => n + 1);
  };

  const openTopic = (id: string) => {
    setOpenedId(id);
    setDetail(null);
    setSelectedHypId("");
    setStageFilter("all");
    setFeedFilter("all");
    setSearch("");
  };

  const filteredTopics = useMemo<ResearchSessionSummary[]>(() => {
    if (!topics) return [];
    const q = topicSearch.trim().toLowerCase();
    return topics.filter(item => {
      if (topicStatusFilter !== "all" && item.status !== topicStatusFilter) return false;
      if (!q) return true;
      return `${item.id} ${item.title} ${item.goal} ${item.datasetVersion}`
        .toLowerCase()
        .includes(q);
    });
  }, [topics, topicStatusFilter, topicSearch]);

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

  // 1. Empty state
  if (topics !== null && topics.length === 0) {
    return (
      <section className="auto-research" aria-label={t("AI")}>
        <ActionError error={acted.error} />
        <div className="auto-empty">
          <p className="auto-empty-status">{t("尚无 AI 研究课题")}</p>
          <div className="auto-empty-actions">
            <button type="button" className="primary" onClick={() => setCreating(true)}>
              {t("新建课题")}
            </button>
            {needsMcpSetup && (
              <button type="button" onClick={() => context.openSettings("lab")}>
                {t("MCP 接入设置")}
              </button>
            )}
          </div>
        </div>
        {creating && (
          <NewTopicDialog onClose={() => setCreating(false)} onCreated={handleCreated} />
        )}
      </section>
    );
  }

  // 2. Topic list view
  if (openedId === null) {
    const activeCount = (topics ?? []).filter(item => item.status === "active").length;
    const pausedCount = (topics ?? []).filter(item => item.status === "paused").length;
    const completedCount = (topics ?? []).filter(item => item.status === "completed").length;

    return (
      <section className="auto-research" aria-label={t("AI")}>
        <ActionError error={acted.error} />
        <header className="auto-list-bar">
          <div className="auto-list-controls">
            <div className="auto-pane-tabs" role="group" aria-label={t("课题状态筛选")}>
              {(
                [
                  ["all", `${t("全部")} (${topics?.length ?? 0})`],
                  ["active", `${t("进行中")} (${activeCount})`],
                  ["paused", `${t("已暂停")} (${pausedCount})`],
                  ["completed", `${t("已完成")} (${completedCount})`],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className="auto-tab"
                  aria-pressed={topicStatusFilter === key}
                  onClick={() => setTopicStatusFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            <input
              type="search"
              className="auto-search"
              aria-label={t("搜索课题")}
              placeholder={t("搜索课题 / 目标...")}
              value={topicSearch}
              onChange={e => setTopicSearch(e.target.value)}
            />
          </div>
          <div className="auto-head-actions">
            {needsMcpSetup && (
              <button
                type="button"
                className="lab-link"
                onClick={() => context.openSettings("lab")}
              >
                {t("MCP 接入")}
              </button>
            )}
            <button type="button" className="primary" onClick={() => setCreating(true)}>
              {t("新建课题")}
            </button>
          </div>
        </header>

        <div className="auto-pane-scroll">
          {filteredTopics.length > 0 ? (
            <table className="auto-table" aria-label={t("研究课题")}>
              <thead>
                <tr>
                  <th>{t("课题")}</th>
                  <th>{t("状态")}</th>
                  <th>{t("席位")}</th>
                  <th>{t("试错预算")}</th>
                  <th>{t("候选 / 墓地")}</th>
                  <th>{t("版本 / 封存")}</th>
                  <th>{t("更新")}</th>
                  <th>{t("操作")}</th>
                </tr>
              </thead>
              <tbody>
                {filteredTopics.map(item => {
                  const ratio =
                    item.trialBudget > 0 ? Math.min(1, item.trialsUsed / item.trialBudget) : 0;
                  const live = item.status === "active" && item.seatsActive > 0;
                  const candidates = item.stageCounts.candidate ?? 0;
                  const rejected = item.stageCounts.rejected ?? 0;
                  return (
                    <tr key={item.id} className="auto-hyp-row" onClick={() => openTopic(item.id)}>
                      <td>
                        <div className="auto-topic-cell">
                          <div className="auto-topic-row-head">
                            <span className="auto-hyp-title">{item.title}</span>
                            <span className="auto-topic-id">{item.id}</span>
                          </div>
                          {item.goal && (
                            <span className="auto-topic-goal" title={item.goal}>
                              {item.goal}
                            </span>
                          )}
                        </div>
                      </td>
                      <td>
                        <span className="auto-status-cell">
                          <StatusBadge tone={topicStatusTone(item.status)}>
                            {topicStatusLabel(item.status)}
                          </StatusBadge>
                          {live && (
                            <span className="auto-live-indicator">
                              <span className="auto-live-dot" data-live="true" />
                              LIVE
                            </span>
                          )}
                        </span>
                      </td>
                      <td>
                        <span className="auto-num">
                          {item.seatsActive}
                          <span className="auto-num-muted"> / {item.seatsTotal}</span>
                        </span>
                      </td>
                      <td>
                        <div className="auto-budget-inline">
                          <span className="auto-budget-inline-val">
                            {item.trialsUsed} / {item.trialBudget}
                          </span>
                          <div className="auto-budget-track">
                            <div
                              className="auto-budget-fill"
                              data-tone={budgetToneFor(ratio)}
                              style={{ width: `${Math.round(ratio * 100)}%` }}
                            />
                          </div>
                        </div>
                      </td>
                      <td>
                        <span className="auto-num">
                          <span className={candidates > 0 ? "auto-num-ok" : "auto-num-muted"}>
                            {candidates}
                          </span>
                          <span className="auto-num-muted"> / </span>
                          <span className={rejected > 0 ? "auto-num-danger" : "auto-num-muted"}>
                            {rejected}
                          </span>
                        </span>
                      </td>
                      <td>
                        <span className="auto-topic-meta">
                          <span title={item.datasetVersion}>{item.datasetVersion.slice(0, 8)}</span>
                          {item.holdoutBegin && <span>≥ {item.holdoutBegin}</span>}
                        </span>
                      </td>
                      <td>
                        <span className="auto-num auto-num-muted">
                          {formatRelative(item.updatedMs)}
                        </span>
                      </td>
                      <td onClick={e => e.stopPropagation()}>
                        <div className="auto-row-actions">
                          <button
                            type="button"
                            className="lab-link"
                            onClick={() => void copyPrompt(item)}
                          >
                            {copiedId === item.id ? t("已复制") : t("复制给 AI")}
                          </button>
                          <DeleteRecord
                            name={item.title}
                            remove={() => void deleteTopic(item.id)}
                          />
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : (
            <div className="auto-pane-empty">{t("暂无匹配课题")}</div>
          )}
        </div>

        {creating && (
          <NewTopicDialog onClose={() => setCreating(false)} onCreated={handleCreated} />
        )}
      </section>
    );
  }

  // 3. Topic detail view
  const budgetRatio =
    topic && topic.trialBudget > 0 ? Math.min(1, topic.trialsUsed / topic.trialBudget) : 0;
  const maxStageCount = topic
    ? Math.max(1, ...FUNNEL_STAGES.map(stage => topic.stageCounts[stage] ?? 0))
    : 1;
  const isLive = Boolean(topic && topic.status === "active" && topic.seatsActive > 0);

  return (
    <section className="auto-research" aria-label={t("AI")}>
      <ActionError error={acted.error} />

      {topic && (
        <>
          <header className="auto-head">
            <div className="auto-head-left">
              <button
                type="button"
                className="lab-link"
                onClick={() => {
                  setOpenedId(null);
                  setSelectedHypId("");
                }}
              >
                {t("← 课题列表")}
              </button>
              <span className="auto-topic-title">{topic.title}</span>
              <span className="auto-topic-id">{topic.id}</span>
              <StatusBadge tone={topicStatusTone(topic.status)}>
                {topicStatusLabel(topic.status)}
              </StatusBadge>
              <span className="auto-meta-pill" title={topic.datasetVersion}>
                {t("版本")} <strong>{topic.datasetVersion.slice(0, 8)}</strong>
              </span>
              {topic.holdoutBegin && (
                <span className="auto-meta-pill">
                  {t("留出封存")} <strong>≥ {topic.holdoutBegin}</strong>
                </span>
              )}
              <span className="auto-live-indicator">
                <span className="auto-live-dot" data-live={isLive ? "true" : "false"} />
                {isLive ? "LIVE" : formatRelative(topic.updatedMs)}
              </span>
              <div className="auto-head-actions">
                <button type="button" onClick={() => void copyPrompt(topic)}>
                  {copiedId === topic.id ? t("已复制") : t("复制给 AI")}
                </button>
                {topic.status === "active" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("paused")}
                  >
                    {t("暂停")}
                  </button>
                )}
                {topic.status === "paused" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("active")}
                  >
                    {t("恢复")}
                  </button>
                )}
                {topic.status !== "completed" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("completed")}
                  >
                    {t("结束")}
                  </button>
                )}
                <DeleteRecord name={topic.title} remove={() => void deleteTopic(topic.id)} />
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
                    {topic.trialsUsed} / {topic.trialBudget}
                  </strong>
                </div>
                <div className="auto-budget-track">
                  <div
                    className="auto-budget-fill"
                    data-tone={budgetToneFor(budgetRatio)}
                    style={{ width: `${Math.round(budgetRatio * 100)}%` }}
                  />
                </div>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value">
                  {topic.seatsActive}
                  <span className="auto-kpi-sub">/ {topic.seatsTotal}</span>
                </span>
                <span className="auto-kpi-label">{t("活跃席位")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value" data-tone="ok">
                  {topic.stageCounts.candidate ?? 0}
                </span>
                <span className="auto-kpi-label">{t("候选策略")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value" data-tone="danger">
                  {topic.stageCounts.rejected ?? 0}
                </span>
                <span className="auto-kpi-label">{t("证伪墓地")}</span>
              </div>

              <div className="auto-kpi">
                <span className="auto-kpi-value">
                  {topic.checkerAccepted}
                  <span className="auto-kpi-sub">/ {topic.checkerRejected}</span>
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
                const count = topic.stageCounts[stage] ?? 0;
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
    </section>
  );
}
