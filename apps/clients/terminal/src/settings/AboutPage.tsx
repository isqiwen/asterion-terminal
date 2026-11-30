import { useEffect, useState } from "react";
import { call, type LabInfo, type Snapshot } from "../bridge/client";
import type { CommandHandler } from "../bridge/commands";
import { marketData } from "../bridge/market-data";
import { tradingCall } from "../bridge/trading";
import { warehouseData } from "../bridge/warehouse-data";
import { ActionError, useActionError } from "../host/action-error";
import { LocalLogsButton } from "../host/components/LocalLogsButton";
import { getLocale, translate, type MessageValues } from "../i18n";
import { Icon } from "../ui/Icon";
import { StatusBadge, type Tone } from "../ui/StatusBadge";
import version from "../../../../../VERSION?raw";
import { SettingsSection } from "./Section";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

const licenses: readonly [string, string][] = [
  ["TradingView Lightweight Charts™", "Apache-2.0"],
  ["Electron", "MIT"],
  ["React / React DOM", "MIT"],
  ["CodeMirror 6", "MIT"],
  ["TanStack Virtual", "MIT"],
  ["Protocol Buffers / Bufbuild", "BSD-3-Clause / Apache-2.0"],
  ["DuckDB", "MIT"],
  ["Polars", "MIT"],
  ["NumPy / SciPy", "BSD-3-Clause"],
  ["QuantStats", "Apache-2.0"],
  ["OpenSSL", "Apache-2.0"],
  ["Asio", "BSL-1.0"],
  ["nlohmann/json", "MIT"],
  ["spdlog", "MIT"],
  ["SQLite", "Public Domain"],
  ["pybind11", "BSD-3-Clause"],
];

function isMacPlatform(): boolean {
  const platform = window.asterionDesktop?.platform;
  if (platform) return platform === "darwin";
  return typeof navigator !== "undefined" && /mac/i.test(navigator.platform);
}

function runtimeSummary(): string {
  const bridge = window.asterionDesktop;
  if (!bridge) return "";
  const os =
    bridge.platform === "darwin"
      ? "macOS"
      : bridge.platform === "linux"
        ? "Linux"
        : bridge.platform;
  const parts = [[os, bridge.arch].filter(Boolean).join(" ")];
  if (bridge.versions?.electron) parts.push(`Electron ${bridge.versions.electron}`);
  if (bridge.versions?.chrome) parts.push(`Chromium ${bridge.versions.chrome}`);
  return parts.join(" · ");
}

function formatBytes(bytes: number): string {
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

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error("timeout")), ms);
    promise.then(
      value => {
        window.clearTimeout(timer);
        resolve(value);
      },
      error => {
        window.clearTimeout(timer);
        reject(error);
      },
    );
  });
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

