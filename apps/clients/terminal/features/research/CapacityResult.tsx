import { useState } from "react";
import { groupedText } from "../../src/bridge/decimal";
import {
  RunState,
  type CapacityReference,
  type RunSummary,
} from "../../src/generated/asterion/lab_pb";
import { getLocale, translate, type MessageValues } from "../../src/i18n";
import { parameterText, runState, slippageKey } from "./research-lab";
import { signed, states, VirtualScrollTable } from "./result-parts";

const t = (key: string, values?: MessageValues) =>
  translate("asterion.terminal.research", key, values);

function scenario(run: RunSummary) {
  return {
    run,
    deposit: parameterText(run.params.__deposit__),
    flow: Number(parameterText(run.params.__competing_flow__)),
    ticks: Number(parameterText(run.params[slippageKey])),
    outcome: run.capacityOutcome,
    netReturn: run.capacityOutcome ? run.metrics.total_return : undefined,
  };
}
type Point = ReturnType<typeof scenario>;
const percent = (v: number) =>
  new Intl.NumberFormat(getLocale(), { style: "percent", maximumSignificantDigits: 3 }).format(v);

function CapacitySlice({
  title,
  axis,
  points,
  open,
}: {
  title: string;
  axis: "flow" | "deposit";
  points: Point[];
  open: (id: string) => void;
}) {
  const capital = axis === "deposit";
  const label = (p: Point) => (capital ? p.deposit : `${p.flow}×`);
  const observed = points.flatMap(p => (p.netReturn === undefined ? [] : [p.netReturn]));
  const high = Math.max(0, ...observed),
    low = Math.min(0, ...observed);
  const y = (v: number) => (high === low ? 69 : 12 + (114 * (high - v)) / (high - low));
  const x = (i: number) => (points.length === 1 ? 223 : 70 + (i * 304) / (points.length - 1));
  const headers = [
    capital ? "初始资金（元）" : "同信号外部委托倍数",
    "净盈亏（元）",
    "净收益率",
    "成交笔数",
    "未完整平仓委托",
    "状态",
  ];
  let path = "";
  let previous = false;
  for (const [i, p] of points.entries()) {
    const traded = p.netReturn !== undefined && p.run.metrics.fills > 0;
    if (traded) path += `${previous ? "L" : "M"}${x(i)} ${y(p.netReturn!)} `;
    previous = traded;
  }
  return (
    <section className="lab-capacity-slice">
      <h3>{title}</h3>
      <svg viewBox="0 0 410 156" role="img" aria-label={t("净收益率按实测档位等距显示")}>
        {[...new Set([low, 0, high])].map(v => (
          <g key={v}>
            <line x1="66" x2="379" y1={y(v)} y2={y(v)} className={v === 0 ? "zero" : "grid"} />
            <text x="60" y={y(v) + 4} textAnchor="end">
              {percent(v)}
            </text>
          </g>
        ))}
        <path d={path} className="series" />
        {points.map((p, i) => (
          <g key={p.run.id}>
            {p.netReturn !== undefined && (
              <circle
                cx={x(i)}
                cy={y(p.netReturn)}
                r={3.5}
                className={p.run.metrics.fills ? "traded" : "empty"}
              >
                <title>
                  {label(p)} · {percent(p.netReturn)} ·{" "}
                  {t("成交 {count} 笔", { count: p.run.metrics.fills })}
                </title>
              </circle>
            )}
            {(i % Math.ceil(points.length / 5) === 0 || i === points.length - 1) && (
              <text x={x(i)} y="147" textAnchor="middle">
                {capital
                  ? new Intl.NumberFormat(getLocale(), { notation: "compact" }).format(
                      Number(p.deposit),
                    )
                  : label(p)}
              </text>
            )}
          </g>
        ))}
      </svg>
      <VirtualScrollTable
        label={title}
        columns={headers.length}
        headers={
          <tr>
            {headers.map(h => (
              <th key={h}>{t(h)}</th>
            ))}
          </tr>
        }
        rows={points}
        renderRow={p => (
          <tr key={p.run.id}>
            <td>
              {p.run.state === RunState.UNSPECIFIED || !p.run.startedMs ? (
                label(p)
              ) : (
                <button type="button" className="lab-link" onClick={() => open(p.run.id)}>
                  {label(p)}
                </button>
              )}
            </td>
            <td className={`numeric ${signed(p.netReturn)}`}>
              {p.outcome?.netPnl ? groupedText(p.outcome.netPnl) : "—"}
            </td>
            <td className={`numeric ${signed(p.netReturn)}`}>
              {p.netReturn === undefined ? "—" : percent(p.netReturn)}
            </td>
            <td className="numeric">{p.outcome ? p.run.metrics.fills : "—"}</td>
            <td className="numeric">{p.outcome?.unfilledCloseOrders ?? "—"}</td>
            <td title={p.run.error}>
              {t(
                p.outcome && p.run.metrics.fills === 0
                  ? "零成交"
                  : (states[runState(p.run.state)] ?? "排队中"),
              )}
            </td>
          </tr>
        )}
      />
    </section>
  );
}

export function CapacityResult({
  reference,
  runs,
  open,
}: {
  reference: CapacityReference;
  runs: readonly RunSummary[];
  open: (id: string) => void;
}) {
  const all = runs.map(scenario);
  const levels = [...new Set(all.map(p => p.ticks))].sort((a, b) => a - b);
  const [chosen, setChosen] = useState<number>();
  const ticks = chosen !== undefined && levels.includes(chosen) ? chosen : levels.at(-1);
  const points = all.filter(p => p.ticks === ticks);
  const first = runs.find(r => r.firstDay && r.lastDay);
  return (
    <div className="lab-result">
      <div className="lab-toolbar">
        {reference.sourceAvailable ? (
          <button type="button" className="lab-link" onClick={() => open(reference.runId)}>
            {t("来源回测 {id}", { id: reference.runId })}
          </button>
        ) : (
          <span className="subtle">{t("来源回测 {id}（已删除）", { id: reference.runId })}</span>
        )}
        {first && (
          <span className="subtle">
            {first.firstDay} – {first.lastDay}
          </span>
        )}
        <label className="lab-inline">
          {t("滑点（跳）")}{" "}
          <select value={ticks ?? ""} onChange={e => setChosen(Number(e.target.value))}>
            {levels.map(n => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="lab-segments">
        <CapacitySlice
          axis="flow"
          title={t("同向拥挤 · 本金 {amount} 元", { amount: reference.deposit?.text ?? "" })}
          points={points
            .filter(p => p.deposit === reference.deposit?.text)
            .sort((a, b) => a.flow - b.flow)}
          open={open}
        />
        <CapacitySlice
          axis="deposit"
          title={t("个人资金 · 零外部委托")}
          points={points
            .filter(p => p.flow === 0)
            .sort((a, b) => Number(a.deposit) - Number(b.deposit))}
          open={open}
        />
      </div>
      <p className="subtle">
        {t(
          "横轴等距展示实测档位，空心点表示零成交。外部倍数按同向委托手数计算，历史行情价格固定。",
        )}
      </p>
    </div>
  );
}
