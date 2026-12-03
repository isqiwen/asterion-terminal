// Markdown summary builders copied from backtest, factor and live reconciliation views.
import type { FactorResult, RunDetail } from "../../src/generated/asterion/lab_pb";
import { runName } from "./research-lab";

const fmtPct = (v: number | undefined | null) =>
  v === undefined || v === null || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(2)}%`;
const fmtNum = (v: number | undefined | null, digits = 3) =>
  v === undefined || v === null || !Number.isFinite(v) ? "—" : v.toFixed(digits);

function fullSourcePath(
  repository: string | undefined,
  folder: "strategies" | "factors",
  id: string,
) {
  const stem = id.split(".")[0];
  if (!stem) return "";
  const rel = `${folder}/${stem}.py`;
  return repository ? `${repository.replace(/\/$/, "")}/${rel}` : rel;
}

export function formatFailedRunMarkdown(
  detail: RunDetail,
  record: Record<string, unknown>,
  repository?: string,
) {
  const s = detail.summary!;
  const rec = record as {
    params?: Record<string, unknown>;
    data?: {
      dataset_version?: string;
      symbols?: string[];
      begin_day?: string;
      end_day?: string;
      bars?: { period?: string };
    };
  };
  const src = fullSourcePath(repository, "strategies", s.strategy);
  const lines = [
    `## Backtest Failed: ${runName(s)} (${s.strategy})`,
    ...(src ? [`- Source: \`${src}\``] : []),
    `- Symbols: ${(rec.data?.symbols ?? s.symbols).join(", ")}`,
    `- Period: ${rec.data?.begin_day ?? s.firstDay} to ${rec.data?.end_day ?? s.lastDay} (${rec.data?.bars?.period ?? "day"})`,
    `- Params: ${JSON.stringify(rec.params ?? {})}`,
    `- Dataset: ${(rec.data?.dataset_version ?? "").slice(0, 12)}`,
    "",
    "### Error / Traceback",
    "```text",
    s.error || "Unknown error",
    "```",
  ];
  return lines.join("\n");
}

