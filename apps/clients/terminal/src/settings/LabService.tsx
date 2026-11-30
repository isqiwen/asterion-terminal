import { useEffect, useMemo, useState } from "react";
import { call, type LabInfo, type Snapshot } from "../bridge/client";
import type { CommandHandler } from "../bridge/commands";
import { desktop, type McpClientStatus } from "../bridge/desktop";
import { ActionError, useActionError } from "../host/action-error";
import { getLocale, translate, type MessageValues } from "../i18n";
import { maxLabCores, savePreferences, usePreferences } from "../ui/preferences";
import { StatusBadge, type Tone } from "../ui/StatusBadge";
import { SettingsSection } from "./Section";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

function mcpArgs(root?: string): string[] {
  const args = ["-I", "-B", "-m", "asterion_lab.mcp"];
  const trimmed = root?.trim() ?? "";
  if (
    trimmed &&
    !trimmed.endsWith("/.local/share/asterion") &&
    !trimmed.endsWith("/Library/Application Support/Asterion")
  ) {
    args.push("--root", trimmed);
  }
  return args;
}

function formatMcpSnippet(format: "json" | "toml", info: LabInfo | null): string {
  const command = info?.python_executable?.trim() || "python3";
  const args = mcpArgs(info?.asterion_root);
  if (format === "toml") {
    return [
      '[mcp_servers."asterion-lab"]',
      `command = ${JSON.stringify(command)}`,
      `args = ${JSON.stringify(args)}`,
    ].join("\n");
  }
  return JSON.stringify({ mcpServers: { "asterion-lab": { command, args } } }, null, 2);
}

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
  const [mcpFormat, setMcpFormat] = useState<"json" | "toml">("json");
  const [mcpNotice, setMcpNotice] = useState("");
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
    if (!canManageMcp) return;
    let active = true;
    void desktop().mcpStatus!()
      .then(list => {
        if (active) setMcpClients(list);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [canManageMcp, labInfo?.python_executable, labInfo?.asterion_root]);

  const mcpSnippet = useMemo(() => formatMcpSnippet(mcpFormat, labInfo), [mcpFormat, labInfo]);

  const configureMcpClient = async (
    clientId: McpClientStatus["id"],
    action: "install" | "uninstall",
  ) => {
    setMcpBusy(true);
    setMcpNotice("");
    const ok = await attemptMcp(async () => {
      const updated = await desktop().mcpConfigure!(clientId, action);
      setMcpClients(updated);
    });
    setMcpBusy(false);
    if (ok) setMcpNotice(action === "install" ? t("已写入 MCP 配置") : t("已移除 MCP 配置"));
  };

  const copyMcpSnippet = async () => {
    try {
      await navigator.clipboard.writeText(mcpSnippet);
      setMcpNotice(t("已复制 MCP 配置"));
    } catch {
      /* Clipboard may be unavailable in headless contexts. */
    }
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

      <SettingsSection title={t("外部 AI 接入（MCP）")}>
        {canManageMcp && mcpClients && (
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
                          className="primary"
                          disabled={!canInstall}
                          onClick={() => void configureMcpClient(client.id, "install")}
                        >
                          {client.state === "outdated" ? t("更新配置") : t("一键接入")}
                        </button>
                      )}
                      {(client.state === "configured" || client.state === "outdated") && (
                        <button
                          type="button"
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
        )}

        <div className="settings-mcp-toolbar">
          <div className="settings-mcp-formats" role="group" aria-label={t("配置格式")}>
            <button
              type="button"
              aria-pressed={mcpFormat === "json"}
              onClick={() => setMcpFormat("json")}
            >
              JSON
            </button>
            <button
              type="button"
              aria-pressed={mcpFormat === "toml"}
              onClick={() => setMcpFormat("toml")}
            >
              Codex TOML
            </button>
          </div>
          <button type="button" onClick={() => void copyMcpSnippet()}>
            {t("复制配置")}
          </button>
        </div>
        <pre className="settings-mcp-snippet" tabIndex={0}>
          <code>{mcpSnippet}</code>
        </pre>
        {mcpNotice && (
          <p className="settings-feedback" role="status">
            {mcpNotice}
          </p>
        )}
        <ActionError error={mcpError} />
      </SettingsSection>
    </>
  );
}
