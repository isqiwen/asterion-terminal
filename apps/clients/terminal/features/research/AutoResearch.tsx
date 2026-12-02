import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import {
  desktop,
  formatModelSpec,
  readCachedAiModels,
  writeCachedAiModels,
  type AiModelOption,
  type AiRunnerId,
  type AiRunnerInfo,
  type AiRunnerState,
  type AiRunStatus,
} from "../../src/bridge/desktop";
import { lab } from "../../src/bridge/lab";
import type {
  ResearchEvent,
  ResearchGraveyardEntry,
  ResearchHypothesis,
  ResearchSessionDetail,
  ResearchSessionSummary,
} from "../../src/generated/asterion/lab_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useSequentialPoll, useWorkspaceActive } from "../../src/host/polling";
import { getLocale, type MessageValues, translate } from "../../src/i18n";
import { backdropDismiss, useModalDialog } from "../../src/ui/dialog";
import {
  readPreferences,
  savePreferences,
  usePreferences,
  type AiModelPreferences,
} from "../../src/ui/preferences";
import { StatusBadge, type Tone } from "../../src/ui/StatusBadge";
import { Tag } from "../../src/ui/Tag";
import { FleetConstellation } from "./FleetConstellation";
import {
  formatMetricBadge,
  formatRelative,
  GraveyardView,
  metricChipTone,
  orderedMetrics,
  type GraveyardItem,
} from "./GraveyardView";
import { DeleteRecord } from "./LabParts";
import "./auto-research.css";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

const POLL_MS = 2500;

type StageKey = "proposed" | "screening" | "building" | "red_team" | "candidate" | "rejected";
type StageFilter = "all" | "active" | StageKey;
type TopicStatusFilter = "all" | "active" | "paused" | "completed";
type TopView = "topics" | "graveyard";
type DetailTab = "live" | "hypotheses" | "graveyard";
type FeedFilter = "all" | "checker" | "hub";

