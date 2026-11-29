import { create } from "@bufbuild/protobuf";
import { Period, Side } from "../../src/generated/asterion/common_pb";
import {
  InstanceEventKind,
  InstanceState,
  type InstanceStatus,
  type Order,
  type Position,
} from "../../src/generated/asterion/trading_pb";
import type { Tone } from "../../src/ui/StatusBadge";
import {
  ParameterValueSchema,
  type ParameterValue,
} from "../../src/generated/asterion/strategy_pb";
import { decimalText } from "../../src/bridge/decimal";
import { key, t } from "./live-shared";

export type ParameterInput = {
  name: string;
  kind: "integer" | "number" | "flag" | "text";
  value: string;
};

const maximum = (1n << 63n) - 1n;

// The bar periods a live strategy can run on.
export const strategyPeriods = [
  Period.MINUTES_1,
  Period.MINUTES_5,
  Period.MINUTES_10,
  Period.MINUTES_15,
  Period.MINUTES_30,
  Period.MINUTES_60,
  Period.DAY,
];
export const periodText = (period: Period) =>
  period === Period.DAY
    ? t("日线")
    : t("{count} 分钟", { count: Period[period].replace("MINUTES_", "") });

export function parameterValues(rows: ParameterInput[]): Record<string, ParameterValue> {
  const entries: [string, ParameterValue][] = [];
  for (const row of rows) {
    let value: ParameterValue["value"];
    if (row.kind === "integer") {
      if (!/^-?\d+$/.test(row.value)) throw new Error(t("整数参数必须是完整的十进制整数。"));
      const integer = BigInt(row.value);
      if (integer < -maximum - 1n || integer > maximum) throw new Error(t("整数参数超出范围。"));
      value = { case: "integer", value: integer };
    } else if (row.kind === "number") {
      const number = Number(row.value);
      if (!row.value.trim() || !Number.isFinite(number))
        throw new Error(t("小数参数必须是有限数值。"));
      value = { case: "number", value: number };
    } else if (row.kind === "flag") {
      value = { case: "flag", value: row.value === "true" };
    } else {
      value = { case: "text", value: row.value };
    }
    entries.push([row.name, create(ParameterValueSchema, { value })]);
  }
  return Object.fromEntries(entries);
}

export function parameterText(parameter: ParameterValue): string {
  return parameter.value.case === "flag"
    ? t(parameter.value.value ? "是" : "否")
    : String(parameter.value.value ?? "—");
}

export const activeStrategy = (state?: InstanceState) =>
  state === InstanceState.STARTING ||
  state === InstanceState.WARMING ||
  state === InstanceState.READY;

// Long minus short lots of a contract, today's and earlier ones together.
function held(positions: readonly Position[], contract: string) {
  let lots = 0;
  for (const position of positions)
    if (key(position.instrument) === contract)
      lots +=
        (position.side === Side.BUY ? 1 : -1) *
        (Number(decimalText(position.todayLots)) + Number(decimalText(position.yesterdayLots)));
  return lots;
}

export function eventTone(kind: InstanceEventKind): Tone {
  if (kind === InstanceEventKind.BATCH_ABANDONED || kind === InstanceEventKind.MARKET_DISCONNECTED)
    return "danger";
  if (
    kind === InstanceEventKind.PAUSED ||
    kind === InstanceEventKind.FLATTENING ||
    kind === InstanceEventKind.FLATTEN_REQUESTED
  )
    return "attention";
  if (
    kind === InstanceEventKind.ORDER_SENT ||
    kind === InstanceEventKind.RESUMED ||
    kind === InstanceEventKind.MARKET_RECONNECTED
  )
    return "ok";
  return "neutral";
}

// Each contract an instance trades with its latest target and the account's net
// lots. A dominant series lists the months it targets or holds, else its first.
export function targetRows(
  instance: InstanceStatus,
  positions?: readonly Position[],
  workingOrders?: readonly Pick<Order, "instrument">[],
) {
  const configuration = instance.instance;
  const targetOf = (name: string): { target: string; lots?: number } => {
    const resolved = instance.resolvedTargets.find(item => key(item.instrument) === name);
    const pending = instance.pendingWeights.find(item => key(item.instrument) === name);
    const size = instance.lastDecision?.targets.find(item => key(item.instrument) === name)?.size;
    if (size?.case === "weight") {
      const weightText = `${decimalText(size.value)} ${t("权重")}`;
      if (pending) return { target: `${weightText} · ${t("待换算")}` };
      if (resolved) {
        const lots = Number(resolved.lots);
        return { target: `${resolved.lots.toString()} (${weightText})`, lots };
      }
      return { target: weightText };
    }
    if (size?.case === "lots") {
      return { target: size.value.toString(), lots: Number(size.value) };
    }
    if (resolved) {
      return { target: resolved.lots.toString(), lots: Number(resolved.lots) };
    }
    return { target: "—" };
  };
  const row = (label: string, name: string) => {
    const { target, lots: targetLots } = targetOf(name);
    const netLots = positions ? held(positions, name) : undefined;
    const net = netLots !== undefined ? String(netLots) : "—";
    const diff =
      netLots !== undefined && targetLots !== undefined ? targetLots - netLots : undefined;
    const off = diff !== undefined && diff !== 0;
    const working =
      off && workingOrders !== undefined
        ? workingOrders.some(item => key(item.instrument) === name)
        : undefined;
    return {
      name,
      label,
      target,
      net,
      delta: diff === undefined ? "—" : diff > 0 ? `+${diff}` : String(diff),
      off,
      working,
    };
  };
  return [
    ...(configuration?.instruments ?? []).map(instrument => row(key(instrument), key(instrument))),
    ...(configuration?.series ?? []).flatMap(series => {
      const active = series.contracts.filter(entry => {
        const name = key(entry.instrument);
        return (
          instance.lastDecision?.targets.some(item => key(item.instrument) === name) ||
          instance.resolvedTargets.some(item => key(item.instrument) === name) ||
          instance.pendingWeights.some(item => key(item.instrument) === name) ||
          (positions && held(positions, name) !== 0)
        );
      });
      const shown = active.length ? active : series.contracts.slice(0, 1);
      return shown.map(entry =>
        row(
          `${series.exchange}.${series.product} · ${key(entry.instrument)}`,
          key(entry.instrument),
        ),
      );
    }),
  ];
}
