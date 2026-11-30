import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { warehouseData } from "../../src/bridge/warehouse-data";
import { SplitSash, useSplitSize } from "../../src/ui/SplitSash";
import {
  Table,
  type AcquisitionTask,
  type ContractCoverage,
  type DatasetChange,
  type DatasetCoverage,
} from "../../src/generated/asterion/warehouse_pb";
import { useActionError } from "../../src/host/action-error";
import { ServiceStatusCard } from "../../src/host/components/ServiceStatusCard";
import type { TerminalContext } from "../../src/host/feature-registry";
import { useErrorNotification } from "../../src/host/notifications";
import { useWorkspaceActive } from "../../src/host/polling";
import { automaticTask, useWarehouse, useWarehousePoll } from "../../src/host/warehouse";
import { useWorkspaceDraft } from "../../src/host/workspace/drafts";
import { getLocale } from "../../src/i18n";
import { type DisplayError, asDisplayError } from "../../src/i18n/errors";
import { warehouseName } from "../../src/ui/contract-names";
import { ContractHistory } from "../futures-market/ContractHistory";
import { Activity, activeTask } from "./Activity";
import {
  contractCode,
  CoverageList,
  productRules,
  type Kind,
  type ProductRow,
  type Rule,
} from "./CoverageList";
import { VersionBanner, WarehousePage } from "./Page";
import { exchanges, startAcquisition, t, tableName } from "./dataset";

const rowNeedsAttention = (row: ProductRow, kind: Kind) => {
  const series = row.coverage?.[kind];
  const listedCount = row.coverage?.listed ?? 0;
  return (
    (series?.withGaps ?? 0) > 0 ||
    (series?.pending ?? 0) > 0 ||
    (listedCount > 0 && (series?.listedComplete ?? 0) < listedCount)
  );
};

// What the research dataset holds for daily and minute bars, where any gaps sit
// across products and months, and the acquisitions and versions behind it.
export function Dataset(context: TerminalContext) {
  return (
    <WarehousePage context={context} label={t("采集")}>
      {address => <DatasetBody context={context} address={address} />}
    </WarehousePage>
  );
}