function buildAiBrief(topic: ResearchSessionSummary): string {
  const remaining = Math.max(0, topic.trialBudget - topic.trialsUsed);
  const english = getLocale() === "en-US";
  if (english) {
    return [
      `Continue Asterion Lab research topic \`${topic.id}\` (${topic.title}) via the \`asterion-lab\` MCP server.`,
      topic.goal ? `Goal: ${topic.goal}` : "",
      `Pinned dataset_version: ${topic.datasetVersion}`,
      topic.holdoutBegin
        ? `Sealed holdout_begin: ${topic.holdoutBegin} (only lab_red_team_audit can open this holdout once for the frozen candidate).`
        : "",
      `Trial budget: ${topic.trialsUsed}/${topic.trialBudget} used (${remaining} remaining). Register first_day, development_end, final_day, period and primary_horizon under hypothesis plan before running trials. Include session_id and hypothesis_id on every trial. At zero budget, audit existing evidence.`,
      `Workflow: spawn four independent role subagents (thinker, barrier, builder, redteam; never agent-lead) and run them as an overlapping pipeline whenever budget allows — call ledger_search_graveyard first, report live states via ledger_update_seat, advance Thinker -> Barrier (lab_barrier_check) -> Builder (lab_run_backtest / lab_run_sweep) -> Red Team (lab_red_team_audit), and send failures to Graveyard with failure_tags.`,
    ]
      .filter(Boolean)
      .join("\n");
  }
  return [
    `通过 \`asterion-lab\` MCP 接入并推进研究课题 \`${topic.id}\`（${topic.title}）。`,
    topic.goal ? `研究目标：${topic.goal}` : "",
    `固定数据版本：${topic.datasetVersion}`,
    topic.holdoutBegin
      ? `留出封存边界：${topic.holdoutBegin}（由 lab_red_team_audit 为选定的冻结候选开封一次）。`
      : "",
    `试错预算：已用 ${topic.trialsUsed} / ${topic.trialBudget}（剩余 ${remaining} 次）。先在假设的 plan 登记 first_day、development_end、final_day、period 与 primary_horizon，每次试验使用 session_id 与 hypothesis_id。预算用尽后审计已有结果。`,
    `流程要求：拉起四个独立角色子代理（thinker、barrier、builder、redteam，不要注册 agent-lead）并以流水线并发推进；先查 ledger_search_graveyard 避开历史死路，通过 ledger_update_seat 实时上报席位，按 Thinker → Barrier（lab_barrier_check）→ Builder（lab_run_backtest / lab_run_sweep）→ Red Team（lab_red_team_audit）流转，所有证伪假设必须带 failure_tags 写入墓地。`,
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

function formatElapsed(startedMs: number, nowMs: number): string {
  const sec = Math.max(0, Math.floor((nowMs - startedMs) / 1000));
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  return `${min}:${String(rem).padStart(2, "0")}`;
}

function resolveDefaultRunner(
  runners: AiRunnerInfo[],
  preferred: "" | AiRunnerId | undefined,
): AiRunnerInfo | null {
  if (preferred) {
    const exact = runners.find(item => item.id === preferred && item.available);
    if (exact) return exact;
  }
  return runners.find(item => item.available) ?? null;
}

function NewTopicDialog({
  previous,
  availableRunners,
  defaultRunnerId,
  modelsByRunner,
  defaultModels,
  onEnsureModels,
  onClose,
  onCreated,
}: {
  previous?: ResearchSessionSummary;
  availableRunners: AiRunnerInfo[];
  defaultRunnerId: "" | AiRunnerId;
  modelsByRunner: Partial<Record<AiRunnerId, AiModelOption[]>>;
  defaultModels: AiModelPreferences;
  onEnsureModels: (runnerId: AiRunnerId) => void;
  onClose: () => void;
  onCreated: (
    topic: ResearchSessionSummary,
    launch?: { runnerId: AiRunnerId; model: string },
  ) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [title, setTitle] = useState(previous?.title ?? "");
  const [goal, setGoal] = useState(previous?.goal ?? "");
  const [holdoutBegin, setHoldoutBegin] = useState("");
  const [trialBudget, setTrialBudget] = useState(String(previous?.trialBudget ?? 50));
  const [runnerId, setRunnerId] = useState<"" | AiRunnerId>(
    defaultRunnerId || availableRunners[0]?.id || "",
  );
  const [modelOverrides, setModelOverrides] = useState<AiModelPreferences>(defaultModels);
  const [saving, setSaving] = useState(false);
  const acted = useActionError();

  useModalDialog(ref, true);

  const selectedRunner =
    availableRunners.find(item => item.id === runnerId) ?? availableRunners[0] ?? null;
  const selectedRunnerId = selectedRunner?.id ?? null;
  const selectedModels = selectedRunnerId ? (modelsByRunner[selectedRunnerId] ?? []) : [];
  const rawSelectedModel = selectedRunnerId ? (modelOverrides[selectedRunnerId] ?? "") : "";
  const selectedModel = selectedModels.some(m => m.id === rawSelectedModel) ? rawSelectedModel : "";

  useEffect(() => {
    if (selectedRunnerId) onEnsureModels(selectedRunnerId);
  }, [selectedRunnerId, onEnsureModels]);

  const submit = async (launch: boolean) => {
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
    if (ok && created) {
      onCreated(
        created,
        launch && selectedRunner
          ? { runnerId: selectedRunner.id, model: selectedModel }
          : undefined,
      );
    }
  };

  const onFormSubmit = (event: FormEvent) => {
    event.preventDefault();
    void submit(Boolean(selectedRunner));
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
      <form className="auto-dialog-form" onSubmit={onFormSubmit}>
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
        {selectedRunnerId && (
          <div className="auto-dialog-grid">
            <label className="auto-dialog-field">
              {t("AI 启动器")}
              <select
                aria-label={t("AI 启动器")}
                value={selectedRunnerId}
                onChange={e => setRunnerId(e.target.value as AiRunnerId)}
              >
                {availableRunners.map(runner => (
                  <option key={runner.id} value={runner.id}>
                    {runner.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="auto-dialog-field">
              {t("AI 模型")}
              <select
                aria-label={t("AI 模型")}
                value={selectedModel}
                onChange={e =>
                  setModelOverrides(prev => ({ ...prev, [selectedRunnerId]: e.target.value }))
                }
              >
                <option value="">{t("默认模型")}</option>
                {selectedModels.map(model => (
                  <option key={model.id} value={model.id}>
                    {model.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
        )}
        <ActionError error={acted.error} />
        <div className="auto-dialog-actions">
          <button type="button" disabled={saving} onClick={onClose}>
            {t("取消")}
          </button>
          {selectedRunner ? (
            <>
              <button type="button" disabled={saving} onClick={() => void submit(false)}>
                {t("仅创建")}
              </button>
              <button type="submit" className="primary" disabled={saving}>
                {t("创建并启动")}
              </button>
            </>
          ) : (
            <button type="submit" className="primary" disabled={saving}>
              {t("创建课题")}
            </button>
          )}
        </div>
      </form>
    </dialog>
  );
}

// Topic list <-> Global Graveyard <-> Topic detail observatory for external AI research.
export function AutoResearch(context: TerminalContext) {
  const [topics, setTopics] = useState<ResearchSessionSummary[] | null>(null);
  const [topView, setTopView] = useState<TopView>("topics");
  const [graveyardEntries, setGraveyardEntries] = useState<ResearchGraveyardEntry[] | null>(null);
  const [openedId, setOpenedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ResearchSessionDetail | null>(null);
  const [topicStatusFilter, setTopicStatusFilter] = useState<TopicStatusFilter>("all");
  const [topicSearch, setTopicSearch] = useState("");
  const [detailTab, setDetailTab] = useState<DetailTab>("live");
  const [stageFilter, setStageFilter] = useState<StageFilter>("all");
  const [feedFilter, setFeedFilter] = useState<FeedFilter>("all");
  const [search, setSearch] = useState("");
  const [selectedHypId, setSelectedHypId] = useState<string>("");
  const [creating, setCreating] = useState<boolean | ResearchSessionSummary>(false);
  const [updatingStatus, setUpdatingStatus] = useState(false);
  const [runnerBusyId, setRunnerBusyId] = useState<string>("");
  const [aiRunners, setAiRunners] = useState<AiRunnerInfo[]>([]);
  const [aiRuns, setAiRuns] = useState<Record<string, AiRunStatus>>({});
  const [modelsByRunner, setModelsByRunner] =
    useState<Partial<Record<AiRunnerId, AiModelOption[]>>>(readCachedAiModels);
  const modelsLoadedRef = useRef<Set<AiRunnerId>>(new Set());
  const reconciledRunsRef = useRef<Map<string, number>>(new Map());
  const [copiedId, setCopiedId] = useState<string>("");
  const [reloadNonce, setReloadNonce] = useState(0);
  const [mcpConfigured, setMcpConfigured] = useState<boolean | null>(() =>
    typeof window.asterionDesktop?.mcpStatus === "function" ? null : false,
  );
  const preferences = usePreferences();
  const workspaceActive = useWorkspaceActive();
  const acted = useActionError();

  const applyAiState = useCallback((state: AiRunnerState) => {
    setAiRunners(state.runners);
    const next: Record<string, AiRunStatus> = {};
    for (const run of state.runs) next[run.topicId] = run;
    setAiRuns(next);
  }, []);

  useEffect(() => {
    const readStatus = window.asterionDesktop?.mcpStatus;
    const readAi = window.asterionDesktop?.aiState;
    if (typeof readStatus !== "function") {
      setMcpConfigured(false);
    }
    if (!workspaceActive || (typeof readStatus !== "function" && typeof readAi !== "function")) {
      return;
    }
    let active = true;
    const check = () => {
      if (typeof readStatus === "function") {
        void readStatus()
          .then(clients => {
            if (active) setMcpConfigured(clients.some(client => client.state === "configured"));
          })
          .catch(() => {
            if (active) setMcpConfigured(false);
          });
      }
      if (typeof readAi === "function") {
        void readAi()
          .then(state => {
            if (active) applyAiState(state);
          })
          .catch(() => {});
      }
    };
    check();
    window.addEventListener("focus", check);
    return () => {
      active = false;
      window.removeEventListener("focus", check);
    };
  }, [workspaceActive, applyAiState]);

  const anyRunnerActive = useMemo(
    () => Object.values(aiRuns).some(run => run.state === "running"),
    [aiRuns],
  );
  const [clockMs, setClockMs] = useState(() => Date.now());
  useEffect(() => {
    if (!anyRunnerActive) return;
    setClockMs(Date.now());
    const timer = window.setInterval(() => setClockMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [anyRunnerActive]);
  useLayoutEffect(() => {
    if (!anyRunnerActive) return;
    const guard = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", guard);
    return () => window.removeEventListener("beforeunload", guard);
  }, [anyRunnerActive]);

  const availableRunners = useMemo(() => aiRunners.filter(runner => runner.available), [aiRunners]);
  const activeRunner = useMemo(
    () => resolveDefaultRunner(aiRunners, preferences.aiRunner),
    [aiRunners, preferences.aiRunner],
  );
  const activeRunnerId = activeRunner?.id ?? null;
  const activeModels = activeRunnerId ? (modelsByRunner[activeRunnerId] ?? []) : [];
  const savedActiveModel = activeRunnerId ? (preferences.aiModels?.[activeRunnerId] ?? "") : "";
  const activeModel = activeModels.some(m => m.id === savedActiveModel) ? savedActiveModel : "";
  const canLaunchAi =
    typeof window.asterionDesktop?.aiStart === "function" && availableRunners.length > 0;
  const canOpenLogs =
    typeof window.asterionDesktop?.aiOpenLog === "function" ||
    typeof window.asterionDesktop?.openLogs === "function";

  const ensureModels = useCallback((runnerId: AiRunnerId) => {
    const readModels = window.asterionDesktop?.aiModels;
    if (typeof readModels !== "function" || modelsLoadedRef.current.has(runnerId)) return;
    modelsLoadedRef.current.add(runnerId);
    void readModels(runnerId)
      .then(models => {
        if (models.length === 0) return;
        setModelsByRunner(prev => ({ ...prev, [runnerId]: models }));
        writeCachedAiModels(runnerId, models);
        const current = readPreferences();
        const saved = current.aiModels?.[runnerId];
        if (saved && !models.some(m => m.id === saved)) {
          const next = { ...(current.aiModels ?? {}) };
          delete next[runnerId];
          savePreferences({ ...current, aiModels: next });
        }
      })
      .catch(() => {
        modelsLoadedRef.current.delete(runnerId);
      });
  }, []);

  useEffect(() => {
    if (activeRunnerId) ensureModels(activeRunnerId);
  }, [activeRunnerId, ensureModels]);

  const selectRunner = (runnerId: AiRunnerId) => {
    savePreferences({ ...preferences, aiRunner: runnerId });
    ensureModels(runnerId);
  };

  const selectModel = (runnerId: AiRunnerId, model: string) => {
    const next = { ...(preferences.aiModels ?? {}) };
    const clean = model.trim();
    if (clean) next[runnerId] = clean;
    else delete next[runnerId];
    savePreferences({ ...preferences, aiModels: next });
  };

  const needsMcpSetup = mcpConfigured === false;

  const refresh = useCallback(
    async (isActive: () => boolean) => {
      try {
        const [listed, runnerState] = await Promise.all([
          lab({ case: "listResearchSessions", value: { limit: 100 } }),
          typeof window.asterionDesktop?.aiState === "function"
            ? window.asterionDesktop.aiState().catch(() => null)
            : Promise.resolve(null),
        ]);
        if (!isActive()) return false;
        let sessions = listed.sessions;
        if (runnerState) {
          applyAiState(runnerState);
          const sessionIds = new Set(sessions.map(item => item.id));
          const pendingReset = runnerState.runs.filter(
            run =>
              run.state !== "running" &&
              run.finishedMs > 0 &&
              sessionIds.has(run.topicId) &&
              reconciledRunsRef.current.get(run.topicId) !== run.finishedMs,
          );
          if (pendingReset.length > 0) {
            const updated = new Map<string, ResearchSessionSummary>();
            for (const run of pendingReset) {
              reconciledRunsRef.current.set(run.topicId, run.finishedMs);
              const reason =
                run.state === "failed"
                  ? t("{name} 异常退出：{error}", {
                      name: run.runnerName,
                      error: run.error || `exit ${run.exitCode ?? "?"}`,
                    })
                  : "";
              try {
                const nextSummary = await lab({
                  case: "resetResearchSeats",
                  value: {
                    sessionId: run.topicId,
                    seat: run.runnerName,
                    reason,
                    beforeMs: BigInt(run.finishedMs),
                  },
                });
                updated.set(run.topicId, nextSummary);
              } catch {
                reconciledRunsRef.current.delete(run.topicId);
              }
            }
            if (!isActive()) return false;
            if (updated.size > 0) {
              sessions = sessions.map(item => updated.get(item.id) ?? item);
            }
          }
        }
        setTopics(sessions);
        acted.clear();
        if (!openedId) {
          setDetail(null);
          if (topView === "graveyard") {
            const graveyard = await lab({
              case: "listResearchGraveyard",
              value: { sessionId: "", tag: "", query: "", limit: 200 },
            });
            if (!isActive()) return false;
            setGraveyardEntries(graveyard.entries);
          }
          return true;
        }
        if (!sessions.some(item => item.id === openedId)) {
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
    [openedId, topView, acted, applyAiState],
  );

  useSequentialPoll(refresh, POLL_MS, true, [openedId, topView, reloadNonce]);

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

  const startTopicRunner = async (
    target: ResearchSessionSummary,
    runnerId?: AiRunnerId,
    model?: string,
  ) => {
    const launch = window.asterionDesktop?.aiStart;
    if (typeof launch !== "function") return;
    const resolvedRunnerId = runnerId ?? activeRunner?.id ?? "";
    const resolvedModel =
      model !== undefined
        ? model
        : resolvedRunnerId
          ? (preferences.aiModels?.[resolvedRunnerId as AiRunnerId] ?? "")
          : "";
    setRunnerBusyId(target.id);
    const ok = await acted.attempt(async () => {
      if (target.status !== "active") {
        await lab({
          case: "updateResearchSessionStatus",
          value: { sessionId: target.id, status: "active" },
        });
      }
      const result = await launch({
        topic: {
          id: target.id,
          title: target.title,
          goal: target.goal,
          datasetVersion: target.datasetVersion,
          holdoutBegin: target.holdoutBegin,
          trialBudget: target.trialBudget,
          trialsUsed: target.trialsUsed,
        },
        runnerId: resolvedRunnerId,
        model: resolvedModel,
        locale: getLocale(),
      });
      applyAiState(result);
    });
    setRunnerBusyId("");
    if (ok) setReloadNonce(n => n + 1);
  };

  const stopTopicRunner = async (topicId: string) => {
    const stop = window.asterionDesktop?.aiStop;
    if (typeof stop !== "function") return;
    setRunnerBusyId(topicId);
    const ok = await acted.attempt(async () => {
      applyAiState(await stop(topicId));
      await lab({
        case: "resetResearchSeats",
        value: { sessionId: topicId, seat: "", reason: "", beforeMs: 0n },
      });
    });
    setRunnerBusyId("");
    if (ok) setReloadNonce(n => n + 1);
  };

  const changeStatus = async (status: "active" | "paused" | "completed") => {
    if (!topic) return;
    setUpdatingStatus(true);
    const ok = await acted.attempt(async () => {
      if (
        (status === "paused" || status === "completed") &&
        aiRuns[topic.id]?.state === "running" &&
        typeof window.asterionDesktop?.aiStop === "function"
      ) {
        applyAiState(await window.asterionDesktop.aiStop(topic.id));
      }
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
      if (aiRuns[id]?.state === "running" && typeof window.asterionDesktop?.aiStop === "function") {
        applyAiState(await window.asterionDesktop.aiStop(id));
      }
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

  const handleCreated = (
    created: ResearchSessionSummary,
    launch?: { runnerId: AiRunnerId; model: string },
  ) => {
    setCreating(false);
    setTopics(prev => [created, ...(prev ?? []).filter(item => item.id !== created.id)]);
    setOpenedId(created.id);
    setDetail(null);
    setDetailTab("live");
    setSelectedHypId("");
    setStageFilter("all");
    setFeedFilter("all");
    setSearch("");
    setReloadNonce(n => n + 1);
    if (launch) {
      selectRunner(launch.runnerId);
      selectModel(launch.runnerId, launch.model);
      void startTopicRunner(created, launch.runnerId, launch.model);
    }
  };

  const reopenTopic = async (source: ResearchSessionSummary) => {
    if (source.openedHoldoutEnd) {
      setOpenedId(null);
      setCreating(source);
      return;
    }
    setRunnerBusyId(source.id);
    let created: ResearchSessionSummary | null = null;
    const ok = await acted.attempt(async () => {
      created = await lab({
        case: "createResearchSession",
        value: {
          title: source.title,
          goal: source.goal,
          datasetVersion: source.datasetVersion,
          holdoutBegin: source.holdoutBegin,
          trialBudget: source.trialBudget || 50,
        },
      });
    });
    setRunnerBusyId("");
    if (!ok || !created) return;
    handleCreated(
      created,
      canLaunchAi && activeRunner ? { runnerId: activeRunner.id, model: activeModel } : undefined,
    );
  };

  const openTopic = (id: string) => {
    setOpenedId(id);
    setDetail(null);
    setDetailTab("live");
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

  const globalGraveyardItems = useMemo<GraveyardItem[]>(() => {
    if (!graveyardEntries) return [];
    const items: GraveyardItem[] = [];
    for (const entry of graveyardEntries) {
      if (!entry.hypothesis) continue;
      items.push({
        hypothesis: entry.hypothesis,
        sessionId: entry.sessionId,
        sessionTitle: entry.sessionTitle,
        derivedCount: entry.derivedCount,
      });
    }
    return items;
  }, [graveyardEntries]);

  const topicGraveyardItems = useMemo<GraveyardItem[]>(() => {
    if (!detail) return [];
    const derived = new Map<string, number>();
    for (const h of detail.hypotheses) {
      if (h.parentId) derived.set(h.parentId, (derived.get(h.parentId) ?? 0) + 1);
    }
    return detail.hypotheses
      .filter(h => h.stage === "rejected")
      .map(h => ({
        hypothesis: h,
        derivedCount: derived.get(h.id) ?? 0,
      }));
  }, [detail]);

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
          <NewTopicDialog
            previous={typeof creating === "object" ? creating : undefined}
            availableRunners={canLaunchAi ? availableRunners : []}
            defaultRunnerId={activeRunner?.id ?? ""}
            modelsByRunner={modelsByRunner}
            defaultModels={preferences.aiModels ?? {}}
            onEnsureModels={ensureModels}
            onClose={() => setCreating(false)}
            onCreated={handleCreated}
          />
        )}
      </section>
    );
  }

  // 2. Top-level view: Topic list <-> Cross-topic Graveyard
  if (openedId === null) {
    const activeCount = (topics ?? []).filter(item => item.status === "active").length;
    const pausedCount = (topics ?? []).filter(item => item.status === "paused").length;
    const completedCount = (topics ?? []).filter(item => item.status === "completed").length;
    const totalRejected = (topics ?? []).reduce(
      (sum, item) => sum + (item.stageCounts.rejected ?? 0),
      0,
    );

    return (
      <section className="auto-research" aria-label={t("AI")}>
        <ActionError error={acted.error} />
        <header className="auto-list-bar">
          <div className="auto-list-controls">
            <div className="auto-view-switch" role="group" aria-label={t("视图切换")}>
              <button
                type="button"
                className="auto-tab"
                aria-pressed={topView === "topics"}
                onClick={() => setTopView("topics")}
              >
                {t("课题")}
              </button>
              <button
                type="button"
                className="auto-tab"
                aria-pressed={topView === "graveyard"}
                onClick={() => setTopView("graveyard")}
              >
                {totalRejected > 0 ? `${t("墓地")} (${totalRejected})` : t("墓地")}
              </button>
            </div>
            {topView === "topics" && (
              <>
                <span className="auto-bar-sep" aria-hidden="true" />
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
              </>
            )}
          </div>
          <div className="auto-head-actions">
            {topView === "topics" && canLaunchAi && activeRunner && (
              <>
                <select
                  className="auto-runner-select"
                  aria-label={t("AI 启动器")}
                  value={activeRunner.id}
                  onChange={e => selectRunner(e.target.value as AiRunnerId)}
                >
                  {availableRunners.map(runner => (
                    <option key={runner.id} value={runner.id}>
                      {runner.name}
                    </option>
                  ))}
                </select>
                <select
                  className="auto-model-select"
                  aria-label={t("AI 模型")}
                  value={activeModel}
                  onChange={e => selectModel(activeRunner.id, e.target.value)}
                >
                  <option value="">{t("默认模型")}</option>
                  {activeModels.map(model => (
                    <option key={model.id} value={model.id}>
                      {model.label}
                    </option>
                  ))}
                </select>
              </>
            )}
            {needsMcpSetup && (
              <button type="button" onClick={() => context.openSettings("lab")}>
                {t("MCP 接入")}
              </button>
            )}
            <button type="button" className="primary" onClick={() => setCreating(true)}>
              {t("新建课题")}
            </button>
          </div>
        </header>

        <div className="auto-pane-scroll">
          {topView === "graveyard" ? (
            <GraveyardView
              items={globalGraveyardItems}
              mode="global"
              onOpenTopic={openTopic}
              onOpenArtifact={openArtifact}
            />
          ) : filteredTopics.length > 0 ? (
            <table className="auto-table auto-topics-table" aria-label={t("研究课题")}>
              <thead>
                <tr>
                  <th>{t("课题")}</th>
                  <th>{t("状态")}</th>
                  <th>{t("席位")}</th>
                  <th>{t("试错预算")}</th>
                  <th>{t("候选 / 墓地")}</th>
                  <th>{t("版本 / 封存")}</th>
                  <th>{t("更新")}</th>
                  <th className="auto-col-actions">
                    <span className="sr-only">{t("操作")}</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {filteredTopics.map(item => {
                  const ratio =
                    item.trialBudget > 0 ? Math.min(1, item.trialsUsed / item.trialBudget) : 0;
                  const budgetExhausted =
                    item.trialBudget > 0 && item.trialsUsed >= item.trialBudget;
                  const run = aiRuns[item.id];
                  const runnerRunning = run?.state === "running";
                  const live = runnerRunning || (item.status === "active" && item.seatsActive > 0);
                  const candidates = item.stageCounts.candidate ?? 0;
                  const rejected = item.stageCounts.rejected ?? 0;
                  return (
                    <tr key={item.id} className="auto-hyp-row" onClick={() => openTopic(item.id)}>
                      <td title={item.goal || undefined}>
                        <div className="auto-topic-row-head">
                          <span className="auto-hyp-title">{item.title}</span>
                          <span className="auto-topic-id">{item.id}</span>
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
                              {runnerRunning ? run.runnerName : "LIVE"}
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
                      <td className="auto-col-actions" onClick={e => e.stopPropagation()}>
                        <div className="auto-row-actions">
                          {runnerRunning ? (
                            <button
                              type="button"
                              className="lab-link auto-link-danger"
                              disabled={runnerBusyId === item.id}
                              onClick={() => void stopTopicRunner(item.id)}
                            >
                              {t("停止")}
                            </button>
                          ) : budgetExhausted && item.status === "completed" ? (
                            <button
                              type="button"
                              className="lab-link"
                              disabled={runnerBusyId === item.id}
                              onClick={() => void reopenTopic(item)}
                            >
                              {t("重开")}
                            </button>
                          ) : (
                            <>
                              {canLaunchAi && activeRunner ? (
                                <button
                                  type="button"
                                  className="lab-link"
                                  disabled={runnerBusyId === item.id}
                                  onClick={() =>
                                    void startTopicRunner(item, activeRunner.id, activeModel)
                                  }
                                >
                                  {t("启动")}
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="lab-link"
                                  onClick={() => void copyPrompt(item)}
                                >
                                  {copiedId === item.id ? t("已复制") : t("复制指令")}
                                </button>
                              )}
                              {item.status === "completed" && (
                                <button
                                  type="button"
                                  className="lab-link"
                                  disabled={runnerBusyId === item.id}
                                  onClick={() => void reopenTopic(item)}
                                >
                                  {t("重开")}
                                </button>
                              )}
                            </>
                          )}
                          <DeleteRecord
                            name={item.title}
                            remove={() => void deleteTopic(item.id)}
                            variant="link"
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
          <NewTopicDialog
            previous={typeof creating === "object" ? creating : undefined}
            availableRunners={canLaunchAi ? availableRunners : []}
            defaultRunnerId={activeRunner?.id ?? ""}
            modelsByRunner={modelsByRunner}
            defaultModels={preferences.aiModels ?? {}}
            onEnsureModels={ensureModels}
            onClose={() => setCreating(false)}
            onCreated={handleCreated}
          />
        )}
      </section>
    );
  }

  // 3. Topic detail view
  const budgetRatio =
    topic && topic.trialBudget > 0 ? Math.min(1, topic.trialsUsed / topic.trialBudget) : 0;
  const topicBudgetExhausted = Boolean(
    topic &&
    topic.status === "completed" &&
    topic.trialBudget > 0 &&
    topic.trialsUsed >= topic.trialBudget,
  );
  const topicRun = topic ? (aiRuns[topic.id] ?? null) : null;
  const topicRunnerRunning = topicRun?.state === "running";
  const topicElapsed =
    topicRunnerRunning && topicRun ? formatElapsed(topicRun.startedMs, clockMs) : "";
  const openTopicLog =
    topicRun?.logPath && canOpenLogs
      ? () => {
          const bridge = desktop();
          const opener =
            typeof bridge.aiOpenLog === "function"
              ? () => bridge.aiOpenLog!(topicRun.topicId)
              : () => bridge.openLogs();
          void opener().catch(() => {});
        }
      : undefined;
  const isLive = Boolean(
    topicRunnerRunning || (topic && topic.status === "active" && topic.seatsActive > 0),
  );

  return (
    <section className="auto-research" aria-label={t("AI")}>
      <ActionError error={acted.error} />

      {topic && (
        <>
          <header className="auto-head">
            <div className="auto-head-top">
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
                <span className="auto-topic-title" title={topic.goal || undefined}>
                  {topic.title}
                </span>
                <StatusBadge tone={topicStatusTone(topic.status)}>
                  {topicStatusLabel(topic.status)}
                </StatusBadge>
                <span className="auto-topic-meta" title={`${topic.id} · ${topic.datasetVersion}`}>
                  <span>{topic.datasetVersion.slice(0, 8)}</span>
                  {topic.holdoutBegin && <span>≥ {topic.holdoutBegin}</span>}
                </span>
              </div>

              <div className="auto-head-actions">
                {topicRunnerRunning ? (
                  <button
                    type="button"
                    className="danger-quiet"
                    disabled={runnerBusyId === topic.id}
                    onClick={() => void stopTopicRunner(topic.id)}
                  >
                    {t("停止")}
                  </button>
                ) : (
                  canLaunchAi &&
                  activeRunner && (
                    <>
                      <select
                        className="auto-runner-select"
                        aria-label={t("AI 启动器")}
                        value={activeRunner.id}
                        onChange={e => selectRunner(e.target.value as AiRunnerId)}
                      >
                        {availableRunners.map(runner => (
                          <option key={runner.id} value={runner.id}>
                            {runner.name}
                          </option>
                        ))}
                      </select>
                      <select
                        className="auto-model-select"
                        aria-label={t("AI 模型")}
                        value={activeModel}
                        onChange={e => selectModel(activeRunner.id, e.target.value)}
                      >
                        <option value="">{t("默认模型")}</option>
                        {activeModels.map(model => (
                          <option key={model.id} value={model.id}>
                            {model.label}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        className="primary"
                        disabled={runnerBusyId === topic.id}
                        onClick={() =>
                          void (topicBudgetExhausted
                            ? reopenTopic(topic)
                            : startTopicRunner(topic, activeRunner.id, activeModel))
                        }
                      >
                        {topicBudgetExhausted ? t("重开") : t("启动")}
                      </button>
                    </>
                  )
                )}
                {!canLaunchAi &&
                  (topicBudgetExhausted ? (
                    <button
                      type="button"
                      className="primary"
                      disabled={runnerBusyId === topic.id}
                      onClick={() => void reopenTopic(topic)}
                    >
                      {t("重开")}
                    </button>
                  ) : (
                    <button type="button" onClick={() => void copyPrompt(topic)}>
                      {copiedId === topic.id ? t("已复制") : t("复制指令")}
                    </button>
                  ))}
                {!topicBudgetExhausted && topic.status === "active" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("paused")}
                  >
                    {t("暂停")}
                  </button>
                )}
                {!topicBudgetExhausted && topic.status !== "active" && (
                  <button
                    type="button"
                    disabled={updatingStatus}
                    onClick={() => void changeStatus("active")}
                  >
                    {t("恢复")}
                  </button>
                )}
                {!topicBudgetExhausted && topic.status === "completed" && !topicRunnerRunning && (
                  <button
                    type="button"
                    disabled={runnerBusyId === topic.id}
                    onClick={() => void reopenTopic(topic)}
                  >
                    {t("重开")}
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
                  <button type="button" onClick={() => context.openSettings("lab")}>
                    {t("MCP 接入")}
                  </button>
                )}
              </div>
            </div>

            <div className="auto-head-telemetry">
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

                <button
                  type="button"
                  className="auto-kpi auto-kpi-btn"
                  aria-pressed={detailTab === "hypotheses" && stageFilter === "candidate"}
                  onClick={() => {
                    setDetailTab("hypotheses");
                    setStageFilter(prev =>
                      detailTab === "hypotheses" && prev === "candidate" ? "all" : "candidate",
                    );
                  }}
                >
                  <span className="auto-kpi-value" data-tone="ok">
                    {topic.stageCounts.candidate ?? 0}
                  </span>
                  <span className="auto-kpi-label">{t("候选策略")}</span>
                </button>

                <button
                  type="button"
                  className="auto-kpi auto-kpi-btn"
                  aria-pressed={detailTab === "graveyard"}
                  onClick={() =>
                    setDetailTab(prev => (prev === "graveyard" ? "live" : "graveyard"))
                  }
                >
                  <span className="auto-kpi-value" data-tone="danger">
                    {topic.stageCounts.rejected ?? 0}
                  </span>
                  <span className="auto-kpi-label">{t("证伪墓地")}</span>
                </button>

                <div className="auto-kpi">
                  <span className="auto-kpi-value">
                    {topic.checkerAccepted}
                    <span className="auto-kpi-sub">/ {topic.checkerRejected}</span>
                  </span>
                  <span className="auto-kpi-label">{t("通过 / 驳回")}</span>
                </div>
              </div>

              {topicRun && topicRun.state !== "stopped" && (
                <div className="auto-runner-inline" data-state={topicRun.state} role="status">
                  {topicRun.state === "running" && (
                    <span className="auto-live-dot" data-live="true" />
                  )}
                  <span
                    className="auto-runner-inline-name"
                    title={topicRun.pid ? `PID ${topicRun.pid}` : undefined}
                  >
                    {topicRun.runnerName}
                    {topicRun.model ? ` · ${formatModelSpec(topicRun.model)}` : ""}
                  </span>
                  <span
                    className="auto-runner-inline-state"
                    title={topicRun.state === "failed" ? topicRun.error || undefined : undefined}
                  >
                    {topicRun.state === "running"
                      ? t("运行中")
                      : topicRun.state === "failed"
                        ? topicRun.error || t("失败")
                        : t("本轮执行已结束")}
                  </span>
                  {topicElapsed && <span className="auto-runner-elapsed">{topicElapsed}</span>}
                  {openTopicLog && (
                    <button type="button" className="lab-link" onClick={openTopicLog}>
                      {t("日志")}
                    </button>
                  )}
                </div>
              )}
            </div>
          </header>

          {/* Topic detail sub-view bar: full-height Live Constellation | Hypotheses | Graveyard */}
          <div className="auto-detail-bar">
            <div className="auto-view-switch" role="group" aria-label={t("课题视图")}>
              <button
                type="button"
                className="auto-tab"
                aria-pressed={detailTab === "live"}
                onClick={() => setDetailTab("live")}
              >
                {t("实时协作")}
              </button>
              <button
                type="button"
                className="auto-tab"
                aria-pressed={detailTab === "hypotheses"}
                onClick={() => setDetailTab("hypotheses")}
              >
                {detail ? `${t("假设")} (${detail.hypotheses.length})` : t("假设")}
              </button>
              <button
                type="button"
                className="auto-tab"
                aria-pressed={detailTab === "graveyard"}
                onClick={() => setDetailTab("graveyard")}
              >
                {(topic.stageCounts.rejected ?? 0) > 0
                  ? `${t("墓地")} (${topic.stageCounts.rejected})`
                  : t("墓地")}
              </button>
            </div>

            {detailTab === "live" && (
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
            )}

            {detailTab === "hypotheses" && (
              <div className="auto-list-controls">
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
                      onClick={() => {
                        if (key === "rejected") setDetailTab("graveyard");
                        else setStageFilter(key);
                      }}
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
            )}
          </div>

          {detailTab === "live" && (
            <div className="auto-live-split">
              <div className="auto-stage-wrap">
                <FleetConstellation
                  topic={topic}
                  seats={detail?.seats ?? []}
                  hypotheses={detail?.hypotheses ?? []}
                  events={detail?.events ?? []}
                  latestChecker={latestChecker}
                  isLive={isLive}
                  activeRunner={
                    topicRunnerRunning && topicRun
                      ? { name: topicRun.runnerName, elapsed: topicElapsed }
                      : null
                  }
                  onOpenRunnerLog={openTopicLog}
                  selectedHypId={selectedHypId}
                  onSelectHypothesis={id => {
                    setDetailTab("hypotheses");
                    setStageFilter("all");
                    setSelectedHypId(id);
                  }}
                  onOpenCandidates={() => {
                    setDetailTab("hypotheses");
                    setStageFilter("candidate");
                  }}
                  onOpenCheckerArtifact={openArtifact}
                />
              </div>

              <div className="auto-pane auto-live-feed">
                <div className="auto-pane-scroll">
                  {filteredEvents.length > 0 ? (
                    <ul className="auto-event-list">
                      {filteredEvents.map(ev => {
                        const hasLink = Boolean(ev.runId || ev.sweepId || ev.factorId);
                        return (
                          <li key={String(ev.id)} className="auto-event-item">
                            <div className="auto-event-head">
                              <div className="auto-event-meta">
                                <span className="auto-event-time">{formatClock(ev.timeMs)}</span>
                                <span className="auto-event-seat">{ev.seat}</span>
                                {ev.hypothesisId && <Tag>{ev.hypothesisId}</Tag>}
                                {hasLink && (
                                  <button
                                    type="button"
                                    className="lab-link auto-event-link"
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
                                  {ev.accepted ? t("通过") : t("驳回")}
                                </span>
                              )}
                            </div>
                            <div className="auto-event-summary">{ev.summary}</div>
                          </li>
                        );
                      })}
                    </ul>
                  ) : topicRunnerRunning && topicRun ? (
                    <div className="auto-pane-empty auto-pane-booting" role="status">
                      <span className="auto-live-dot" data-live="true" />
                      {(detail?.seats.length ?? 0) === 0 ? (
                        <>
                          <span>
                            {t("{name} 正在连接并调度席位…", { name: topicRun.runnerName })}
                          </span>
                          <span className="auto-runner-elapsed">{topicElapsed}</span>
                        </>
                      ) : (
                        <span>
                          {feedFilter === "checker"
                            ? t("席位运行中，等待首条 Checker 验收…")
                            : feedFilter === "hub"
                              ? t("席位运行中，等待首条 Hub 动态…")
                              : t("{count} 个席位已接入，等待首条事件…", {
                                  count: topic.seatsActive || detail?.seats.length || 0,
                                })}
                        </span>
                      )}
                    </div>
                  ) : (
                    <div className="auto-pane-empty">{t("暂无审验与协作事件")}</div>
                  )}
                </div>
              </div>
            </div>
          )}

          {detailTab === "hypotheses" && (
            <div className="auto-pane auto-detail-full">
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
                              <td className="auto-id-cell">
                                <span className="auto-hyp-id">{h.id}</span>
                                {h.parentId && (
                                  <span className="auto-hyp-parent">↳ {h.parentId}</span>
                                )}
                              </td>
                              <td title={h.verdictReason || h.thesis || undefined}>
                                <div className="auto-hyp-head">
                                  <span className="auto-hyp-title">{h.title}</span>
                                  {h.family && <span className="auto-hyp-family">{h.family}</span>}
                                </div>
                              </td>
                              <td className="auto-stage-cell">
                                <StatusBadge tone={stageTone(h.stage)}>
                                  {stageLabel(h.stage)}
                                </StatusBadge>
                              </td>
                              <td>
                                <div className="auto-metrics-cell">
                                  {metricEntries.length > 0
                                    ? metricEntries.map(([k, v]) => (
                                        <span
                                          key={k}
                                          className="auto-metric-chip"
                                          data-tone={metricChipTone(k, v)}
                                        >
                                          {formatMetricBadge(k, v)}
                                        </span>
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
                                    {h.plan && (
                                      <div className="auto-detail-line">
                                        <span className="auto-detail-key">{t("预登记")}</span>
                                        <span className="auto-detail-val">
                                          {h.plan.firstDay} – {h.plan.developmentEnd} ·{" "}
                                          {h.plan.period} · H={h.plan.primaryHorizon}
                                        </span>
                                      </div>
                                    )}
                                    {h.plan?.finalDay && (
                                      <div className="auto-detail-line">
                                        <span className="auto-detail-key">{t("留出封存")}</span>
                                        <span className="auto-detail-val">
                                          {topic?.holdoutBegin} – {h.plan.finalDay}
                                        </span>
                                        {h.holdoutRunId && (
                                          <button
                                            type="button"
                                            className="lab-link"
                                            onClick={() =>
                                              context.navigate("workspace.lab-runs", {
                                                params: { run: h.holdoutRunId },
                                              })
                                            }
                                          >
                                            {t("留出回测")}
                                          </button>
                                        )}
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
          )}

          {detailTab === "graveyard" && (
            <div className="auto-pane auto-detail-full">
              <div className="auto-pane-scroll">
                <GraveyardView
                  items={topicGraveyardItems}
                  mode="topic"
                  selectedHypId={selectedHypId}
                  onSelectParent={parentId => {
                    setDetailTab("hypotheses");
                    setStageFilter("all");
                    setSelectedHypId(parentId);
                  }}
                  onOpenArtifact={openArtifact}
                />
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
