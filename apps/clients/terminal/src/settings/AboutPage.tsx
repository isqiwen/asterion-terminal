import { useState } from "react";
import { call, type LabInfo, type Snapshot } from "../bridge/client";
import { marketData } from "../bridge/market-data";
import { tradingCall } from "../bridge/trading";
import { warehouseData } from "../bridge/warehouse-data";
import { LocalLogsButton } from "../host/components/LocalLogsButton";
import { translate, type MessageValues } from "../i18n";
import { Icon } from "../ui/Icon";
import version from "../../../../../VERSION?raw";
import { formatBytes } from "./LabService";
import { SettingsSection } from "./Section";

const t = (key: string, values?: MessageValues) => translate("host", key, values);

const licenses: readonly [string, string][] = [
  ["Electron", "MIT"],
  ["React / React DOM", "MIT"],
  ["CodeMirror 6", "MIT"],
  ["TanStack Virtual", "MIT"],
  ["Protobuf", "BSD-3-Clause"],
  ["@bufbuild/protobuf", "Apache-2.0"],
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

export function AboutPage({ snapshot }: { snapshot: Snapshot | null }) {
  const [diagCopying, setDiagCopying] = useState(false);
  const [diagCopied, setDiagCopied] = useState(false);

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

      const labInfo = await withTimeout(call("lab.info", {}), 3000)
        .then(result =>
          result && typeof result === "object"
            ? ((result as { lab_info?: LabInfo }).lab_info ?? null)
            : null,
        )
        .catch(() => null);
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

  const runtime = runtimeSummary();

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
          <dd>
            <code className="client-fingerprint">{snapshot?.client_fingerprint}</code>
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