function DatasetBody({ context, address }: { context: TerminalContext; address: string }) {
  const paramVersion = context.workspaceParams?.version ?? "";
  const paramKind = context.workspaceParams?.kind;
  const paramExchange = context.workspaceParams?.exchange;
  const paramProduct = context.workspaceParams?.product;
  const paramSearch = context.workspaceParams?.search;
  const [viewed, setViewed] = useState(paramVersion);
  const [kind, setKind] = useWorkspaceDraft<Kind>("coverage-kind", "daily");
  const [exchange, setExchange] = useWorkspaceDraft("coverage-exchange", "");
  const [search, setSearch] = useWorkspaceDraft("coverage-search", "");
  const [gapsOnly, setGapsOnly] = useWorkspaceDraft("coverage-gaps-only", false);
  const [openProduct, setOpenProduct] = useWorkspaceDraft("coverage-open", "");
  useEffect(() => {
    const hasTarget =
      paramExchange !== undefined || paramProduct !== undefined || paramSearch !== undefined;
    if (!paramVersion && !paramKind && !hasTarget) return;
    if (paramVersion) setViewed(paramVersion);
    else if (hasTarget) setViewed("");
    if (paramKind === "daily" || paramKind === "minutes") setKind(paramKind);
    if (paramExchange !== undefined) setExchange(paramExchange);
    if (paramProduct !== undefined) setOpenProduct(paramProduct);
    if (paramSearch !== undefined) setSearch(paramSearch);
    context.navigate("workspace.data-dataset", {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paramVersion, paramKind, paramExchange, paramProduct, paramSearch]);
  const workspaceActive = useWorkspaceActive();
  const [chart, setChart] = useState("");
  const [mainEl, setMainEl] = useState<HTMLDivElement | null>(null);
  const [mainWidth, setMainWidth] = useState(0);
  useEffect(() => {
    if (!mainEl || typeof ResizeObserver === "undefined") return;
    setMainWidth(Math.round(mainEl.clientWidth));
    const observer = new ResizeObserver(([entry]) =>
      setMainWidth(Math.round(entry?.contentRect.width ?? mainEl.clientWidth)),
    );
    observer.observe(mainEl);
    return () => observer.disconnect();
  }, [mainEl]);
  const drawerMin =
    mainWidth > 0 ? Math.min(380, Math.max(280, Math.floor(mainWidth * 0.35))) : 380;
  const drawerMax =
    mainWidth > 0
      ? Math.max(drawerMin, Math.min(Math.round(mainWidth * 0.78), mainWidth - 320))
      : 1400;
  const drawerDefault =
    mainWidth > 0 ? Math.max(drawerMin, Math.min(drawerMax, Math.round(mainWidth * 0.56))) : 720;
  const [drawerWidth, setDrawerWidth, resetDrawerWidth] = useSplitSize(
    "asterion.split.coverage-drawer",
    drawerDefault,
    drawerMin,
    drawerMax,
  );
  useEffect(() => {
    if (!chart || !workspaceActive) return;
    const close = (event: KeyboardEvent) => {
      // Escape belongs to a dialog or popover open above the chart.
      if (event.key === "Escape" && !document.querySelector("dialog[open], :popover-open"))
        setChart("");
    };
    document.addEventListener("keydown", close);
    return () => document.removeEventListener("keydown", close);
  }, [chart, workspaceActive]);
  const [shown, setShown] = useState(20);
  const warehouse = useWarehouse();
  const warehouseRef = useRef(warehouse);
  warehouseRef.current = warehouse;
  const options = useWarehousePoll(
    () => warehouseData({ case: "getAcquisitionOptions", value: {} }),
    [],
    true,
  );
  const loadedCoverage = useRef<{ key: string; coverage?: DatasetCoverage }>({ key: "" });
  const state = useWarehousePoll(async () => {
    const current = await warehouseData({ case: "getDatasetSummary", value: {} });
    const latest = current.dataset?.version ?? "";
    const version = viewed || latest;
    const summary =
      viewed && viewed !== latest
        ? await warehouseData({ case: "getDatasetSummary", value: { version: viewed } })
        : current;
    const tasks: AcquisitionTask[] = [];
    let afterId = "";
    const shared = warehouseRef.current;
    const useSharedTasks =
      !viewed &&
      shared?.tasks !== undefined &&
      (!shared.nextTaskId || shared.tasks.length >= shown);
    if (!viewed && !useSharedTasks) {
      if (shared?.tasks) {
        tasks.push(...shared.tasks);
        afterId = shared.nextTaskId;
      }
      while (!tasks.length || (afterId && tasks.length < shown)) {
        const page = await warehouseData({ case: "listAcquisitionTasks", value: { afterId } });
        tasks.push(...page.tasks);
        afterId = page.nextId;
        if (!afterId) break;
      }
    }
    // Recounted when the version moves or a task ends, which can record days as empty.
    const active = (useSharedTasks ? shared.tasks! : tasks).filter(activeTask);
    const coverageKey = `${version}/${active.map(item => item.request!.id).join()}`;
    if (coverageKey !== loadedCoverage.current.key)
      loadedCoverage.current = {
        key: coverageKey,
        coverage: version
          ? await warehouseData({ case: "getDatasetCoverage", value: { version } })
          : undefined,
      };
    const { coverage } = loadedCoverage.current;
    return { latest, version, summary, coverage, tasks, older: afterId !== "" };
  }, [viewed, shown]);
  const refreshAll = async () => {
    await warehouse?.refresh();
    await state.refresh();
  };
  const hasSummary = state.value !== undefined;
  const latest = state.value?.latest ?? "";
  const [versions, setVersions] = useState<{ items: DatasetChange[]; older: boolean }>();
  const [versionError, setVersionError] = useState<DisplayError>("");
  useEffect(() => {
    if (viewed || !hasSummary) return;
    if (!latest) {
      setVersions({ items: [], older: false });
      return;
    }
    let active = true;
    void (async () => {
      const items: DatasetChange[] = [];
      let after = "";
      do {
        const page = await warehouseData({
          case: "listDatasetVersions",
          value: { afterVersion: after },
        });
        items.push(...page.versions);
        after = page.nextVersion;
      } while (after && items.length < shown);
      if (active) setVersions({ items, older: after !== "" });
    })().catch(reason => active && setVersionError(asDisplayError(reason)));
    return () => {
      active = false;
    };
  }, [hasSummary, latest, shown, viewed]);

  const update = useActionError();
  useErrorNotification(update.error, "asterion.terminal.data-workbench");
  const [updated, setUpdated] = useState("");
  useEffect(() => {
    if (!updated) return;
    const timer = window.setTimeout(() => setUpdated(""), 3000);
    return () => window.clearTimeout(timer);
  }, [updated]);
  const startUpdate = () =>
    update.attempt(async () => {
      setUpdated("");
      const reply = await warehouseData({ case: "startUpdate", value: {} });
      const currentTasks = warehouse?.tasks ?? state.value?.tasks ?? [];
      const submitted = reply.tasks.filter(task => !automaticTask(task)).length;
      if (!submitted && !currentTasks.some(activeTask)) setUpdated(t("已是最新"));
      await refreshAll();
    });

  const filling = useRef(new Set<string>());
  const start = (rules: Rule[]) => {
    const key = JSON.stringify(rules);
    if (filling.current.has(key)) return;
    filling.current.add(key);
    void update
      .attempt(async () => {
        for (const rule of rules) await startAcquisition(rule);
        await refreshAll();
      })
      .finally(() => filling.current.delete(key));
  };
  const coverage = state.value?.coverage;
  const version = state.value?.version ?? "";
  const table = kind === "minutes" ? Table.MINUTES : Table.DAILY;
  const offered = options.value?.tables.map(item => item.table) ?? [];
  const acquires = !viewed && offered.includes(table);
  const locale = getLocale();
  const rows = useMemo<ProductRow[]>(
    () =>
      (coverage?.products ?? [])
        .map(item => ({
          id: item.product,
          name: warehouseName(item.product) ?? "",
          exchange: item.product.split("/")[0]!,
          coverage: item,
        }))
        .sort((a, b) => a.id.localeCompare(b.id)),
    // warehouseName depends on the current locale.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [coverage, locale],
  );
  const present = useMemo(
    () => exchanges.filter(item => rows.some(row => row.exchange === item)),
    [rows],
  );
  const query = search.trim().toUpperCase();
  // A contract code such as RB2705 finds its product.
  const searchedProduct = /^([A-Z]{1,3})\d{3,4}$/.exec(query)?.[1];
  const gapProductCount = useMemo(
    () => rows.filter(row => rowNeedsAttention(row, kind)).length,
    [rows, kind],
  );
  const shownRows = useMemo(
    () =>
      rows.filter(
        row =>
          (!exchange || row.exchange === exchange) &&
          (!gapsOnly || rowNeedsAttention(row, kind)) &&
          (!query ||
            `${row.id} ${row.name}`.toUpperCase().includes(query) ||
            row.id.split("/")[1]!.toUpperCase() === searchedProduct),
      ),
    [rows, exchange, gapsOnly, kind, query, searchedProduct],
  );
  const expanded =
    (searchedProduct &&
      shownRows.find(row => row.id.split("/")[1]!.toUpperCase() === searchedProduct)?.id) ||
    openProduct;
  const detailKey = expanded && version ? `${version}/${expanded}` : "";
  const [detail, setDetail] = useState<{ key: string; contracts: ContractCoverage[] }>();
  const [detailError, setDetailError] = useState<DisplayError>("");
  useErrorNotification(detailError, "asterion.terminal.data-workbench");
  useEffect(() => {
    if (!detailKey) return;
    let active = true;
    setDetailError("");
    warehouseData({ case: "getProductCoverage", value: { version, product: expanded } })
      .then(reply => active && setDetail({ key: detailKey, contracts: reply.contracts }))
      .catch(reason => active && setDetailError(asDisplayError(reason)));
    return () => {
      active = false;
    };
    // A new coverage reading means the open product's contracts changed too.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detailKey, coverage]);
  const contracts = detail?.key === detailKey ? detail.contracts : undefined;
  const loadContracts = async (product: string) => {
    let held: ContractCoverage[] | undefined;
    await update.attempt(async () => {
      held = (
        await warehouseData({
          case: "getProductCoverage",
          value: { version, product },
        })
      ).contracts;
    });
    return held;
  };
  // A product never acquired starts with its listed contracts' whole lives.
  const collect = (row: ProductRow) =>
    void loadContracts(row.id).then(held => held && start(productRules(held, kind)));

  const error = state.error || options.error || (!viewed ? versionError : "");
  useErrorNotification(error, "asterion.terminal.data-workbench");
  if (!state.value || !options.value)
    return (
      <ServiceStatusCard
        service="warehouse"
        address={address}
        failed={error || undefined}
        openSettings={context.openSettings}
      />
    );

  const { summary } = state.value;
  const activeEntry = summary.tables.find(row => row.table === table);
  const sharedPage =
    !viewed &&
    warehouse?.tasks !== undefined &&
    (!warehouse.nextTaskId || warehouse.tasks.length >= shown);
  const tasks = sharedPage ? warehouse.tasks! : state.value.tasks;
  const older = sharedPage ? warehouse.nextTaskId !== "" : state.value.older;
  const running = tasks.filter(activeTask);
  return (
    <>
      <VersionBanner
        viewed={viewed}
        latest={latest}
        back={() => {
          setViewed("");
          context.navigate("workspace.data-dataset", {});
        }}
      />
      <div className="data-dataset">
        <div className="data-summary">
          <div className="data-kind-switch" role="group" aria-label={t("数据")}>
            {(["daily", "minutes"] as const).map(item => {
              const itemTable = item === "minutes" ? Table.MINUTES : Table.DAILY;
              const entry = summary.tables.find(row => row.table === itemTable);
              const detail = entry?.rows
                ? [
                    t("数据到 {day}", { day: entry.lastDay }),
                    entry.lastDay < entry.expectedLastDay &&
                      t("应到 {day}", { day: entry.expectedLastDay }),
                    entry.sourceEmpty > 0n &&
                      t("另有 {count} 个交易日来源无数据", { count: Number(entry.sourceEmpty) }),
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : undefined;
              return (
                <button
                  key={item}
                  type="button"
                  className="data-summary-item"
                  title={detail}
                  aria-pressed={kind === item}
                  onClick={() => setKind(item)}
                >
                  <strong>{tableName(itemTable)}</strong>
                </button>
              );
            })}
          </div>
          {(version || activeEntry?.rows || gapProductCount > 0) && (
            <span className="data-summary-meta">
              {version && (
                <code className="data-version-pill" title={version}>
                  {version.slice(0, 8)}
                </code>
              )}
              {activeEntry?.rows ? (
                <span>{t("数据到 {day}", { day: activeEntry.lastDay })}</span>
              ) : null}
              {gapProductCount > 0 && (
                <span className="data-summary-attention">
                  {t("缺口/待更新 {count}", { count: gapProductCount })}
                </span>
              )}
            </span>
          )}
          <span className="data-legend" aria-hidden="true">
            {(
              [
                ["held", "已采", "合约已有数据，或品种中已采全的合约"],
                ["part", "部分采集", "品种中仅采了部分存续期的合约"],
                ["gap", "缺口", "首尾已采日期之间缺失的交易日（未入库）"],
                ["pending", "待更新", "最新已采日期之后的交易日，尚未更新到最新"],
                ["empty", "来源无数据", "数据源无该日数据，或日线分区已入库但无该合约记录"],
                ["none", "未采集", "尚未采集的历史交易日或合约"],
                ["future", "未到期", "尚未到来的未来存续期（截至摘牌日）"],
              ] as const
            ).map(([part, label, tip]) => (
              <span key={part} title={t(tip)}>
                <i data-part={part} /> {t(label)}
              </span>
            ))}
          </span>
        </div>
        <div className="data-coverage-body">
          <div className="data-toolbar">
            <search className="data-filters">
              <input
                type="search"
                aria-label={t("搜索品种或合约")}
                placeholder={t("搜索品种或合约，如 rb2705")}
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="none"
                value={search}
                onChange={event => setSearch(event.target.value)}
              />
              <select
                aria-label={t("交易所")}
                value={exchange}
                onChange={event => setExchange(event.target.value)}
              >
                <option value="">{t("全部交易所")}</option>
                {present.map(item => (
                  <option key={item}>{item}</option>
                ))}
              </select>
              <button
                type="button"
                aria-pressed={gapsOnly}
                onClick={() => setGapsOnly(previous => !previous)}
              >
                {t("仅看缺口/待更新")}
              </button>
            </search>
            {!viewed && (
              <div className="data-toolbar-actions">
                <Activity
                  tasks={tasks}
                  versions={versions?.items ?? []}
                  shown={shown}
                  more={older || versions?.older ? () => setShown(value => value + 20) : undefined}
                  refresh={refreshAll}
                  openVersion={item => {
                    setViewed(item);
                    context.navigate(
                      "workspace.data-dataset",
                      item ? { params: { version: item } } : {},
                    );
                  }}
                />
                {updated && (
                  <span className="data-update-hint" role="status">
                    {updated}
                  </span>
                )}
                {offered.length > 0 && (
                  <button type="button" onClick={() => void startUpdate()}>
                    {t("更新")}
                  </button>
                )}
              </div>
            )}
          </div>
          <div className="data-coverage-main" ref={setMainEl}>
            {!rows.length ? (
              <p className="data-empty subtle">{t("暂无品种")}</p>
            ) : !shownRows.length ? (
              <p className="data-empty subtle">{t("没有匹配的品种或合约")}</p>
            ) : (
              <CoverageList
                kind={kind}
                latestOpenDay={activeEntry?.expectedLastDay ?? ""}
                rows={shownRows}
                contracts={contracts}
                open={expanded}
                setOpen={setOpenProduct}
                query={query}
                running={running}
                acquires={acquires}
                start={start}
                collect={collect}
                loadContracts={loadContracts}
                viewing={chart}
                view={item => setChart(item === chart ? "" : item)}
              />
            )}
            {chart && (
              <aside
                className="coverage-drawer"
                aria-label={contractCode(chart)}
                style={{ "--coverage-drawer-width": `${drawerWidth}px` } as CSSProperties}
              >
                <SplitSash
                  label={t("调整图表栏宽度")}
                  value={drawerWidth}
                  min={drawerMin}
                  max={drawerMax}
                  edge="start"
                  invert
                  onChange={setDrawerWidth}
                  onReset={resetDrawerWidth}
                />
                <header>
                  <strong>{contractCode(chart)}</strong>
                  <span>{warehouseName(chart)}</span>
                  <button type="button" onClick={() => setChart("")}>
                    {t("关闭")}
                  </button>
                </header>
                <div className="coverage-drawer-body">
                  <ContractHistory
                    key={chart}
                    venue={chart.split("/")[0]!}
                    symbol={contractCode(chart)}
                    historyContractId={chart}
                    datasetVersion={version}
                    preferLongest={kind === "daily"}
                    preferenceKey={`data-drawer.${kind}`}
                    context={context}
                    header={null}
                  />
                </div>
              </aside>
            )}
          </div>
        </div>
      </div>
    </>
  );
}