export function formatRunSummaryMarkdown(
  detail: RunDetail,
  record: Record<string, unknown>,
  note?: string,
  repository?: string,
) {
  const s = detail.summary!;
  const rec = record as {
    strategy?: { id?: string; commit?: string };
    params?: Record<string, unknown>;
    costs?: {
      deposit?: string;
      slippage_ticks?: number;
      competing_flow_multiple?: number;
      fee_multiplier?: string | number;
      margin_multiplier?: string | number;
    };
    data?: {
      dataset_version?: string;
      symbols?: string[];
      begin_day?: string;
      end_day?: string;
      bars?: { period?: string };
      diagnostics?: {
        trades?: {
          count?: number;
          win_rate?: number | null;
          payoff_ratio?: number | null;
          profit_factor?: number | null;
          avg_holding_days?: number | null;
        };
        costs?: {
          gross_pnl?: number;
          fees?: number;
          estimated_slippage?: number;
          net_pnl?: number;
          annual_turnover?: number | null;
        };
        capacity?: {
          cap_hit_rate?: number | null;
          p95_participation?: number | null;
          breakeven_extra_ticks?: number | null;
          breakeven_exit_ticks?: number | null;
          breakeven_alpha_decay?: number | null;
          unfilled_close_orders?: number;
        };
        exposure?: {
          peak_margin_ratio?: number | null;
          peak_gross_leverage?: number | null;
          avg_net_exposure?: number | null;
          max_drawdown_days?: number;
        };
        significance?: {
          psr?: number | null;
          dsr?: number | null;
          nw_t?: number | null;
          nw_p?: number | null;
          bootstrap?: {
            sharpe_ci?: [number, number] | null;
          } | null;
        };
        benchmark?: {
          total_return?: number | null;
          max_drawdown?: number | null;
          sharpe?: number | null;
        };
        by_symbol?: Array<{ symbol: string; net_pnl: number; fills: number }>;
        by_session?: Array<{ session: string; net_pnl: number; trades: number }>;
        trials?: { strategy_runs?: number; holdout_runs?: number };
      };
    };
  };
  const diag = rec.data?.diagnostics;
  const src = fullSourcePath(repository, "strategies", s.strategy);
  const lines = [
    `## Backtest: ${runName(s)} (${s.strategy})`,
    ...(src ? [`- Source: \`${src}\``] : []),
    `- Symbols: ${(rec.data?.symbols ?? s.symbols).join(", ")}`,
    `- Period: ${rec.data?.begin_day ?? s.firstDay} to ${rec.data?.end_day ?? s.lastDay} (${rec.data?.bars?.period ?? "day"})`,
    `- Params: ${JSON.stringify(rec.params ?? {})}`,
    `- Deposit: ${rec.costs?.deposit ?? "—"}, Slippage: ${rec.costs?.slippage_ticks ?? 0} ticks`,
    ...(rec.costs?.competing_flow_multiple != null
      ? [
          `- Same-signal external order flow: ${rec.costs.competing_flow_multiple}× own lots per bar`,
        ]
      : []),
    `- Dataset: ${(rec.data?.dataset_version ?? "").slice(0, 12)}${rec.strategy?.commit ? ` · Commit: ${rec.strategy.commit.slice(0, 12)}` : ""}`,
  ];
  if (note) lines.push(`- Note: ${note}`);
  lines.push(
    "",
    "### Core Metrics",
    `| Total Return | Annual Return | Sharpe | Max Drawdown | Calmar | Volatility | Win Days | Fills |`,
    `| --- | --- | --- | --- | --- | --- | --- | --- |`,
    `| ${fmtPct(s.metrics.total_return)} | ${fmtPct(s.metrics.annual_return)} | ${fmtNum(s.metrics.sharpe)} | ${fmtPct(s.metrics.max_drawdown)} | ${fmtNum(s.metrics.calmar)} | ${fmtPct(s.metrics.annual_volatility)} | ${fmtPct(s.metrics.winning_days)} | ${s.metrics.fills ?? 0} |`,
  );
  if (s.metrics.holdout_sharpe !== undefined || s.metrics.holdout_total_return !== undefined) {
    lines.push(
      `- Holdout: return ${fmtPct(s.metrics.holdout_total_return)}, sharpe ${fmtNum(s.metrics.holdout_sharpe)}, drawdown ${fmtPct(s.metrics.holdout_max_drawdown)} (dev sharpe ${fmtNum(s.metrics.development_sharpe)})`,
    );
  }
  if (
    s.metrics.out_of_sample_sharpe !== undefined ||
    s.metrics.out_of_sample_total_return !== undefined
  ) {
    lines.push(
      `- Out-of-Sample (Walk-Forward): return ${fmtPct(s.metrics.out_of_sample_total_return)}, sharpe ${fmtNum(s.metrics.out_of_sample_sharpe)}, drawdown ${fmtPct(s.metrics.out_of_sample_max_drawdown)}`,
    );
  }
  if (diag?.benchmark) {
    lines.push(
      `- Equal-Weight Benchmark: return ${fmtPct(diag.benchmark.total_return)}, sharpe ${fmtNum(diag.benchmark.sharpe)}, drawdown ${fmtPct(diag.benchmark.max_drawdown)}`,
    );
  }
  if (diag) {
    lines.push(
      "",
      "### Diagnostics",
      `- Trades: ${diag.trades?.count ?? 0}, win rate ${fmtPct(diag.trades?.win_rate)}, payoff ${fmtNum(diag.trades?.payoff_ratio, 2)}, profit factor ${fmtNum(diag.trades?.profit_factor, 2)}, avg hold ${fmtNum(diag.trades?.avg_holding_days, 1)}d`,
      `- Costs: gross ${fmtNum(diag.costs?.gross_pnl, 0)}, fees ${fmtNum(diag.costs?.fees, 0)}, slippage ${fmtNum(diag.costs?.estimated_slippage, 0)}, net ${fmtNum(diag.costs?.net_pnl, 0)}, turnover ${fmtNum(diag.costs?.annual_turnover, 2)}x`,
      `- Exposure: peak margin ${fmtPct(diag.exposure?.peak_margin_ratio)}, peak leverage ${fmtNum(diag.exposure?.peak_gross_leverage, 2)}x, avg net ${fmtPct(diag.exposure?.avg_net_exposure)}, max underwater ${diag.exposure?.max_drawdown_days ?? 0}d`,
    );
    if (diag.significance) {
      const ci = diag.significance.bootstrap?.sharpe_ci;
      lines.push(
        `- Significance: PSR ${fmtPct(diag.significance.psr)}, DSR ${fmtPct(diag.significance.dsr)}, Newey-West t=${fmtNum(diag.significance.nw_t, 2)} (p=${fmtNum(diag.significance.nw_p, 3)})${ci ? `, Sharpe 95% CI [${fmtNum(ci[0], 2)}, ${fmtNum(ci[1], 2)}]` : ""}`,
      );
    }
    if (
      diag.capacity &&
      (diag.capacity.cap_hit_rate != null || diag.capacity.p95_participation != null)
    ) {
      lines.push(
        `- Capacity: vol-cap hit ${fmtPct(diag.capacity.cap_hit_rate)}, P95 bar participation ${fmtPct(diag.capacity.p95_participation)}`,
      );
    }
    if (diag.capacity?.unfilled_close_orders != null) {
      lines.push(
        `- Additional adverse ticks to break even at fixed fills: ${fmtNum(diag.capacity.breakeven_extra_ticks, 3)} across all fills, ${fmtNum(diag.capacity.breakeven_exit_ticks, 3)} on exits alone. Incompletely filled close orders: ${diag.capacity.unfilled_close_orders}.`,
        `- Break-even decline in gross P&L at physical contract bar opens, holding execution costs fixed: ${fmtPct(diag.capacity.breakeven_alpha_decay)}.`,
      );
    }
    if (diag.trials?.strategy_runs) {
      lines.push(
        `- Trials: ${diag.trials.strategy_runs} runs for strategy${diag.trials.holdout_runs ? ` (${diag.trials.holdout_runs} on same holdout)` : ""}`,
      );
    }
    if (diag.by_symbol?.length) {
      lines.push(
        `- Top Symbols: ${diag.by_symbol
          .slice(0, 6)
          .map(item => `${item.symbol}: ${item.net_pnl.toFixed(0)} (${item.fills} fills)`)
          .join(", ")}`,
      );
    }
    if (diag.by_session?.length) {
      lines.push(
        `- By Session: ${diag.by_session
          .map(item => `${item.session}: ${item.net_pnl.toFixed(0)} (${item.trades} trades)`)
          .join(", ")}`,
      );
    }
  }
  return lines.join("\n");
}

