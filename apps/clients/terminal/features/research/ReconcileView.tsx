import type { MessageInitShape } from "@bufbuild/protobuf";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { TradingConnection } from "../../src/bridge/client";
import { lab } from "../../src/bridge/lab";
import { tradingCall } from "../../src/bridge/trading";
import type { Instrument } from "../../src/generated/asterion/common_pb";
import type {
  ReconcileDayAccountSchema,
  ReconcileFill,
  ReconcilePositionSchema,
  ReconcileStep,
} from "../../src/generated/asterion/lab_pb";
import type { Bar } from "../../src/generated/asterion/strategy_pb";
import type {
  DayClose,
  StrategyRunSummary,
  StrategyStep,
} from "../../src/generated/asterion/trading_pb";
import { ActionError, useActionError } from "../../src/host/action-error";
import { type MessageValues, listSeparator, translate } from "../../src/i18n";
import { StatusBadge } from "../../src/ui/StatusBadge";
import { CopySummaryButton } from "./LabParts";
import { shortTime } from "./result-parts";
import { defaultForm, readConditions, saveConditions, scopeOf } from "./research-lab";
import { formatReconcileSummaryMarkdown } from "./research-markdown";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

const STEP_PAGE = 500;
const BAR_PAGE = 500;
const TRADE_PAGE = 200;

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
  mean_adverse_price: string | null;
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
  adverse_price?: string | null;
  adverse_ticks?: number | null;
};

type AccountSummary = {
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
  };
  bar_diffs: BarDiff[];
  recorded_bar_diffs: BarDiff[];
  decision_diffs: DecisionDiff[];
  fill_diffs: FillDiff[];
  account_diffs?: AccountDiff[];
};

const instrumentKey = (inst?: Instrument) => (inst ? `${inst.exchange}/${inst.symbol}` : "");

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
    }) as Record<string, string>
  )[kind] ?? kind;

function encodeDayAccount(
  day: string,
  close: DayClose | undefined,
  tracked: Map<string, Instrument>,
): MessageInitShape<typeof ReconcileDayAccountSchema> | null {
  const funds = close?.funds;
  if (!funds || (!funds.balance?.text && !funds.preBalance?.text)) return null;
  const positions: Array<MessageInitShape<typeof ReconcilePositionSchema>> = [];
  for (const pos of close.positions) {
    if (tracked.size > 0 && !tracked.has(instrumentKey(pos.instrument))) continue;
    positions.push({
      tradingDay: day,
      instrument: pos.instrument,
      side: pos.side,
      todayLots: pos.todayLots,
      yesterdayLots: pos.yesterdayLots,
      cost: pos.cost,
    });
  }
  return {
    tradingDay: day,
    preBalance: funds.preBalance,
    balance: funds.balance,
    commission: funds.commission,
    closeProfit: funds.closeProfit,
    positionProfit: funds.positionProfit,
    margin: funds.margin,
    deposit: funds.deposit,
    withdraw: funds.withdraw,
    positions,
  };
}

