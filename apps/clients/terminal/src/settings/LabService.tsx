import { useEffect, useState } from "react";
import { call, type LabInfo, type Snapshot } from "../bridge/client";
import type { CommandHandler } from "../bridge/commands";
import {
  desktop,
  joinModelSpec,
  resolveEffortOptions,
  splitModelSpec,
  type AiModelOption,
  type AiRunnerId,
  type AiRunnerInfo,
  type McpClientStatus,
} from "../bridge/desktop";
import { ActionError, useActionError } from "../host/action-error";
import { getLocale, translate, type MessageValues } from "../i18n";
import { maxLabCores, savePreferences, usePreferences } from "../ui/preferences";
import { StatusBadge, type Tone } from "../ui/StatusBadge";
import { SettingsSection } from "./Section";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

function mcpStateView(state: McpClientStatus["state"]): { tone: Tone; label: string } {
  if (state === "configured") return { tone: "ok", label: t("已接入") };
  if (state === "outdated") return { tone: "attention", label: t("路径已变更") };
  if (state === "error") return { tone: "danger", label: t("配置异常") };
  return { tone: "neutral", label: t("未接入") };
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toLocaleString(getLocale(), { maximumFractionDigits: 1 })} ${units[index]}`;
}

function labStatusView(snapshot: Snapshot | null): { tone: Tone; label: string } {
  const state = snapshot?.lab?.state;
  if (state === "ready") return { tone: "ok", label: t("运行中") };
  if (state === "starting") return { tone: "neutral", label: t("启动中") };
  if (state === "restarting") return { tone: "attention", label: t("重启中") };
  return { tone: "neutral", label: t("未启动") };
}

function pythonStateLabel(state: LabInfo["python_state"]): string {
  if (state === "ready") return t("已就绪");
  if (state === "installing") return t("安装中");
  if (state === "failed") return t("失败");
  return t("未就绪");
}

export function LabService({
  snapshot,
  busy,
  trade,
}: {
  snapshot: Snapshot | null;
  busy: boolean;
  trade: CommandHandler;
}) {
  const [labInfo, setLabInfo] = useState<LabInfo | null>(null);
  const [notice, setNotice] = useState("");
  const [working, setWorking] = useState(false);
  const [mcpClients, setMcpClients] = useState<McpClientStatus[] | null>(null);
  const [aiRunners, setAiRunners] = useState<AiRunnerInfo[] | null>(null);
  const [aiModelsByRunner, setAiModelsByRunner] = useState<
    Partial<Record<AiRunnerId, AiModelOption[]>>
  >({});
  const [mcpBusy, setMcpBusy] = useState(false);
  const { error, attempt } = useActionError();
  const { error: openError, attempt: attemptOpen } = useActionError();
  const { error: mcpError, attempt: attemptMcp } = useActionError();
  const preferences = usePreferences();
  const totalCores = maxLabCores();
  const autoCores = Math.max(1, totalCores - 1);
  const canOpenResearch = typeof window.asterionDesktop?.openResearch === "function";
  const canManageMcp =
    typeof window.asterionDesktop?.mcpStatus === "function" &&
    typeof window.asterionDesktop?.mcpConfigure === "function";
  const canReadAiState = typeof window.asterionDesktop?.aiState === "function";

  useEffect(() => {
    let active = true;
    void call("lab.info", {})
      .then(result => {
        if (!active || !result || typeof result !== "object") return;
        const info = (result as { lab_info?: LabInfo }).lab_info;
        if (info) setLabInfo(info);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [snapshot?.lab?.state, snapshot?.lab?.pid]);

  useEffect(() => {
    const readMcp = window.asterionDesktop?.mcpStatus;
    if (typeof readMcp !== "function") return;
    let active = true;
    void readMcp()
      .then(list => {
        if (active) setMcpClients(list);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [canManageMcp, labInfo?.python_executable, labInfo?.asterion_root]);

  useEffect(() => {
    const readAi = window.asterionDesktop?.aiState;
    if (typeof readAi !== "function") return;
    let active = true;
    void readAi()
      .then(state => {
        if (active) setAiRunners(state.runners);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [canReadAiState, mcpClients]);

  const configureMcpClient = async (
    clientId: McpClientStatus["id"],
    action: "install" | "uninstall",
  ) => {
    setMcpBusy(true);
    await attemptMcp(async () => {
      const updated = await desktop().mcpConfigure!(clientId, action);
      setMcpClients(updated);
    });
    setMcpBusy(false);
  };

  const refreshLabInfo = async () => {
    try {
      const result = (await call("lab.info", {})) as { lab_info?: LabInfo };
      if (result?.lab_info) setLabInfo(result.lab_info);
    } catch {
      /* Ignore read failure when isolated from native backend. */
    }
  };

  const clearCache = async () => {
    setWorking(true);
    setNotice("");
    const ok = await attempt(async () => {
      await trade("lab.cache.clear");
      await refreshLabInfo();
    });
    setWorking(false);
    if (ok) {
      setLabInfo(previous => (previous ? { ...previous, cache_bytes: 0 } : previous));
      setNotice(t("已清理缓存"));
    }
  };

  const restartLab = async () => {
    setWorking(true);
    setNotice("");
    const ok = await attempt(async () => {
      await trade("lab.restart");
      await refreshLabInfo();
    });
    setWorking(false);
    if (ok) setNotice(t("已重启 Lab"));
  };

  const status = labStatusView(snapshot);
  const actionsDisabled = busy || working;
  const autoRunner = aiRunners?.find(item => item.available) ?? null;
  const effectiveRunner =
    (preferences.aiRunner
      ? aiRunners?.find(item => item.id === preferences.aiRunner && item.available)
      : null) ?? autoRunner;
  const effectiveRunnerId = effectiveRunner?.id ?? null;

  useEffect(() => {
    if (!effectiveRunnerId) return;
    const readModels = window.asterionDesktop?.aiModels;
    if (typeof readModels !== "function") return;
    let active = true;
    void readModels(effectiveRunnerId)
      .then(models => {
        if (active) {
          setAiModelsByRunner(prev => ({ ...prev, [effectiveRunnerId]: models }));
        }
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [effectiveRunnerId]);

  const effectiveModels = effectiveRunnerId ? (aiModelsByRunner[effectiveRunnerId] ?? []) : [];
  const selectedModel = effectiveRunnerId ? (preferences.aiModels?.[effectiveRunnerId] ?? "") : "";
  const { model: selectedModelId, effort: selectedEffort } = splitModelSpec(selectedModel);
  const { efforts: selectedEfforts, defaultEffort: selectedDefaultEffort } = resolveEffortOptions(
    effectiveModels,
    selectedModelId,
  );

  return (
    <>
      <SettingsSection
        title={t("本机研究服务")}
        badge={<StatusBadge tone={status.tone}>{status.label}</StatusBadge>}
        actions={
          <>
            <button
              type="button"
              disabled={actionsDisabled || (labInfo !== null && labInfo.cache_bytes === 0)}
              onClick={() => void clearCache()}
            >
              {t("清理缓存")}
            </button>
            <button type="button" disabled={actionsDisabled} onClick={() => void restartLab()}>
              {t("重启 Lab")}
            </button>
          </>
        }
      >
        <dl className="settings-facts">
          <dt>{t("Python 运行时")}</dt>
          <dd>
            <code>
              {labInfo
                ? `${labInfo.python_version ? `Python ${labInfo.python_version} · ` : ""}${pythonStateLabel(labInfo.python_state)}`
                : "—"}
            </code>
          </dd>
          {snapshot?.lab?.pid ? (
            <>
              <dt>{t("进程 PID")}</dt>
              <dd>
                <code>{snapshot.lab.pid}</code>
              </dd>
            </>
          ) : null}
          {snapshot?.research_directory && (
            <>
              <dt>{t("策略目录")}</dt>
              <dd className="settings-fact-action">
                <code>{snapshot.research_directory}</code>
                {canOpenResearch && (
                  <span>
                    <button
                      type="button"
                      onClick={() => void attemptOpen(() => desktop().openResearch!())}
                    >
                      {t("打开策略目录")}
                    </button>
                    <ActionError error={openError} />
                  </span>
                )}
              </dd>
            </>
          )}
          <dt>{t("数据缓存")}</dt>
          <dd>
            <code>{labInfo ? formatBytes(labInfo.cache_bytes) : "—"}</code>
          </dd>
          {labInfo?.cache_directory && (
            <>
              <dt>{t("缓存目录")}</dt>
              <dd>
                <code>{labInfo.cache_directory}</code>
              </dd>
            </>
          )}
          {snapshot?.lab?.error && (
            <>
              <dt>{t("状态")}</dt>
              <dd className="settings-error-inline">{snapshot.lab.error}</dd>
            </>
          )}
        </dl>
        {notice && (
          <p className="settings-feedback" role="status">
            {notice}
          </p>
        )}
        <ActionError error={error} />
      </SettingsSection>

      <SettingsSection title={t("计算资源")}>
        <div className="settings-fields">
          <label className="settings-field">
            {t("并行任务数")}
            <select
              aria-label={t("并行任务数")}
              value={String(preferences.labProcesses)}
              onChange={event =>
                savePreferences({
                  ...preferences,
                  labProcesses: Number(event.target.value) || 0,
                })
              }
            >
              <option value="0">{t("自动（{count}）", { count: autoCores })}</option>
              {Array.from({ length: totalCores }, (_, index) => index + 1).map(count => (
                <option key={count} value={String(count)}>
                  {count}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="settings-toggles">
          <label className="settings-toggle">
            <input
              type="checkbox"
              checked={preferences.preventSleepOnLab}
              onChange={event =>
                savePreferences({
                  ...preferences,
                  preventSleepOnLab: event.target.checked,
                })
              }
            />
            <span>
              <strong>{t("运行研究任务时阻止系统休眠")}</strong>
            </span>
          </label>
        </div>
      </SettingsSection>

      {canManageMcp && mcpClients && (
        <SettingsSection title={t("外部 AI 接入（MCP）")}>
          {aiRunners && (
            <div className="settings-fields">
              <label className="settings-field">
                {t("默认 AI 启动器")}
                <select
                  aria-label={t("默认 AI 启动器")}
                  value={preferences.aiRunner ?? ""}
                  onChange={event =>
                    savePreferences({
                      ...preferences,
                      aiRunner: event.target.value as "" | AiRunnerId,
                    })
                  }
                >
                  <option value="">
                    {autoRunner ? t("自动（{name}）", { name: autoRunner.name }) : t("自动")}
                  </option>
                  {aiRunners.map(runner => (
                    <option key={runner.id} value={runner.id} disabled={!runner.available}>
                      {runner.available ? runner.name : `${runner.name} · ${t("未安装")}`}
                    </option>
                  ))}
                </select>
              </label>
              {effectiveRunnerId && (
                <label className="settings-field">
                  {t("默认模型")}
                  <select
                    aria-label={t("默认模型")}
                    value={selectedModelId}
                    onChange={event => {
                      const next = { ...(preferences.aiModels ?? {}) };
                      const nextModel = event.target.value.trim();
                      const nextEfforts = resolveEffortOptions(effectiveModels, nextModel).efforts;
                      const keptEffort = nextEfforts.includes(selectedEffort) ? selectedEffort : "";
                      const value = joinModelSpec(nextModel, keptEffort);
                      if (value) next[effectiveRunnerId] = value;
                      else delete next[effectiveRunnerId];
                      savePreferences({ ...preferences, aiModels: next });
                    }}
                  >
                    <option value="">{t("默认（跟随 CLI）")}</option>
                    {selectedModelId && !effectiveModels.some(m => m.id === selectedModelId) && (
                      <option value={selectedModelId}>{selectedModelId}</option>
                    )}
                    {effectiveModels.map(model => (
                      <option key={model.id} value={model.id}>
                        {model.label}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {effectiveRunnerId && selectedEfforts.length > 0 && (
                <label className="settings-field">
                  {t("思考程度")}
                  <select
                    aria-label={t("思考程度")}
                    value={selectedEffort}
                    onChange={event => {
                      const next = { ...(preferences.aiModels ?? {}) };
                      const value = joinModelSpec(selectedModelId, event.target.value);
                      if (value) next[effectiveRunnerId] = value;
                      else delete next[effectiveRunnerId];
                      savePreferences({ ...preferences, aiModels: next });
                    }}
                  >
                    <option value="">
                      {selectedDefaultEffort
                        ? `${t("默认")} (${selectedDefaultEffort})`
                        : t("默认")}
                    </option>
                    {selectedEfforts.map(level => (
                      <option key={level} value={level}>
                        {level}
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>
          )}
          <div className="settings-list">
            {mcpClients.map(client => {
              const view = mcpStateView(client.state);
              const canInstall = Boolean(labInfo?.python_executable) && !mcpBusy;
              return (
                <div key={client.id} className="settings-item">
                  <div className="settings-item-header">
                    <div className="settings-item-title">
                      <h3>{client.name}</h3>
                      <StatusBadge tone={view.tone}>{view.label}</StatusBadge>
                    </div>
                    <div className="settings-actions">
                      {client.state !== "configured" && (
                        <button
                          type="button"
                          disabled={!canInstall}
                          onClick={() => void configureMcpClient(client.id, "install")}
                        >
                          {client.state === "outdated" ? t("更新") : t("接入")}
                        </button>
                      )}
                      {(client.state === "configured" || client.state === "outdated") && (
                        <button
                          type="button"
                          className="danger-quiet"
                          disabled={mcpBusy}
                          onClick={() => void configureMcpClient(client.id, "uninstall")}
                        >
                          {t("移除")}
                        </button>
                      )}
                    </div>
                  </div>
                  <p>
                    <code>{client.configPath}</code>
                  </p>
                  {client.error && <p className="settings-error-inline">{client.error}</p>}
                </div>
              );
            })}
          </div>
          <ActionError error={mcpError} />
        </SettingsSection>
      )}
    </>
  );
}