export function formatFactorSummaryMarkdown(
  result: FactorResult,
  note?: string,
  repository?: string,
) {
  const ev = result.evaluation;
  const title =
    result.factorNames.length >= 2 ? result.factorNames.join(" + ") : (ev?.factor ?? result.id);
  const src = ev?.factor ? fullSourcePath(repository, "factors", ev.factor) : "";
  const lines = [
    `## Factor Evaluation: ${title}`,
    ...(src ? [`- Source: \`${src}\``] : []),
    `- Symbols (${result.symbols.length}): ${result.symbols.slice(0, 12).join(", ")}${result.symbols.length > 12 ? ", ..." : ""}`,
    `- Range: ${ev?.firstDay ?? ""} to ${ev?.lastDay ?? ""}${ev?.holdoutDay ? ` (holdout from ${ev.holdoutDay})` : ""}`,
    `- Hygiene: return=${ev?.returnMode || "close"}, winsorize=${Boolean(ev?.winsorize)}, neutralize=${ev?.neutralize || "none"}, vol_adjust=${Boolean(ev?.volAdjust)}, cost=${ev?.costBps ?? 0}bps`,
    `- Signal Persistence: autocorr=${fmtNum(result.autocorr)}, half_life=${result.halfLife ? `${fmtNum(result.halfLife, 1)} bars` : "—"}`,
    `- Dataset: ${(result.pinned?.datasetVersion ?? "").slice(0, 12)}`,
  ];
  if (note) lines.push(`- Note: ${note}`);
  if (result.horizons.length) {
    lines.push(
      "",
      "### IC Decay",
      `| Horizon | Mean IC | Std | ICIR | t-stat | HAC t | Positive | Days |`,
      `| --- | --- | --- | --- | --- | --- | --- | --- |`,
      ...result.horizons.map(
        h =>
          `| ${h.horizon} | ${fmtNum(h.mean)} | ${fmtNum(h.deviation)} | ${fmtNum(h.ir)} | ${fmtNum(h.t)} | ${fmtNum(h.tHac)} | ${fmtPct(h.positiveShare)} | ${h.days} |`,
      ),
    );
  }
  if (result.holdoutHorizons.length) {
    lines.push(
      "",
      "### Holdout IC Decay",
      ...result.holdoutHorizons.map(
        h =>
          `- Horizon ${h.horizon}: Mean IC ${fmtNum(h.mean)}, ICIR ${fmtNum(h.ir)}, HAC t ${fmtNum(h.tHac)} (${h.days} days)`,
      ),
    );
  }
  if (result.groups.length) {
    lines.push(
      "",
      "### Groups",
      ...result.groups.map(
        g => `- G${g.group}: mean ${fmtPct(g.meanReturn)}, turnover ${fmtPct(g.turnover)}`,
      ),
    );
  }
  return lines.join("\n");
}