async function fetchLiveAndReconcile(
  accountId: string,
  instanceId: string,
  runId: string,
  repository: string,
): Promise<ReconcileReport> {
  const strategies = await tradingCall(accountId, { case: "getStrategies", value: {} });
  const targetInstance = instanceId.trim() || strategies.instance?.instance?.id || "";

  const allSteps: StrategyStep[] = [];
  let configuration = strategies.instance?.instance;
  let afterSequence = 0n;
  while (true) {
    const page = await tradingCall(accountId, {
      case: "getStrategyRun",
      value: { id: targetInstance, afterSequence, limit: STEP_PAGE },
    });
    if (page.configuration) configuration = page.configuration;
    if (!page.steps.length) break;
    allSteps.push(...page.steps);
    const lastSeq = page.steps[page.steps.length - 1]?.input?.sequence ?? 0n;
    if (page.steps.length < STEP_PAGE || lastSeq <= afterSequence) break;
    afterSequence = lastSeq;
  }
  const firstEndMs = allSteps[0]?.input?.bars[0]?.endMs;
  const lastEndMs = allSteps.at(-1)?.input?.bars[0]?.endMs;
  if (!configuration || firstEndMs === undefined || lastEndMs === undefined) {
    throw new Error(t("该账户没有可对账的策略运行记录"));
  }

  const matchedPkg = strategies.packages.find(
    pkg => pkg.name === configuration.packageName && pkg.version === configuration.packageVersion,
  );
  const resolvedRunId = runId.trim() || matchedPkg?.research?.runId || "";
  const resolvedDatasetVersion =
    configuration.warmup?.datasetVersion || matchedPkg?.research?.datasetVersion || "";

  const tracked = new Map<string, Instrument>();
  for (const inst of configuration.instruments) tracked.set(instrumentKey(inst), inst);
  for (const series of configuration.series) {
    for (const entry of series.contracts) {
      if (entry.instrument) tracked.set(instrumentKey(entry.instrument), entry.instrument);
    }
  }

  const trackedList = Array.from(tracked.values());
  const perContractBars: Bar[][] = Array.from({ length: trackedList.length }, () => []);
  const period = configuration.period;
  let nextIdx = 0;
  const fetchContractWorker = async () => {
    while (nextIdx < trackedList.length) {
      const slot = nextIdx++;
      const inst = trackedList[slot]!;
      const bucket = perContractBars[slot]!;
      let afterEndMs = firstEndMs - 1n;
      while (afterEndMs < lastEndMs) {
        const page = await tradingCall(accountId, {
          case: "getRecordedBars",
          value: { period, instrument: inst, afterEndMs, limit: BAR_PAGE },
        });
        if (!page.bars.length) break;
        bucket.push(...page.bars.filter(bar => bar.endMs <= lastEndMs));
        const lastEnd = page.bars[page.bars.length - 1]?.endMs ?? 0n;
        if (page.bars.length < BAR_PAGE || lastEnd <= afterEndMs) break;
        afterEndMs = lastEnd;
      }
    }
  };
  await Promise.all(
    Array.from({ length: Math.min(6, Math.max(1, trackedList.length)) }, () =>
      fetchContractWorker(),
    ),
  );
  const recordedBars = perContractBars.flat();

  const stepDays = Array.from(
    new Set(
      allSteps.flatMap(step => (step.input?.bars ?? []).map(bar => bar.tradingDay).filter(Boolean)),
    ),
  ).sort();
  const seenFills = new Set<string>();
  const liveFills: Array<Omit<ReconcileFill, "$typeName" | "$unknown">> = [];
  const dayAccountsByDay = new Map<string, MessageInitShape<typeof ReconcileDayAccountSchema>>();
  let accountDays: string[] = [];
  const queryDays = new Set(stepDays);
  for (const day of queryDays) {
    let offset = 0;
    while (true) {
      const page = await tradingCall(accountId, {
        case: "getDay",
        value: { tradingDay: day, offset, limit: TRADE_PAGE, oldestFirst: true, settledOnly: true },
      });
      if (offset === 0) {
        if (page.tradingDays.length > accountDays.length) {
          accountDays = page.tradingDays;
          for (const recorded of accountDays) {
            if (recorded >= stepDays[0]! && recorded <= stepDays.at(-1)!) queryDays.add(recorded);
          }
        }
        const encoded = encodeDayAccount(day, page.close, tracked);
        if (encoded) dayAccountsByDay.set(day, encoded);
      }
      if (!page.trades.length) break;
      for (const trade of page.trades) {
        const instKey = instrumentKey(trade.instrument);
        if (tracked.size > 0 && !tracked.has(instKey)) continue;
        if (trade.strategyInstance === undefined)
          throw new Error(t("Trading 未提供成交的策略实例归属"));
        if (trade.strategyInstance !== configuration.id) continue;
        const dedup = `${trade.tradingDay}|${trade.id}|${trade.side}`;
        if (seenFills.has(dedup)) continue;
        seenFills.add(dedup);
        liveFills.push({
          tradingDay: trade.tradingDay,
          instrument: trade.instrument,
          side: trade.side,
          offset: trade.offset,
          lots: trade.lots,
          price: trade.price,
        });
      }
      offset += page.trades.length;
      if (offset >= page.total || page.trades.length < TRADE_PAGE) break;
    }
  }
  if (stepDays.length > 0 && accountDays.length > 0) {
    for (const priorDay of accountDays.filter(d => d < stepDays[0]!).reverse()) {
      const priorPage = await tradingCall(accountId, {
        case: "getDay",
        value: { tradingDay: priorDay, offset: 0, limit: 1, oldestFirst: true, settledOnly: true },
      });
      const encoded = encodeDayAccount(priorDay, priorPage.close, tracked);
      if (encoded) {
        dayAccountsByDay.set(priorDay, encoded);
        break;
      }
    }
  }
  const dayAccounts = Array.from(dayAccountsByDay.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([, item]) => item);

  const stepsPayload: Array<Omit<ReconcileStep, "$typeName" | "$unknown">> = allSteps.map(
    (step, index) => ({
      sequence: step.input?.sequence ?? BigInt(index + 1),
      input: step.input,
      decision: step.decision,
    }),
  );

  const reply = await lab({
    case: "reconcileLive",
    value: {
      instance: configuration,
      steps: stepsPayload,
      recordedBars,
      liveFills,
      dayAccounts,
      runId: resolvedRunId,
      repository,
      datasetVersion: resolvedDatasetVersion,
    },
  });
  return JSON.parse(reply.report) as ReconcileReport;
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
        const result = await fetchLiveAndReconcile(acct, inst, run, repository);
        setReport(result);
      }).finally(() => setRunning(false));
    },
    [attempt, repository],
  );

  useEffect(() => {
    if (!autoStart || autoStarted.current || !accountId) return;
    autoStarted.current = true;
    execute(accountId, instanceId, runId);
  }, [autoStart, accountId, instanceId, runId, execute]);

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
    const samples = (report?.fill_diffs ?? [])
      .map(item => item.adverse_ticks)
      .filter((val): val is number => val != null && Number.isFinite(val));
    if (!samples.length) return null;
    const total = samples.length;
    const buckets = [
      { label: t("≤ 0 跳"), count: samples.filter(v => v <= 0).length, tone: "ok" as const },
      {
        label: t("0–1 跳"),
        count: samples.filter(v => v > 0 && v <= 1).length,
        tone: "neutral" as const,
      },
      {
        label: t("1–2 跳"),
        count: samples.filter(v => v > 1 && v <= 2).length,
        tone: "attention" as const,
      },
      {
        label: t("> 2 跳"),
        count: samples.filter(v => v > 2).length,
        tone: "danger" as const,
      },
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
            {t(!report.ok ? "发现差异" : pendingSettlement ? "待结算" : "对账通过")}
          </StatusBadge>
        )}
        {report?.metadata.warmup_only && <StatusBadge tone="neutral">{t("仅预热")}</StatusBadge>}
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
            {report.metadata.dataset_version.slice(0, 12)}
            {report.metadata.initial_equity
              ? ` · ${t("起始权益 {equity}", { equity: report.metadata.initial_equity })}`
              : ""}
            {report.metadata.initial_positions
              ? ` · ${t("初始持仓 {count} 项", { count: report.metadata.initial_positions })}`
              : ""}
          </p>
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
              <dt>{t("实盘滑点（均值 / P90）")}</dt>
              <dd className="numeric">
                {report.summary.fills.slippage_samples > 0
                  ? t("{mean} / {p90} 跳", {
                      mean: ticksText(report.summary.fills.mean_slippage_ticks),
                      p90: ticksText(report.summary.fills.p90_slippage_ticks),
                    })
                  : "—"}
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
          {report.bar_diffs.length > 0 && (
            <section>
              <h3>{t("策略输入 K 线差异（{count}）", { count: report.bar_diffs.length })}</h3>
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
                  {report.bar_diffs.slice(0, 50).map((diff, index) => (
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
              <h3>{t("录制 K 线差异（{count}）", { count: report.recorded_bar_diffs.length })}</h3>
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
                  {report.recorded_bar_diffs.slice(0, 50).map((diff, index) => (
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
              <h3>{t("目标仓位差异（{count}）", { count: report.decision_diffs.length })}</h3>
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
                  {report.decision_diffs.slice(0, 50).map((diff, index) => (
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
          {report.fill_diffs.length > 0 && (
            <section>
              <h3>{t("成交与滑点差异（{count}）", { count: report.fill_diffs.length })}</h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("交易日")}</th>
                    <th scope="col">{t("合约")}</th>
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
                      {t("不利滑点（跳）")}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {report.fill_diffs.slice(0, 50).map((diff, index) => (
                    <tr
                      key={`${diff.trading_day}-${diff.contract}-${diff.side}-${diff.offset}-${index}`}
                    >
                      <td>{diff.trading_day}</td>
                      <td>{diff.contract}</td>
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
                        {diff.adverse_ticks != null ? ticksText(diff.adverse_ticks) : "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
          {report.account_diffs && report.account_diffs.length > 0 && (
            <section>
              <h3>{t("账户结算与费用差异（{count}）", { count: report.account_diffs.length })}</h3>
              <table className="lab-table">
                <thead>
                  <tr>
                    <th scope="col">{t("交易日")}</th>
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
                  {report.account_diffs.slice(0, 50).map(diff => (
                    <tr key={diff.trading_day}>
                      <td>{diff.trading_day}</td>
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