export function AboutPage({
  snapshot,
  busy,
  trade,
}: {
  snapshot: Snapshot | null;
  busy: boolean;
  trade: CommandHandler;
}) {
  const [pinCopied, setPinCopied] = useState(false);
  const [diagCopying, setDiagCopying] = useState(false);
  const [diagCopied, setDiagCopied] = useState(false);
  const [labInfo, setLabInfo] = useState<LabInfo | null>(null);
  const [labNotice, setLabNotice] = useState("");
  const [labWorking, setLabWorking] = useState(false);
  const { error: labError, attempt: attemptLab } = useActionError();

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

  const refreshLabInfo = async () => {
    try {
      const result = (await call("lab.info", {})) as { lab_info?: LabInfo };
      if (result?.lab_info) setLabInfo(result.lab_info);
    } catch {
      /* Ignore read failure when isolated from native backend. */
    }
  };

  const copyFingerprint = () => {
    const fingerprint = snapshot?.client_fingerprint;
    if (!fingerprint) return;
    void navigator.clipboard?.writeText(fingerprint).then(() => {
      setPinCopied(true);
      window.setTimeout(() => setPinCopied(false), 1500);
    });
  };

  const copyDiagnostics = async () => {
    if (diagCopying) return;
    setDiagCopying(true);
    try {
      const lines: string[] = [
        `Asterion Terminal ${version.trim()}${snapshot ? ` (${snapshot.diagnostics.commit})` : ""}`,
      ];
      const runtime = runtimeSummary();
      if (runtime) lines.push(`Runtime: ${runtime}`);
      if (snapshot?.client_fingerprint)
        lines.push(`Client Fingerprint: ${snapshot.client_fingerprint.slice(0, 12)}…`);
      if (snapshot?.diagnostics.log_directory)
        lines.push(`Logs: ${snapshot.diagnostics.log_directory}`);

      const labParts = [snapshot?.lab?.state ?? "stopped"];
      if (snapshot?.lab?.pid) labParts.push(`pid ${snapshot.lab.pid}`);
      if (labInfo?.python_version) labParts.push(`Python ${labInfo.python_version}`);
      if (labInfo) labParts.push(`cache ${formatBytes(labInfo.cache_bytes)}`);
      lines.push(`Lab: ${labParts.join(", ")}`);

      const probes: Promise<string>[] = [];
      const market = snapshot?.market_endpoint;
      if (market && !("error" in market)) {
        probes.push(
          withTimeout(marketData({ case: "getStatus", value: {} }), 3000)
            .then(
              status => `Market: ${market.host}:${market.port} (${status.version || "unknown"})`,
            )
            .catch(() => `Market: ${market.host}:${market.port} (offline)`),
        );
      }
      const warehouse = snapshot?.warehouse_endpoint;
      if (warehouse && !("error" in warehouse)) {
        probes.push(
          withTimeout(warehouseData({ case: "getStatus", value: {} }), 3000)
            .then(
              status =>
                `Warehouse: ${warehouse.host}:${warehouse.port} (${status.version || "unknown"})`,
            )
            .catch(() => `Warehouse: ${warehouse.host}:${warehouse.port} (offline)`),
        );
      }
      for (const conn of snapshot?.trading_connections ?? []) {
        if ("error" in conn) continue;
        const name = conn.instance || conn.id;
        probes.push(
          withTimeout(tradingCall(conn.id, { case: "getHealth", value: {} }), 3000)
            .then(
              health =>
                `Trading [${name}]: ${conn.host}:${conn.port} (${health.version || "unknown"})`,
            )
            .catch(() => `Trading [${name}]: ${conn.host}:${conn.port} (offline)`),
        );
      }
      const serviceLines = await Promise.all(probes);
      lines.push(...serviceLines);
      await navigator.clipboard?.writeText(lines.join("\n"));
      setDiagCopied(true);
      window.setTimeout(() => setDiagCopied(false), 1500);
    } finally {
      setDiagCopying(false);
    }
  };

  const clearCache = async () => {
    setLabWorking(true);
    setLabNotice("");
    const ok = await attemptLab(async () => {
      await trade("lab.cache.clear");
      await refreshLabInfo();
    });
    setLabWorking(false);
    if (ok) {
      setLabInfo(previous => (previous ? { ...previous, cache_bytes: 0 } : previous));
      setLabNotice(t("已清理缓存"));
    }
  };

  const restartLab = async () => {
    setLabWorking(true);
    setLabNotice("");
    const ok = await attemptLab(async () => {
      await trade("lab.restart");
      await refreshLabInfo();
    });
    setLabWorking(false);
    if (ok) setLabNotice(t("已重启 Lab"));
  };

  const mac = isMacPlatform();
  const mod = mac ? "⌘" : "Ctrl+";
  const shortcuts: readonly [string, string][] = [
    [`${mod}1 – ${mod}4`, t("切换工作区")],
    [`${mod}K`, t("打开命令面板")],
    [`${mod},`, t("打开终端设置")],
    [`${mod}B`, t("收起 / 展开导航栏")],
    ["Ctrl+Tab", t("切换子视图")],
    [`${mod}Enter`, t("保存并运行（研究）")],
    [`${mod}S`, t("保存源码（研究）")],
    ["Esc", t("关闭浮层或抽屉")],
    [mac ? "⌃⌘F" : "F11", t("切换全屏")],
    [`${mod}W`, t("关闭设置窗口")],
  ];

  const runtime = runtimeSummary();
  const status = labStatusView(snapshot);
  const actionsDisabled = busy || labWorking;

  return (
    <>
      <SettingsSection
        title="Asterion Terminal"
        actions={
          <button type="button" disabled={diagCopying} onClick={() => void copyDiagnostics()}>
            <Icon name={diagCopied ? "check" : "copy"} size={14} />
            {t(diagCopied ? "已复制" : "复制诊断信息")}
          </button>
        }
      >
        <dl className="settings-facts">
          <dt>{t("版本")}</dt>
          <dd>
            <code>
              {version.trim()}
              {snapshot && ` (${snapshot.diagnostics.commit})`}
            </code>
          </dd>
          {runtime && (
            <>
              <dt>{t("运行环境")}</dt>
              <dd>
                <code>{runtime}</code>
              </dd>
            </>
          )}
          <dt title={t("在行情服务、数据服务和交易主机登记这个指纹")}>{t("本机证书指纹")}</dt>
          <dd className="settings-fact-action">
            <code className="client-fingerprint">{snapshot?.client_fingerprint}</code>
            {snapshot?.client_fingerprint && (
              <button type="button" className="settings-inline-button" onClick={copyFingerprint}>
                <Icon name={pinCopied ? "check" : "copy"} size={13} />
                {t(pinCopied ? "已复制" : "复制")}
              </button>
            )}
          </dd>
          {snapshot?.diagnostics.log_directory && (
            <>
              <dt>{t("本机日志目录")}</dt>
              <dd className="settings-fact-action">
                <code>{snapshot.diagnostics.log_directory}</code>
                <LocalLogsButton />
              </dd>
            </>
          )}
        </dl>
      </SettingsSection>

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
          <dt>{t("数据缓存")}</dt>
          <dd>
            <code title={labInfo?.cache_directory}>
              {labInfo ? formatBytes(labInfo.cache_bytes) : "—"}
            </code>
          </dd>
          {snapshot?.lab?.error && (
            <>
              <dt>{t("状态")}</dt>
              <dd className="settings-error-inline">{snapshot.lab.error}</dd>
            </>
          )}
        </dl>
        {labNotice && (
          <p className="settings-feedback" role="status">
            {labNotice}
          </p>
        )}
        <ActionError error={labError} />
      </SettingsSection>

      <SettingsSection title={t("快捷键")}>
        <ul className="settings-shortcuts">
          {shortcuts.map(([keys, label]) => (
            <li key={keys}>
              <span>{label}</span>
              <kbd>{keys}</kbd>
            </li>
          ))}
        </ul>
      </SettingsSection>

      <SettingsSection title={t("开源许可")}>
        <dl className="settings-facts">
          {/* The chart library's licence asks for this credit; here instead of under every chart. */}
          <dt>{t("图表")}</dt>
          <dd>
            <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">
              TradingView Lightweight Charts™ · © 2025 TradingView, Inc.
            </a>
          </dd>
        </dl>
        <details className="settings-licenses">
          <summary>{t("第三方开源组件许可")}</summary>
          <dl className="settings-license-list">
            {licenses.map(([name, license]) => (
              <div key={name}>
                <dt>{name}</dt>
                <dd>{license}</dd>
              </div>
            ))}
          </dl>
        </details>
      </SettingsSection>
    </>
  );
}
