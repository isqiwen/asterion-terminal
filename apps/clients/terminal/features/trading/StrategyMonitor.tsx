import { useRef, useState } from "react";
import { useModalDialog } from "../../src/ui/dialog";
import {
  BrokerState,
  InstanceState,
  type InstanceStatus,
} from "../../src/generated/asterion/trading_pb";
import type { TradingView } from "../../src/host/trading-accounts";
import { decimalText } from "../../src/bridge/decimal";
import { listSeparator } from "../../src/i18n";
import { BackendError, ErrorNotice } from "../../src/i18n/errors";
import { StatusBadge, type Tone } from "../../src/ui/StatusBadge";
import { key, ratioPercent, t } from "./live-shared";
import {
  activeStrategy,
  eventTone,
  parameterText,
  periodText,
  targetRows,
} from "./strategy-instance";

export const instanceStates: Partial<Record<InstanceState, string>> = {
  [InstanceState.STARTING]: "策略正在启动",
  [InstanceState.WARMING]: "正在现场预热",
  [InstanceState.READY]: "策略已就绪",
  [InstanceState.STOPPED]: "已停止",
  [InstanceState.INTERRUPTED]: "已中断",
  [InstanceState.FAILED]: "策略运行失败",
};

const stateTones: Partial<Record<InstanceState, Tone>> = {
  [InstanceState.STARTING]: "attention",
  [InstanceState.WARMING]: "attention",
  [InstanceState.READY]: "ok",
  [InstanceState.INTERRUPTED]: "danger",
  [InstanceState.FAILED]: "danger",
};

const formatBarTime = (ms: bigint) =>
  new Date(Number(ms))
    .toLocaleString("sv-SE", { timeZone: "Asia/Shanghai", hour12: false })
    .slice(5, 16);