export function formatReconcileSummaryMarkdown(report: {
  ok: boolean;
  metadata: {
    instance_id: string;
    package: string;
    symbols: string[];
    window_begin_day: string;
    window_end_day: string;
    period: string;
    dataset_version: string;
    published_dataset_version: string;
    run_id: string;
    opening_source: string;
    warmup_only: boolean;
  };
  summary: {
    statement: { status: string; sha256?: string };
    bars: { matched: number; missing_in_live: number; extra_in_live: number; mismatched: number };
    recorded_bars: {
      matched: number;
      missing_in_live: number;
      extra_in_live: number;
      mismatched: number;
    };
    decisions: {
      matched: number;
      missing_in_live: number;
      extra_in_live: number;
      mismatched: number;
    };
    fills: {
      live_fill_count: number;
      backtest_fill_count: number;
      matched: number;
      slippage_samples: number;
      p90_relative_ticks: number | null;
      mean_slippage_ticks: number | null;
      median_slippage_ticks: number | null;
      p90_slippage_ticks: number | null;
      max_slippage_ticks: number | null;
    };
    account?: {
      matched_days?: string[];
      missing_live_steps?: string[];
      pending_days?: string[];
      missing_in_live?: string[];
      missing_in_backtest?: string[];
      days: number;
      matched: number;
      commission_diff: string | null;
      margin_diff: string | null;
      net_pnl_diff: string | null;
      balance_diff: string | null;
    };
  };
}) {
  const { metadata: m, summary: s } = report;
  const ratio = (x: {
    matched: number;
    missing_in_live: number;
    extra_in_live: number;
    mismatched: number;
  }) => {
    const total = x.matched + x.missing_in_live + x.extra_in_live + x.mismatched;
    return total ? `${((x.matched / total) * 100).toFixed(2)}% (${x.matched}/${total})` : "—";
  };
  const lines = [
    `## Live Reconciliation: ${m.package} (${report.ok ? (s.account?.pending_days?.length ? "PENDING" : s.statement.status === "matched" ? "PASS" : "INTERNALLY MATCHED") : "DIFF"}${m.warmup_only ? ", warmup only" : ""})`,
    `- Instance: ${m.instance_id} · Symbols: ${m.symbols.join(", ")} · ${m.window_begin_day} to ${m.window_end_day} (${m.period})`,
    `- Reconciliation dataset: ${m.dataset_version} · Run: ${m.run_id || "—"} · Opening positions: ${m.opening_source}`,
    `- Input Bars Match: ${ratio(s.bars)}`,
    `- Recorded Bars Match: ${ratio(s.recorded_bars)}`,
    `- Decisions Match: ${ratio(s.decisions)}`,
    `- Fills: live ${s.fills.live_fill_count}, backtest ${s.fills.backtest_fill_count}, matched ${s.fills.matched}`,
    `- Independent statement: ${s.statement.status} ${s.statement.sha256 || ""}`,
    `- Published dataset: ${m.published_dataset_version || "—"}`,
    `- Slippage vs replay fill (P90, ticks): ${fmtNum(s.fills.p90_relative_ticks, 2)}`,
    `- Slippage vs next open (ticks, n=${s.fills.slippage_samples}): mean ${fmtNum(s.fills.mean_slippage_ticks, 2)}, median ${fmtNum(s.fills.median_slippage_ticks, 2)}, P90 ${fmtNum(s.fills.p90_slippage_ticks, 2)}, max ${fmtNum(s.fills.max_slippage_ticks, 2)}`,
  ];
  if (s.account && s.account.days > 0) {
    lines.push(
      `- Account Settlement: ${s.account.matched}/${s.account.days} days matched (fee diff ${s.account.commission_diff ?? "—"}, margin diff ${s.account.margin_diff ?? "—"}, balance diff ${s.account.balance_diff ?? "—"})`,
    );
  }
  for (const [label, days] of [
    ["Missing strategy steps", s.account?.missing_live_steps],
    ["Matched trading days", s.account?.matched_days],
    ["Pending settlement", s.account?.pending_days],
    ["Missing broker settlement", s.account?.missing_in_live],
    ["Missing replay settlement", s.account?.missing_in_backtest],
  ] as const) {
    if (days?.length) lines.push(`- ${label}: ${days.join(", ")}`);
  }
  return lines.join("\n");
}
