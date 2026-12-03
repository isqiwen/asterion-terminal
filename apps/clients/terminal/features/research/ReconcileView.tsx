import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { TradingConnection } from "../../src/bridge/client";
import { lab } from "../../src/bridge/lab";
import { tradingCall } from "../../src/bridge/trading";
import type { StrategyRunSummary } from "../../src/generated/asterion/trading_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import { type MessageValues, listSeparator, translate } from "../../src/i18n";
import { StatusBadge } from "../../src/ui/StatusBadge";
import { CopySummaryButton } from "./LabParts";
import { shortTime } from "./result-parts";
import { defaultForm, readConditions, saveConditions, scopeOf } from "./research-lab";
import { formatReconcileSummaryMarkdown } from "./research-markdown";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

type BarSummary = {
  matched: number;
  missing_in_live: number;
  extra_in_live: number;
  mismatched: number;
  max_close_diff: string;
  max_volume_diff: string;
  ok: boolean;
};

type DecisionSummary = {
  matched: number;
  missing_in_live: number;
  extra_in_live: number;
  mismatched: number;
  ok: boolean;
};

type FillSummary = {
  live_fill_count: number;
  backtest_fill_count: number;
  matched: number;
  live_only: number;
  backtest_only: number;
  mismatched: number;
  max_price_diff: string;
  p90_relative_ticks: number | null;
  slippage_buckets: number[];
  slippage_samples: number;
  mean_slippage_ticks: number | null;
  median_slippage_ticks: number | null;
  p90_slippage_ticks: number | null;
  max_slippage_ticks: number | null;
  ok: boolean;
};

type BarDiff = {
  kind: string;
  end_ms: number;
  trading_day: string;
  symbol: string;
  contract: string;
  far_contract?: string;
  fields?: Record<
    string,
    { live?: string | null; backtest?: string | null; delta?: string | null }
  >;
  live_close?: string | null;
  backtest_close?: string | null;
};

type DecisionDiff = {
  kind: string;
  end_ms: number;
  sequence?: number | null;
  caused_by_bar_diff?: boolean;
  ready?: { live: boolean; backtest: boolean };
  targets?: Record<
    string,
    { mode?: string; live?: string | null; backtest?: string | null; delta?: string | null }
  >;
};

type FillDiff = {
  kind: string;
  trading_day: string;
  contract: string;
  side: string;
  offset: string;
  live_qty?: string | null;
  backtest_qty?: string | null;
  live_vwap?: string | null;
  backtest_vwap?: string | null;
  price_delta?: string | null;
  target_sequence: number | null;
  orders: {
    order_id: string;
    leg: number;
    quantity: string;
    filled: string;
    reported_filled: string | null;
  }[];
  backtest_fills: { order_id: string; trade_id: string }[];
  absolute_ticks?: number;
  relative_ticks?: number;
  live_fills: {
    order_id: string;
    trade_id: string;
    absolute_ticks?: number;
    relative_ticks?: number;
    leg: number;
    quantity: string;
    price: string;
  }[];
  decision_ms?: number;
  reference_open?: string;
};

type AccountSummary = {
  missing_live_steps: string[];
  matched_days: string[];
  pending_days: string[];
  missing_in_live: string[];
  missing_in_backtest: string[];
  days: number;
  matched: number;
  mismatched: number;
  live_commission: string | null;
  backtest_commission: string | null;
  commission_diff: string | null;
  live_net_pnl: string | null;
  backtest_net_pnl: string | null;
  net_pnl_diff: string | null;
  latest_live_margin: string | null;
  latest_backtest_margin: string | null;
  margin_diff: string | null;
  latest_live_balance: string | null;
  latest_backtest_balance: string | null;
  balance_diff: string | null;
  ok: boolean;
};

type AccountDiff = {
  positions: { contract: string; side: string; bucket: string; live: string; backtest: string }[];
  trading_day: string;
  live_commission: string | null;
  backtest_commission: string | null;
  commission_delta: string | null;
  live_margin: string | null;
  backtest_margin: string | null;
  margin_delta: string | null;
  live_net_pnl: string | null;
  backtest_net_pnl: string | null;
  net_pnl_delta: string | null;
  live_balance: string | null;
  backtest_balance: string | null;
  balance_delta: string | null;
};