export function StrategyMonitor({
  instance,
  account,
  observedAt,
  fresh,
  stopping,
  busy,
  reconcile,
  stop,
  pause,
  flatten,
}: {
  instance?: InstanceStatus;
  account?: TradingView;
  observedAt?: Date;
  fresh: boolean;
  stopping: boolean;
  busy: boolean;
  reconcile?: () => void;
  stop: (id: string) => Promise<boolean>;
  pause: (id: string, paused: boolean) => Promise<boolean>;
  flatten: (id: string) => Promise<boolean>;
}) {
  const [confirm, setConfirm] = useState<{ id: string; action: "stop" | "flatten" }>();
  const [onlyAlerts, setOnlyAlerts] = useState(false);
  const confirmDialog = useRef<HTMLDialogElement>(null);
  const configuration = instance?.instance;
  const confirmOpen = !!(
    confirm &&
    configuration &&
    confirm.id === configuration.id &&
    activeStrategy(instance?.state)
  );
  useModalDialog(confirmDialog, confirmOpen);
  if (!instance || !configuration) return null;
  const positions = account?.positions;
  const positionState = account?.failed
    ? t("服务失联")
    : account?.live && account.live.brokerState !== BrokerState.READY
      ? t("柜台未就绪")
      : account?.live && (!account.live.positionsReconciled || account.live.recoveryRequired)
        ? t("持仓待核对")
        : "";
  const isRunning = activeStrategy(instance.state);
  const allEvents = [...instance.events].reverse();
  const alertEvents = allEvents.filter(event => {
    const tone = eventTone(event.kind);
    return tone === "danger" || tone === "attention";
  });
  const shownEvents = onlyAlerts ? alertEvents : allEvents;
  const shortPkg = configuration.packageName.split(".").at(-1) || configuration.packageName;

  return (
    <section className="strategy-monitor" aria-label={t("策略运行状态")}>
      <div className="strategy-monitor-header">
        <div className="strategy-monitor-title">
          <h2>
            {t("策略实例")} · {configuration.id}
          </h2>
          <StatusBadge tone={fresh ? (stateTones[instance.state] ?? "neutral") : "attention"}>
            <span role="status">
              {t(instanceStates[instance.state] ?? "未知策略状态")}
              {!fresh && ` · ${t("上次已知状态")}`}
            </span>
          </StatusBadge>
          {instance.paused && <StatusBadge tone="attention">{t("暂停新增")}</StatusBadge>}
          {instance.pendingWeights.length > 0 && (
            <StatusBadge tone="attention">
              {t("待换算 {count}", { count: String(instance.pendingWeights.length) })}
            </StatusBadge>
          )}
        </div>
        <div className="strategy-actions strategy-monitor-actions">
          {reconcile && instance.completedSteps > 0n && (
            <button type="button" onClick={reconcile}>
              {t("实盘对账")}
            </button>
          )}
          {reconcile && instance.completedSteps > 0n && isRunning && (
            <span className="ctp-action-divider" aria-hidden="true" />
          )}
          {isRunning && (
            <>
              <button
                type="button"
                disabled={busy || stopping}
                onClick={() => void pause(configuration.id, !instance.paused)}
              >
                {t(instance.paused ? "恢复新增" : "暂停新增")}
              </button>
              <button
                type="button"
                className="danger-quiet"
                disabled={busy || stopping}
                onClick={() => setConfirm({ id: configuration.id, action: "flatten" })}
              >
                {t("平仓")}
              </button>
              <button
                type="button"
                className="danger-quiet"
                disabled={stopping}
                onClick={() => setConfirm({ id: configuration.id, action: "stop" })}
              >
                {t("停止策略并撤单")}
              </button>
            </>
          )}
        </div>
      </div>
      {instance.paused && (
        <p className="subtle strategy-paused-note">{t("已暂停新增：目标只减仓。")}</p>
      )}
      {instance.error && (
        <p className="alert" role="alert">
          <ErrorNotice error={new BackendError("operation_failed", instance.error)} />
        </p>
      )}
      <dl className="strategy-heartbeat">
        <div>
          <dt>{t("已处理完整 K 线批次")}</dt>
          <dd>{instance.completedSteps.toString()}</dd>
        </div>
        <div>
          <dt>{t("最近 K 线")}</dt>
          <dd>{instance.lastBarMs ? formatBarTime(instance.lastBarMs) : "—"}</dd>
        </div>
        <div>
          <dt>{t("策略读取时间")}</dt>
          <dd>
            {observedAt?.toLocaleTimeString("sv-SE", {
              timeZone: "Asia/Shanghai",
              hour12: false,
            }) ?? "—"}
          </dd>
        </div>
        <div>
          <dt>{t("持仓读取时间")}</dt>
          <dd>
            {[
              positions
                ? positions.readAt.toLocaleString("sv-SE", {
                    timeZone: "Asia/Shanghai",
                    hour12: false,
                  })
                : t("持仓未读取"),
              positionState,
              positions && positionState ? t("上次已核对持仓") : "",
            ]
              .filter(Boolean)
              .join(" · ")}
          </dd>
        </div>
        {instance.frozenEquity?.text && (
          <div>
            <dt>{t("换算权益基数")}</dt>
            <dd className="numeric">{decimalText(instance.frozenEquity)}</dd>
          </div>
        )}
        {instance.pendingWeights.length > 0 && (
          <div>
            <dt>{t("待开盘腿")}</dt>
            <dd>
              {instance.pendingWeights
                .map(item => `${key(item.instrument)} (${decimalText(item.weight)})`)
                .join(listSeparator())}
            </dd>
          </div>
        )}
      </dl>
      <div
        className="paper-table strategy-monitor-table"
        role="region"
        aria-label={t("目标与实际持仓")}
        tabIndex={0}
      >
        <table aria-label={t("目标与实际持仓")}>
          <thead>
            <tr>
              <th scope="col">{t("实际合约")}</th>
              <th scope="col" className="numeric">
                {instance.lastDecision
                  ? t("目标（批次 {n}）", { n: instance.lastDecision.sequence.toString() })
                  : t("目标")}
              </th>
              <th scope="col" className="numeric">
                {t("实际净持仓")}
              </th>
              <th scope="col" className="numeric">
                {t("偏差")}
              </th>
            </tr>
          </thead>
          <tbody>
            {targetRows(instance, positions?.rows, account?.live?.workingOrders).map(row => (
              <tr key={row.label} data-off={row.off || undefined}>
                <td>{row.label}</td>
                <td className="numeric">{row.target}</td>
                <td className="numeric">{row.net}</td>
                <td
                  className="numeric strategy-delta"
                  data-drift-state={
                    row.off && row.working !== undefined && instance.state === InstanceState.READY
                      ? t(row.working ? "挂单中" : "无挂单")
                      : undefined
                  }
                  data-working={row.working || undefined}
                >
                  {row.delta}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {allEvents.length > 0 && (
        <div className="strategy-events-section">
          <div className="strategy-events-header">
            <h3>{t("最近事件")}</h3>
            {alertEvents.length > 0 && (
              <div className="tabs strategy-event-filter" role="group" aria-label={t("筛选事件")}>
                <button
                  type="button"
                  aria-pressed={!onlyAlerts}
                  onClick={() => setOnlyAlerts(false)}
                >
                  {t("全部 ({n})", { n: String(allEvents.length) })}
                </button>
                <button type="button" aria-pressed={onlyAlerts} onClick={() => setOnlyAlerts(true)}>
                  {t("仅告警 ({n})", { n: String(alertEvents.length) })}
                </button>
              </div>
            )}
          </div>
          <ul className="strategy-events">
            {shownEvents.map(event => (
              <li key={`${event.timeMs}-${event.text}`} data-tone={eventTone(event.kind)}>
                {new Date(Number(event.timeMs)).toLocaleTimeString("sv-SE", {
                  timeZone: "Asia/Shanghai",
                  hour12: false,
                })}{" "}
                · {event.text}
              </li>
            ))}
          </ul>
        </div>
      )}
      <details className="strategy-config-details">
        <summary>
          {t("启动配置")} · {shortPkg} · {configuration.packageVersion} ·{" "}
          {periodText(configuration.period)}
        </summary>
        <dl>
          <dt>{t("已部署版本")}</dt>
          <dd>
            {configuration.packageName} · {configuration.packageVersion}
          </dd>
          <dt>{t("实际合约")}</dt>
          <dd>
            {[
              ...configuration.instruments.map(key),
              ...configuration.series.map(item => `${item.exchange}.${item.product}`),
            ].join(listSeparator())}
          </dd>
          <dt>{t("K 线周期")}</dt>
          <dd>{periodText(configuration.period)}</dd>
          {configuration.warmup?.datasetVersion && (
            <>
              <dt>{t("历史预热")}</dt>
              <dd>
                {configuration.warmup.datasetVersion} · {configuration.warmup.sha256.slice(0, 12)}
              </dd>
            </>
          )}
          <dt>{t("参数覆盖")}</dt>
          <dd>
            {Object.entries(configuration.params)
              .map(([name, value]) => `${name} = ${parameterText(value)}`)
              .join(listSeparator()) || t("使用默认参数")}
          </dd>
          {configuration.weightLimits && (
            <>
              <dt>{t("总绝对权重预算")}</dt>
              <dd>{decimalText(configuration.weightLimits.gross)}</dd>
              <dt>{t("净权重绝对值预算")}</dt>
              <dd>{decimalText(configuration.weightLimits.net)}</dd>
              {configuration.weightLimits.maxMarginRatio?.text && (
                <>
                  <dt>{t("保证金率上限")}</dt>
                  <dd>{`${ratioPercent(decimalText(configuration.weightLimits.maxMarginRatio))}%`}</dd>
                </>
              )}
              {configuration.weightLimits.minRebalanceWeight?.text && (
                <>
                  <dt>{t("最小调仓偏离")}</dt>
                  <dd>{decimalText(configuration.weightLimits.minRebalanceWeight)}</dd>
                </>
              )}
            </>
          )}
          {configuration.execution &&
            (configuration.execution.aggressiveTicks > 0 ||
              configuration.execution.maxReprices > 0 ||
              configuration.execution.twapSlices > 1 ||
              configuration.execution.maxSpreadTicks > 0) && (
              <>
                <dt>{t("实盘执行选项")}</dt>
                <dd>
                  {[
                    configuration.execution.aggressiveTicks > 0
                      ? t("超价 {n} 跳", { n: String(configuration.execution.aggressiveTicks) })
                      : "",
                    configuration.execution.maxReprices > 0
                      ? t("追价 {n} 次 / {ms}ms", {
                          n: String(configuration.execution.maxReprices),
                          ms: String(configuration.execution.repriceIntervalMs || 3000),
                        })
                      : "",
                    configuration.execution.twapSlices > 1
                      ? t("TWAP {n} 片 / {ms}ms", {
                          n: String(configuration.execution.twapSlices),
                          ms: String(configuration.execution.twapIntervalMs || 5000),
                        })
                      : "",
                    configuration.execution.maxSpreadTicks > 0
                      ? t("价差上限 {n} 跳", { n: String(configuration.execution.maxSpreadTicks) })
                      : "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </dd>
              </>
            )}
        </dl>
      </details>
      {confirmOpen && (
        <dialog
          ref={confirmDialog}
          className="order-confirm"
          role="alertdialog"
          aria-label={t("确认操作")}
          onCancel={event => {
            event.preventDefault();
            if (!stopping) setConfirm(undefined);
          }}
          onClose={event => {
            if (!event.currentTarget.open && !stopping) setConfirm(undefined);
          }}
        >
          <p>
            {confirm.action === "stop"
              ? t("停止实例 {id} 并撤销它的挂单？持仓保留。", { id: confirm.id })
              : t("平掉实例 {id} 的持仓？实例暂停新增，继续运行。", { id: confirm.id })}
          </p>
          <button
            type="button"
            className="danger"
            disabled={stopping || (confirm.action !== "stop" && busy)}
            onClick={() =>
              void (confirm.action === "stop" ? stop(confirm.id) : flatten(confirm.id)).then(
                done => {
                  if (done) setConfirm(undefined);
                },
              )
            }
          >
            {t(confirm.action === "stop" ? "确认停止并撤单" : "确认平仓")}
          </button>
          <button type="button" autoFocus disabled={stopping} onClick={() => setConfirm(undefined)}>
            {t("取消")}
          </button>
        </dialog>
      )}
    </section>
  );
}
