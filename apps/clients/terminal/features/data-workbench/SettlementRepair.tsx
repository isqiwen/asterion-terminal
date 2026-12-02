import { useState } from "react";
import { rerunBacktest } from "../../src/bridge/lab";
import { warehouseData } from "../../src/bridge/warehouse-data";
import { Table, TaskState } from "../../src/generated/asterion/warehouse_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useWorkspaceDraft } from "../../src/host/workspace/drafts";
import { useWarehousePoll } from "../../src/host/warehouse";
import { BackendError, remoteError } from "../../src/i18n/errors";
import { startAcquisition, t } from "./dataset";

export function SettlementRepair({ context }: { context: TerminalContext }) {
  const { contract = "", exchange = "", day = "", fee, run } = context.workspaceParams!;
  const [taskId, setTaskId] = useWorkspaceDraft(
    JSON.stringify([context.snapshot?.warehouse_endpoint, contract, day, run]),
    "",
  );
  const [lastDay, setLastDay] = useState(day);
  const [busy, setBusy] = useState(false);
  const action = useActionError();
  const options = useWarehousePoll(
    () => warehouseData({ case: "getAcquisitionOptions", value: {} }),
    [],
    true,
  );
  const status = useWarehousePoll(async () => {
    const task = taskId
      ? await warehouseData({ case: "getAcquisitionTask", value: { id: taskId } }).catch(error => {
          if (error instanceof BackendError && error.code === "not_found") return undefined;
          throw error;
        })
      : undefined;
    const { dataset } = await warehouseData({ case: "getDatasetSummary", value: {} });
    const version = dataset?.version ?? "";
    let ready = false;
    if (version) {
      const page = await warehouseData({
        case: "getTableRows",
        value: { dataset: { version }, table: Table.SETTLEMENT, exchange, product: contract, day },
      });
      const required = ["long_margin_rate", "short_margin_rate", "fee_rate", "fee_per_lot"];
      if (fee === "today") required.push("close_today_fee_rate", "close_today_fee_per_lot");
      ready = page.rows.some(
        row =>
          row.values[page.columns.indexOf("contract")] === contract &&
          required.every(field => Boolean(row.values[page.columns.indexOf(field)])),
      );
    }
    return { taskId, task, version, ready };
  }, [taskId, contract, day, fee, exchange]);
  const current = status.value;
  const task = current?.task;
  const pending = Boolean(
    taskId &&
    (current?.taskId !== taskId ||
      status.error ||
      (task && [TaskState.QUEUED, TaskState.RUNNING].includes(task.state))),
  );
  const available = options.value?.tables.some(
    item => item.table === Table.SETTLEMENT && item.exchanges.includes(exchange),
  );
  const act = async (work: () => Promise<void>) => {
    setBusy(true);
    try {
      await action.attempt(work);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="data-dataset">
      <div className="data-toolbar">
        <button type="button" onClick={() => context.navigate("workspace.data-dataset", {})}>
          {t("返回采集")}
        </button>
        <strong>{t("结算参数")}</strong> <code>{contract}</code> <time>{day}</time>
      </div>
      <div className="data-toolbar">
        <label>
          {t("补采至")}{" "}
          <input type="date" min={day} value={lastDay} onChange={e => setLastDay(e.target.value)} />
        </label>
        <button
          type="button"
          disabled={!available || !lastDay || lastDay < day || busy || pending}
          onClick={() =>
            void act(async () => {
              const id = taskId && !task ? taskId : `repair-${crypto.randomUUID()}`;
              try {
                await startAcquisition({
                  id,
                  table: Table.SETTLEMENT,
                  refetch: true,
                  exchanges: [exchange],
                  instruments: [],
                  firstDay: day,
                  lastDay,
                });
              } finally {
                setTaskId(id);
              }
            })
          }
        >
          {t("补采结算参数")}
        </button>
        {taskId && <code>{taskId}</code>}
        {current && (
          <span role="status">
            {pending
              ? t("采集中")
              : current.ready
                ? t("已发布所需参数")
                : t("已发布版本仍缺所需参数")}
          </span>
        )}
        {current?.version && <code title={current.version}>{current.version.slice(0, 8)}</code>}
        {run && (
          <button
            type="button"
            disabled={busy || pending || !current?.ready || Boolean(status.error)}
            onClick={() =>
              void act(async () => {
                const id = await rerunBacktest(run, current!.version);
                context.navigate("workspace.lab-runs", { params: { run: id } });
              })
            }
          >
            {t("用此版本复跑")}
          </button>
        )}
      </div>
      <ActionError
        error={
          action.error ||
          status.error ||
          options.error ||
          (task?.error ? remoteError(task.error) : "")
        }
        namespace="asterion.terminal.data-workbench"
      />
    </div>
  );
}