export type ReconcileReport = {
  ok: boolean;
  metadata: {
    instance_id: string;
    run_id: string;
    package: string;
    dataset_version: string;
    published_dataset_version: string;
    opening_source: string;
    period: string;
    symbols: string[];
    slippage_ticks?: number;
    initial_equity?: string | null;
    initial_positions?: number;
    window_begin_day: string;
    window_end_day: string;
    fill_window_begin: string;
    warmup_only: boolean;
  };
  summary: {
    bars: BarSummary;
    recorded_bars: BarSummary;
    decisions: DecisionSummary;
    fills: FillSummary;
    account?: AccountSummary;
    statement: {
      status: "pending" | "matched" | "mismatch";
      matched_days?: string[];
      sha256?: string;
    };
  };
  opening_positions: {
    contract: string;
    side: string;
    bucket: string;
    lots: string;
    price: string;
  }[];
  statement_diffs: {
    trading_day: string;
    kind: string;
    identity?: string[];
    trading?: Record<string, string> | string | null;
    statement?: Record<string, string> | string | null;
  }[];
  bar_diffs: BarDiff[];
  recorded_bar_diffs: BarDiff[];
  decision_diffs: DecisionDiff[];
  totals: Record<string, number>;
  matched_fills: FillDiff[];
  unfilled_orders: FillDiff[];
  other_fills: {
    trading_day: string;
    contract: string;
    source: string;
    strategy_instance: string;
    trade_id: string;
    order_id: string;
    side: string;
    offset: string;
    quantity: string;
    price: string;
  }[];
  fill_diffs: FillDiff[];
  account_diffs?: AccountDiff[];
};

function matchRate(item: {
  matched: number;
  missing_in_live: number;
  extra_in_live: number;
  mismatched: number;
}) {
  const total = item.matched + item.missing_in_live + item.extra_in_live + item.mismatched;
  if (total === 0) return { rate: "—", detail: "0 / 0" };
  return {
    rate: `${((item.matched / total) * 100).toFixed(2)}%`,
    detail: `${item.matched} / ${total}`,
  };
}

const ticksText = (value: number | null) =>
  value === null || !Number.isFinite(value)
    ? "—"
    : `${value > 0 ? "+" : ""}${value.toFixed(2).replace(/\.00$/, "")}`;

const sideText = (side: string) => (side === "buy" ? t("买") : side === "sell" ? t("卖") : side);

const offsetText = (offset: string) =>
  (
    ({
      open: t("开仓"),
      close: t("平仓"),
      close_today: t("平今"),
      close_yesterday: t("平昨"),
    }) as Record<string, string>
  )[offset] ?? offset;

const diffKindText = (kind: string) =>
  (
    ({
      missing_in_live: t("实盘缺失"),
      extra_in_live: t("实盘多余"),
      field_mismatch: t("字段不一致"),
      decision_mismatch: t("目标不一致"),
      live_only: t("仅实盘成交"),
      backtest_only: t("仅回测成交"),
      fill_mismatch: t("量价不一致"),
      matched: t("核平"),
      unfilled_order: t("仅有委托记录"),
      receipt_mismatch: t("委托回执与逐笔成交不符"),
    }) as Record<string, string>
  )[kind] ?? kind;

async function readPage(reportId: string, page: number, mounted: { current: boolean }) {
  while (mounted.current) {
    const result = await lab({ case: "getReconcilePage", value: { reportId, page } });
    if (result.report)
      return { report: JSON.parse(result.report) as ReconcileReport, pages: result.pages };
  }
}

