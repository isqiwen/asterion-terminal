import { create } from "@bufbuild/protobuf";
import { expect, test } from "vitest";
import { Side } from "../../src/generated/asterion/common_pb";
import { InstanceStatusSchema, PositionSchema } from "../../src/generated/asterion/trading_pb";
import { registerTerminalFeatures } from "../../src/host/feature-registry";
import { feature } from "./feature";
import { parameterValues, targetRows } from "./strategy-instance";

registerTerminalFeatures([feature]);

test("typed parameters retain int64, false and empty text and reject ambiguous values", () => {
  const values = parameterValues([
    { name: "count", kind: "integer", value: "9223372036854775807" },
    { name: "enabled", kind: "flag", value: "false" },
    { name: "label", kind: "text", value: "" },
  ]);
  expect(values.count.value).toEqual({ case: "integer", value: 9223372036854775807n });
  expect(values.enabled.value).toEqual({ case: "flag", value: false });
  expect(values.label.value).toEqual({ case: "text", value: "" });
  expect(() =>
    parameterValues([{ name: "count", kind: "integer", value: "9223372036854775808" }]),
  ).toThrow();
  expect(() => parameterValues([{ name: "ratio", kind: "number", value: "Infinity" }])).toThrow();
});

test("targetRows formats resolved integer lots and pending legs for weighted strategies", () => {
  const rb = { exchange: "SHFE", symbol: "rb2610" };
  const ic = { exchange: "CFFEX", symbol: "IC2606" };
  const status = create(InstanceStatusSchema, {
    instance: { id: "w-1", instruments: [rb, ic] },
    lastDecision: {
      sequence: 5n,
      ready: true,
      targets: [
        { instrument: rb, size: { case: "weight", value: { text: "0.25" } } },
        { instrument: ic, size: { case: "weight", value: { text: "-0.15" } } },
      ],
    },
    resolvedTargets: [{ instrument: rb, lots: 4n }],
    frozenEquity: { text: "500000" },
    pendingWeights: [{ instrument: ic, weight: { text: "-0.15" } }],
  });
  const rows = targetRows(status, [
    create(PositionSchema, {
      instrument: rb,
      side: Side.BUY,
      todayLots: { text: "3" },
      yesterdayLots: { text: "0" },
    }),
  ]);
  expect(rows[0]).toMatchObject({
    name: "SHFE.rb2610",
    target: "4 (0.25 权重)",
    net: "3",
    delta: "+1",
    off: true,
  });
  expect(rows[1]).toMatchObject({
    name: "CFFEX.IC2606",
    target: "-0.15 权重 · 待换算",
    net: "0",
    delta: "—",
    off: false,
  });
});