export function ReconcileView({
  accounts,
  repository,
  initialAccount,
  initialInstance,
  initialRun,
  autoStart,
  back,
  openRun,
  openSettings,
  openStrategy,
}: {
  accounts: TradingConnection[];
  repository: string;
  initialAccount?: string;
  initialInstance?: string;
  initialRun?: string;
  autoStart?: boolean;
  back: () => void;
  openRun?: (id: string) => void;
  openSettings?: () => void;
  openStrategy?: (strategyId: string) => void;
}) {
  const [accountId, setAccountId] = useState(
    () => accounts.find(a => a.id === initialAccount)?.id ?? accounts[0]?.id ?? "",
  );
  const [instanceId, setInstanceId] = useState(initialInstance ?? "");
  const [runs, setRuns] = useState<StrategyRunSummary[]>([]);
  const [runId, setRunId] = useState(initialRun ?? "");
  const [statement, setStatement] = useState<File>();
  const [version, setVersion] = useState("");
  const [beginDay, setBeginDay] = useState("");
  const [endDay, setEndDay] = useState("");
  const [paging, setPaging] = useState({ id: "", page: 0, pages: 0 });
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const [running, setRunning] = useState(false);
  const [report, setReport] = useState<ReconcileReport | null>(null);
  const [appliedTicks, setAppliedTicks] = useState<number | null>(null);
  const { error, attempt, clear } = useActionError();
  const autoStarted = useRef(false);

  useEffect(() => {
    if (!accountId) {
      setRuns([]);
      return;
    }
    let cancelled = false;
    tradingCall(accountId, { case: "listStrategyRuns", value: {} })
      .then(reply => {
        if (!cancelled) setRuns(reply?.runs ?? []);
      })
      .catch(() => {
        if (!cancelled) setRuns([]);
      });
    return () => {
      cancelled = true;
    };
  }, [accountId]);

  const execute = useCallback(
    (acct: string, inst: string, run: string) => {
      if (!acct) return;
      setRunning(true);
      setReport(null);
      setAppliedTicks(null);
      void attempt(async () => {
        const { reportId } = await lab({
          case: "reconcileLive",
          value: {
            tradingConnection: acct,
            instance: { id: inst },
            runId: run.trim(),
            repository,
            datasetVersion: version.trim(),
            beginDay,
            endDay,
            settlementStatement: statement
              ? new Uint8Array(await statement.arrayBuffer())
              : undefined,
          },
        });
        const result = await readPage(reportId, 0, mounted);
        if (result && mounted.current) {
          setPaging({ id: reportId, page: 0, pages: result.pages });
          setReport(result.report);
        }
      }).finally(() => setRunning(false));
    },
    [attempt, repository, version, beginDay, endDay, statement],
  );

  useEffect(() => {
    if (!autoStart || autoStarted.current || !accountId) return;
    autoStarted.current = true;
    execute(accountId, instanceId, runId);
  }, [autoStart, accountId, instanceId, runId, execute]);

  const changePage = (page: number) => {
    setRunning(true);
    void attempt(async () => {
      const result = await readPage(paging.id, page, mounted);
      if (result && mounted.current) {
        setPaging({ ...paging, page });
        setReport(result.report);
      }
    }).finally(() => setRunning(false));
  };

  const recommendedTicks = useMemo(() => {
    const fills = report?.summary.fills;
    if (!fills || fills.slippage_samples === 0) return null;
    const basis = fills.p90_slippage_ticks ?? fills.mean_slippage_ticks;
    if (basis === null || !Number.isFinite(basis)) return null;
    return Math.max(0, Math.ceil(basis));
  }, [report]);

  const applySlippage = () => {
    if (recommendedTicks === null) return;
    const saved = readConditions();
    const base =
      saved.current ??
      saved.items.find(item => item.name === saved.active)?.fields ??
      scopeOf(defaultForm());
    saveConditions({
      ...saved,
      current: { ...base, slippage: String(recommendedTicks) },
    });
    setAppliedTicks(recommendedTicks);
  };

  const barsMetric = report ? matchRate(report.summary.bars) : null;
  const recordedMetric = report ? matchRate(report.summary.recorded_bars) : null;
  const decisionsMetric = report ? matchRate(report.summary.decisions) : null;
  const slippageBuckets = useMemo(() => {
    const counts = report?.summary.fills.slippage_buckets;
    if (!counts || !report?.summary.fills.slippage_samples) return null;
    const total = report.summary.fills.slippage_samples;
    const buckets = [
      { label: t("≤ 0 跳"), count: counts[0]!, tone: "ok" as const },
      { label: t("0–1 跳"), count: counts[1]!, tone: "neutral" as const },
      { label: t("1–2 跳"), count: counts[2]!, tone: "attention" as const },
      { label: t("> 2 跳"), count: counts[3]!, tone: "danger" as const },
    ];
    return { total, buckets };
  }, [report]);
  const balanceDeltaBars = useMemo(() => {
    const rows = (report?.account_diffs ?? [])
      .map(item => ({
        day: item.trading_day,
        delta: Number(item.balance_delta ?? item.net_pnl_delta ?? NaN),
        live: item.live_balance,
        backtest: item.backtest_balance,
      }))
      .filter(item => Number.isFinite(item.delta));
    if (!rows.length) return null;
    const maxAbs = Math.max(1e-6, ...rows.map(item => Math.abs(item.delta)));
    return { rows, maxAbs };
  }, [report]);

  const pendingSettlement = !!report?.summary.account?.pending_days?.length;
  return (
    <section className="lab-runs-view">
      <header className="lab-report-header">
        <button type="button" className="lab-link" onClick={back}>
          {t("← 回测记录")}
        </button>
        <h2>{t("实盘对账")}</h2>
        {report && (
          <StatusBadge tone={!report.ok ? "attention" : pendingSettlement ? "neutral" : "ok"}>
            {t(
              !report.ok
                ? "发现差异"
                : pendingSettlement
                  ? "待结算"
                  : report.metadata.warmup_only
                    ? "仅预热"
                    : report.summary.statement.status === "matched"
                      ? "对账通过"
                      : "内部核平",
            )}
          </StatusBadge>
        )}
        {report?.metadata.warmup_only && (!report.ok || pendingSettlement) && (
          <StatusBadge tone="neutral">{t("仅预热")}</StatusBadge>
        )}
        <span className="lab-spacer" />
        {report && <CopySummaryButton build={() => formatReconcileSummaryMarkdown(report)} />}
        {report?.metadata.run_id && openRun && (
          <button
            type="button"
            className="lab-link"
            onClick={() => openRun(report.metadata.run_id)}
          >
            {t("查看对照回测")}
          </button>
        )}
      </header>
      <div
        className="lab-toolbar"
        onChange={() => {
          setReport(null);
          clear();
        }}
      >
        <select
          aria-label={t("交易账户")}
          value={accountId}
          disabled={running || accounts.length === 0}
          onChange={event => setAccountId(event.target.value)}
        >
          {accounts.map(account => (
            <option key={account.id} value={account.id}>
              {account.instance || account.id}
            </option>
          ))}
        </select>
        <select
          aria-label={t("策略实例")}
          value={instanceId}
          disabled={running || accounts.length === 0}
          onChange={event => setInstanceId(event.target.value)}
        >
          <option value="">{t("留空取最近实例")}</option>
          {runs.map(item => {
            const shortPkg = item.packageName.split(".").at(-1) || item.packageName;
            const span =
              item.firstDay && item.lastDay
                ? item.firstDay === item.lastDay
                  ? item.firstDay
                  : `${item.firstDay}–${item.lastDay}`
                : "";
            const parts = [
              item.id,
              shortPkg,
              span,
              `${item.steps.toString()} ${t("步")}`,
              item.active ? t("运行中") : "",
            ].filter(Boolean);
            return (
              <option key={item.id} value={item.id}>
                {parts.join(" · ")}
              </option>
            );
          })}
          {instanceId && !runs.some(item => item.id === instanceId) && (
            <option value={instanceId}>{instanceId}</option>
          )}
        </select>
        <input
          type="text"
          aria-label={t("对照回测")}
          placeholder={t("自动匹配来源回测")}
          spellCheck={false}
          value={runId}
          disabled={running}
          onChange={event => setRunId(event.target.value)}
        />
        <input
          aria-label={t("对账数据版本")}
          placeholder={t("当前 Warehouse 版本")}
          value={version}
          disabled={running}
          onChange={e => setVersion(e.target.value)}
        />
        <label>
          {t("开始交易日")}
          <input
            type="date"
            value={beginDay}
            max={endDay || undefined}
            disabled={running}
            onChange={e => setBeginDay(e.target.value)}
          />
        </label>
        <label>
          {t("结束交易日")}
          <input
            type="date"
            value={endDay}
            min={beginDay || undefined}
            disabled={running}
            onChange={e => setEndDay(e.target.value)}
          />
        </label>
        <label>
          {t("独立柜台结算单")}
          <input
            type="file"
            accept=".json"
            disabled={running}
            onChange={e => setStatement(e.target.files?.[0])}
          />
        </label>
        <button
          type="button"
          className="primary"
          disabled={running || !accountId}
          onClick={() => execute(accountId, instanceId, runId)}
        >
          {running ? t("对账中…") : t("开始对账")}
        </button>
      </div>
      <ActionError error={error} namespace="asterion.terminal.research" />
      {running && !report && (
        <p className="subtle" role="status">
          {t("正在拉取实盘记录并重放回测…")}
        </p>
      )}
      {!running && !report && !error && accounts.length === 0 && (
        <div className="lab-placeholder">
          <p>{t("请先在设置中连接至少一个交易账户。")}</p>
          {openSettings && (
            <button type="button" onClick={openSettings}>
              {t("打开交易设置")}
            </button>
          )}
        </div>
      )}
      {report && (
        <div className="lab-result">
          <p className="subtle">
            {report.metadata.instance_id} · {report.metadata.package} ·{" "}
            {report.metadata.symbols.join(listSeparator())} · {report.metadata.window_begin_day} –{" "}
            {report.metadata.window_end_day} · {report.metadata.period} ·{" "}
            <span title={report.metadata.dataset_version}>
              {t("对账数据版本")} {report.metadata.dataset_version.slice(0, 12)}
            </span>
            {report.metadata.published_dataset_version && (
              <span title={report.metadata.published_dataset_version}>
                {" "}
                · {t("发布数据版本")} {report.metadata.published_dataset_version.slice(0, 12)}
              </span>
            )}
            {" · "}
            {t(
              (
                {
                  unknown: "期初持仓待核实",
                  snapshot: "期初快照",
                  prior_close: "前一日结算",
                  positions: "指定期初持仓",
                  warmup: "仅预热",
                } as Record<string, string>
              )[report.metadata.opening_source] ?? "期初持仓待核实",
            )}
            {report.metadata.initial_equity
              ? ` · ${t("起始权益 {equity}", { equity: report.metadata.initial_equity })}`
              : ""}
            {report.metadata.initial_positions
              ? ` · ${t("初始持仓 {count} 项", { count: report.metadata.initial_positions })}`
              : ""}
          </p>
          {report.opening_positions.length > 0 && (
            <details>
              <summary>{t("期初持仓明细")}</summary>
              {report.opening_positions.map(p => (
                <div key={p.contract + p.side + p.bucket}>
                  {p.contract} · {sideText(p.side)} · {t(p.bucket === "today" ? "今仓" : "昨仓")}{" "}
                  {p.lots} @ {p.price}
                </div>
              ))}
            </details>
          )}
          <dl className="lab-kpis">
            <div>
              <dt>{t("输入 K 线一致率")}</dt>
              <dd className="numeric">{barsMetric?.rate}</dd>
              <dd className="subtle numeric">{barsMetric?.detail}</dd>
            </div>
            <div>
              <dt>{t("录制 K 线一致率")}</dt>
              <dd className="numeric">{recordedMetric?.rate}</dd>
              <dd className="subtle numeric">{recordedMetric?.detail}</dd>
            </div>
            <div>
              <dt>{t("信号一致率")}</dt>
              <dd className="numeric">{decisionsMetric?.rate}</dd>
              <dd className="subtle numeric">{decisionsMetric?.detail}</dd>
            </div>
            <div>
              <dt>{t("次根开盘滑点（均值 / P90）")}</dt>
              <dd className="numeric">
                {report.summary.fills.slippage_samples > 0
                  ? t("{mean} / {p90} 跳", {
                      mean: ticksText(report.summary.fills.mean_slippage_ticks),
                      p90: ticksText(report.summary.fills.p90_slippage_ticks),
                    })
                  : "—"}
              </dd>
              <dd className="subtle">
                {t("相对回测 P90（跳）")} {ticksText(report.summary.fills.p90_relative_ticks)}
              </dd>
              {report.summary.fills.slippage_samples > 0 && (
                <dd className="subtle numeric">
                  {t("中位 {median} · 最大 {max} · {count} 组", {
                    median: ticksText(report.summary.fills.median_slippage_ticks),
                    max: ticksText(report.summary.fills.max_slippage_ticks),
                    count: report.summary.fills.slippage_samples,
                  })}
                </dd>
              )}
              <dd className="subtle numeric">
                {t("实盘 {live} 笔 · 回测 {backtest} 笔", {
                  live: report.summary.fills.live_fill_count,
                  backtest: report.summary.fills.backtest_fill_count,
                })}
              </dd>
            </div>
            {report.summary.account &&
              (report.summary.account.days > 0 ||
                !!report.summary.account.pending_days?.length) && (
                <div>
                  <dt>{t("结算与费用一致")}</dt>
                  <dd className="numeric">
                    {report.summary.account.matched} / {report.summary.account.days}
                  </dd>
                  {report.summary.account.commission_diff != null && (
                    <dd className="subtle numeric">
                      {t("费用差 {fee} · 权益差 {balance}", {
                        fee: report.summary.account.commission_diff,
                        balance: report.summary.account.balance_diff ?? "—",
                      })}
                    </dd>
                  )}
                  {(
                    [
                      ["pending_days", "待结算"],
                      ["missing_in_live", "缺柜台结算"],
                      ["missing_live_steps", "策略缺日"],
                      ["missing_in_backtest", "缺回测结算"],
                    ] as const
                  ).map(([key, label]) =>
                    report.summary.account?.[key]?.length ? (
                      <dd key={key}>
                        {t(label)} · {report.summary.account[key].join(", ")}
                      </dd>
                    ) : null,
                  )}
                  {!!report.summary.account.matched_days?.length && (
                    <dd>
                      <details>
                        <summary>{t("已核交易日")}</summary>
                        {report.summary.account.matched_days.join(", ")}
                      </details>
                    </dd>
                  )}
                </div>
              )}
          </dl>
          {recommendedTicks !== null && (
            <div className="lab-toolbar">
              <button type="button" onClick={applySlippage}>
                {t("应用实盘滑点到回测条件（{ticks} 跳）", { ticks: recommendedTicks })}
              </button>
              {openStrategy && report.metadata.package && (
                <button
                  type="button"
                  onClick={() => {
                    applySlippage();
                    openStrategy(report.metadata.package.split("/")[0]!);
                  }}
                >
                  {t("以此滑点前往策略")}
                </button>
              )}
              {appliedTicks !== null && (
                <span className="subtle" role="status">
                  {t("已将回测条件滑点更新为 {ticks} 跳", { ticks: appliedTicks })}
                </span>
              )}
            </div>
          )}
          {(slippageBuckets || balanceDeltaBars) && (
            <div className="reconcile-visuals">
              {slippageBuckets && (
                <div className="lab-flow-card">
                  <h4>{t("滑点分布")}</h4>
                  <dl className="lab-flow-list">
                    {slippageBuckets.buckets.map(bucket => {
                      const pct = (bucket.count / slippageBuckets.total) * 100;
                      return (
                        <div key={bucket.label} className="lab-flow-row">
                          <dt>{bucket.label}</dt>
                          <dd className="lab-flow-track">
                            {bucket.count > 0 && (
                              <span
                                className={`lab-bar reconcile-slip-${bucket.tone}`}
                                style={{ width: `${pct.toFixed(1)}%` }}
                              />
                            )}
                          </dd>
                          <dd className="numeric">
                            {bucket.count} ({pct.toFixed(0)}%)
                          </dd>
                        </div>
                      );
                    })}
                  </dl>
                </div>
              )}
              {balanceDeltaBars && (
                <div className="lab-flow-card">
                  <h4>{t("逐日权益偏差（实盘 − 重放）")}</h4>
                  <dl className="lab-flow-list">
                    {balanceDeltaBars.rows.slice(0, 12).map(row => {
                      const halfPct = (Math.abs(row.delta) / balanceDeltaBars.maxAbs) * 50;
                      return (
                        <div key={row.day} className="lab-flow-row">
                          <dt>{row.day}</dt>
                          <dd className="lab-flow-track lab-bar-diverging">
                            <span
                              className={`lab-bar ${row.delta >= 0 ? "lab-bar-up" : "lab-bar-down"}`}
                              style={
                                row.delta >= 0
                                  ? { left: "50%", width: `${halfPct.toFixed(1)}%` }
                                  : {
                                      left: `${(50 - halfPct).toFixed(1)}%`,
                                      width: `${halfPct.toFixed(1)}%`,
                                    }
                              }
                            />
                          </dd>
                          <dd
                            className={`numeric ${row.delta > 0 ? "up" : row.delta < 0 ? "down" : ""}`}
                          >
                            {row.delta > 0 ? "+" : ""}
                            {row.delta.toFixed(2)}
                          </dd>
                        </div>
                      );
                    })}
                  </dl>
                </div>
              )}
            </div>
          )}
          <p>
            {t("独立柜台结算单")} ·{" "}
            {t(
              report.summary.statement.status === "matched"
                ? "核平"
                : report.summary.statement.status === "mismatch"
                  ? "发现差异"
                  : "待复核",
            )}
            {report.summary.statement.sha256 && (
              <span title={report.summary.statement.sha256}>
                {" "}
                · {report.summary.statement.matched_days?.length} {t("已核交易日")} ·{" "}
                {report.summary.statement.sha256.slice(0, 12)}
              </span>
            )}
          </p>
          {report.statement_diffs.length > 0 && (
            <table className="lab-table">
              <thead>
                <tr>
                  {["交易日", "类型", "编号", "Trading 记录", "独立柜台结算单"].map(k => (
                    <th key={k}>{t(k)}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {report.statement_diffs.map((d, index) => (
                  <tr key={index}>
                    <td>{d.trading_day}</td>
                    <td>
                      {t(
                        (
                          {
                            missing_statement: "缺独立结算单",
                            missing_close: "缺柜台结算",
                            funds: "资金",
                            position: "持仓",
                            fill: "成交",
                          } as Record<string, string>
                        )[d.kind] ?? d.kind,
                      )}
                    </td>
                    <td>{d.identity?.join(" · ")}</td>
                    {[d.trading, d.statement].map((v, i) => (
                      <td key={i}>
                        {v && typeof v === "object"
                          ? Object.entries(v).map(([k, x]) => (
                              <div key={k}>
                                {k} {x}
                              </div>
                            ))
                          : (v ?? "—")}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {paging.pages > 1 && (
            <nav className="lab-toolbar" aria-label={t("对账明细")}>
              <button
                disabled={running || paging.page === 0}
                onClick={() => changePage(paging.page - 1)}
              >
                {t("上一页")}
              </button>
              <span>
                {paging.page + 1} / {paging.pages}
              </span>
              <button
                disabled={running || paging.page + 1 === paging.pages}
                onClick={() => changePage(paging.page + 1)}
              >
                {t("下一页")}
              </button>
            </nav>
          )}
          {report.bar_diffs.length > 0 && (
            <section>
              <h3>{t("策略输入 K 线差异（{count}）", { count: report.totals.bar_diffs ?? 0 })}</h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("交易日")}</th>
                    <th scope="col">{t("合约")}</th>
                    <th scope="col">{t("K 线结束")}</th>
                    <th scope="col">{t("类型")}</th>
                    <th scope="col">{t("说明")}</th>
                  </tr>
                </thead>
                <tbody>
                  {report.bar_diffs.map((diff, index) => (
                    <tr key={`${diff.end_ms}-${diff.symbol}-${index}`}>
                      <td>{diff.trading_day}</td>
                      <td>
                        {diff.contract}
                        {diff.far_contract && (
                          <div className="subtle">
                            {t("远月")} · {diff.far_contract}
                          </div>
                        )}
                      </td>
                      <td>{shortTime(BigInt(diff.end_ms))}</td>
                      <td>{diffKindText(diff.kind)}</td>
                      <td className="subtle">
                        {diff.fields
                          ? Object.entries(diff.fields)
                              .map(
                                ([field, item]) =>
                                  `${field}: ${item.live ?? "—"} / ${item.backtest ?? "—"}`,
                              )
                              .join(" · ")
                          : (diff.live_close ?? diff.backtest_close ?? "—")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {report.recorded_bar_diffs.length > 0 && (
            <section>
              <h3>
                {t("录制 K 线差异（{count}）", { count: report.totals.recorded_bar_diffs ?? 0 })}
              </h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("交易日")}</th>
                    <th scope="col">{t("合约")}</th>
                    <th scope="col">{t("类型")}</th>
                    <th scope="col">{t("说明")}</th>
                  </tr>
                </thead>
                <tbody>
                  {report.recorded_bar_diffs.map((diff, index) => (
                    <tr key={`${diff.end_ms}-${diff.symbol}-${index}`}>
                      <td>{diff.trading_day}</td>
                      <td>{diff.symbol}</td>
                      <td>{diffKindText(diff.kind)}</td>
                      <td className="subtle">
                        {diff.fields
                          ? Object.entries(diff.fields)
                              .map(
                                ([field, item]) =>
                                  `${field}: ${item.live ?? "—"} / ${item.backtest ?? "—"}`,
                              )
                              .join(" · ")
                          : (diff.live_close ?? diff.backtest_close ?? "—")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {report.decision_diffs.length > 0 && (
            <section>
              <h3>{t("目标仓位差异（{count}）", { count: report.totals.decision_diffs ?? 0 })}</h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("批次")}</th>
                    <th scope="col">{t("类型")}</th>
                    <th scope="col">{t("归因")}</th>
                    <th scope="col">{t("说明")}</th>
                  </tr>
                </thead>
                <tbody>
                  {report.decision_diffs.map((diff, index) => (
                    <tr key={`${diff.end_ms}-${index}`}>
                      <td className="numeric">{diff.sequence ?? "—"}</td>
                      <td>{diffKindText(diff.kind)}</td>
                      <td>{diff.caused_by_bar_diff ? t("因 K 线差异引起") : t("策略决策差异")}</td>
                      <td className="subtle">
                        {[
                          diff.ready
                            ? `ready: ${String(diff.ready.live)} / ${String(diff.ready.backtest)}`
                            : "",
                          diff.targets
                            ? Object.entries(diff.targets)
                                .map(
                                  ([sym, item]) =>
                                    `${sym}: ${item.live ?? "—"} / ${item.backtest ?? "—"}`,
                                )
                                .join(" · ")
                            : "",
                        ]
                          .filter(Boolean)
                          .join(" · ") || "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {(["fill_diffs", "matched_fills", "unfilled_orders"] as const).map(
            section =>
              report[section].length > 0 && (
                <section key={section}>
                  <h3>
                    {t(
                      section === "fill_diffs"
                        ? "成交与滑点差异（{count}）"
                        : section === "unfilled_orders"
                          ? "仅有委托（{count}）"
                          : "核平成交（{count}）",
                      { count: report.totals[section] ?? 0 },
                    )}
                  </h3>
                  <table className="lab-table">
                    <thead>
                      <tr>
                        <th scope="col">{t("交易日")}</th>
                        <th scope="col">{t("合约")}</th>
                        <th scope="col">{t("目标序号 / 成交回报")}</th>
                        <th scope="col">{t("方向")}</th>
                        <th scope="col">{t("开平")}</th>
                        <th scope="col">{t("类型")}</th>
                        <th scope="col" className="numeric">
                          {t("实盘 / 回测手数")}
                        </th>
                        <th scope="col" className="numeric">
                          {t("实盘 / 回测均价")}
                        </th>
                        <th scope="col" className="numeric">
                          {t("开盘滑点 / 相对回测（跳）")}
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {report[section].map((diff, index) => (
                        <tr
                          key={`${diff.trading_day}-${diff.contract}-${diff.side}-${diff.offset}-${index}`}
                        >
                          <td>{diff.trading_day}</td>
                          <td>{diff.contract}</td>
                          <td>
                            <details>
                              <summary>
                                {diff.target_sequence ?? "—"} · {diff.live_fills.length}
                              </summary>
                              {diff.orders.map(o => (
                                <div key={o.order_id}>
                                  #{o.leg} · {o.order_id} · {t("逐笔 / 回执 / 委托")} {o.filled} /{" "}
                                  {o.reported_filled ?? "—"} / {o.quantity}
                                </div>
                              ))}
                              {diff.backtest_fills.map(f => (
                                <div key={f.trade_id}>
                                  {t("回测")} · {f.order_id} / {f.trade_id}
                                </div>
                              ))}
                              {diff.live_fills.map(f => (
                                <div key={f.trade_id}>
                                  #{f.leg} · {f.order_id} / {f.trade_id} · {f.quantity} @ {f.price}{" "}
                                  · {ticksText(f.absolute_ticks ?? null)} /{" "}
                                  {ticksText(f.relative_ticks ?? null)}
                                </div>
                              ))}
                              {diff.decision_ms && <div>{shortTime(BigInt(diff.decision_ms))}</div>}
                              {diff.reference_open && (
                                <div>
                                  {t("次根开盘价")} {diff.reference_open}
                                </div>
                              )}
                            </details>
                          </td>
                          <td>{sideText(diff.side)}</td>
                          <td>{offsetText(diff.offset)}</td>
                          <td>{diffKindText(diff.kind)}</td>
                          <td className="numeric">
                            {diff.live_qty ?? "—"} / {diff.backtest_qty ?? "—"}
                          </td>
                          <td className="numeric">
                            {diff.live_vwap ?? "—"} / {diff.backtest_vwap ?? "—"}
                          </td>
                          <td className="numeric">
                            {ticksText(diff.absolute_ticks ?? null)} /{" "}
                            {ticksText(diff.relative_ticks ?? null)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>
              ),
          )}
          {report.other_fills.length > 0 && (
            <section>
              <h3>{t("账户其他成交（{count}）", { count: report.totals.other_fills ?? 0 })}</h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    {[
                      "交易日",
                      "合约",
                      "来源",
                      "委托 / 成交编号",
                      "方向",
                      "开平",
                      "手数 / 价格",
                    ].map(k => (
                      <th key={k}>{t(k)}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {report.other_fills.map(f => (
                    <tr key={f.trading_day + f.contract + f.trade_id + f.side}>
                      <td>{f.trading_day}</td>
                      <td>{f.contract}</td>
                      <td>{f.strategy_instance || t(f.source === "manual" ? "手工" : "外部")}</td>
                      <td>
                        {f.order_id} / {f.trade_id}
                      </td>
                      <td>{sideText(f.side)}</td>
                      <td>{offsetText(f.offset)}</td>
                      <td>
                        {f.quantity} / {f.price}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {report.account_diffs && report.account_diffs.length > 0 && (
            <section>
              <h3>
                {t("账户结算与费用差异（{count}）", { count: report.totals.account_diffs ?? 0 })}
              </h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("交易日")}</th>
                    <th scope="col">{t("今昨仓（实盘 / 回测）")}</th>
                    <th scope="col" className="numeric">
                      {t("实盘 / 回测手续费")}
                    </th>
                    <th scope="col" className="numeric">
                      {t("实盘 / 回测保证金")}
                    </th>
                    <th scope="col" className="numeric">
                      {t("实盘 / 回测日净盈亏")}
                    </th>
                    <th scope="col" className="numeric">
                      {t("实盘 / 回测结算权益")}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {report.account_diffs.map(diff => (
                    <tr key={diff.trading_day}>
                      <td>{diff.trading_day}</td>
                      <td>
                        {diff.positions.map(p => (
                          <div key={p.contract + p.side + p.bucket}>
                            {p.contract} · {sideText(p.side)} ·{" "}
                            {t(p.bucket === "today" ? "今仓" : "昨仓")} {p.live} / {p.backtest}
                          </div>
                        ))}
                      </td>
                      <td className="numeric">
                        {diff.live_commission ?? "—"} / {diff.backtest_commission ?? "—"}
                      </td>
                      <td className="numeric">
                        {diff.live_margin ?? "—"} / {diff.backtest_margin ?? "—"}
                      </td>
                      <td className="numeric">
                        {diff.live_net_pnl ?? "—"} / {diff.backtest_net_pnl ?? "—"}
                      </td>
                      <td className="numeric">
                        {diff.live_balance ?? "—"} / {diff.backtest_balance ?? "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
        </div>
      )}
    </section>
  );
}
