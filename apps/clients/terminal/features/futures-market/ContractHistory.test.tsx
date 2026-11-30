import { create } from "@bufbuild/protobuf";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ChartBarsSchema, StoredContractsSchema } from "../../src/generated/asterion/lab_pb";
import type { TerminalContext } from "../../src/host/feature-registry";
import { createWorkspaceDrafts, WorkspaceDraftScope } from "../../src/host/workspace/drafts";
import { ContractHistory } from "./ContractHistory";

type MockChartProps = {
  series: { kind: string; points: readonly unknown[] };
  verticalMarkers?: readonly { index: number; label: string; subtle?: boolean }[];
  viewRange?: { key: number; start: number; end: number };
  onVisibleRangeChange?: (start: number, end: number, dragging: boolean) => void;
};

const chartState = vi.hoisted(() => ({
  mounts: 0,
  lastProps: null as MockChartProps | null,
}));

vi.mock("@asterion/terminal/charts/PriceChart", async () => {
  const React = await import("react");
  return {
    PriceChart: (props: MockChartProps) => {
      React.useEffect(() => {
        chartState.mounts += 1;
      }, []);
      chartState.lastProps = props;
      return React.createElement("div", {
        "data-testid": "price-chart",
        "data-loaded": props.series.points.length,
        "data-view": props.viewRange ? `${props.viewRange.start}-${props.viewRange.end}` : "",
      });
    },
  };
});

const labRequest = vi.hoisted(() => vi.fn());
vi.mock("../../src/bridge/lab", () => ({ lab: labRequest }));
vi.mock("../../src/i18n", async importOriginal => ({
  ...(await importOriginal<typeof import("../../src/i18n")>()),
  translate: (_namespace: string, key: string) => key,
}));

afterEach(() => {
  vi.restoreAllMocks();
  labRequest.mockReset();
  chartState.mounts = 0;
  chartState.lastProps = null;
});

const context = {
  snapshot: { warehouse_endpoint: { host: "warehouse", port: 7450, fingerprint: "fp" } },
  busy: false,
  navigate: vi.fn(),
} as unknown as TerminalContext;

function makeMinuteBars(days: number, barsPerDay: number) {
  const bars = [];
  let ms = BigInt(Date.parse("2026-10-01T01:01:00Z"));
  for (let d = 0; d < days; d++) {
    const dayDate = new Date(Date.UTC(2026, 9, 1 + d)).toISOString().slice(0, 10);
    for (let i = 0; i < barsPerDay; i++) {
      bars.push({
        endMs: ms,
        tradingDay: dayDate,
        partial: false,
        open: { text: "21500" },
        high: { text: "21510" },
        low: { text: "21490" },
        close: { text: "21505" },
        volume: { text: "10" },
      });
      ms += 60_000n;
    }
    ms += 86_400_000n - BigInt(barsPerDay) * 60_000n;
  }
  return bars;
}

test("minute history opens a full trading day, adjusts time range, pans across 4000-bar buffers, and jumps by date without remounting", async () => {
  // 20 trading days * 300 bars/day = 6000 bars (> 4000 buffer limit).
  const bars = makeMinuteBars(20, 300);
  labRequest.mockImplementation(async (op: { case: string }) => {
    if (op.case === "listStoredContracts") {
      return create(StoredContractsSchema, {
        contracts: [
          {
            contract: "SHFE/ad/2026-12",
            minutes: { firstDay: "2026-10-01", lastDay: "2026-10-20", days: 20 },
          },
        ],
      });
    }
    if (op.case === "getChartBars") {
      return create(ChartBarsSchema, { datasetVersion: "v1", bars });
    }
    return {};
  });

  render(
    <WorkspaceDraftScope store={createWorkspaceDrafts()} namespace="test">
      <ContractHistory
        venue="SHFE"
        symbol="ad2612"
        historyContractId="SHFE/ad/2026-12"
        context={context}
        header={null}
      />
    </WorkspaceDraftScope>,
  );

  // Opens on the latest full trading day (300 bars) with 4000 bars buffered for smooth zoom/pan.
  await waitFor(() => expect(screen.getByText("5701–6000 / 6000")).toBeTruthy());
  expect(screen.getByTestId("price-chart").getAttribute("data-loaded")).toBe("4000");
  expect(chartState.mounts).toBe(1);
  // Subtle trading-day boundary markers sit at each new day inside the loaded 4000-bar window.
  const markers = chartState.lastProps?.verticalMarkers ?? [];
  expect(markers.length).toBe(13);
  expect(markers[0]).toEqual({ index: 100, label: "", subtle: true });
  expect(markers[markers.length - 1]).toEqual({ index: 3700, label: "", subtle: true });

  // Quick range preset expands to 3 trading days (900 bars) and 5 trading days (1500 bars).
  fireEvent.click(screen.getByRole("button", { name: "3日" }));
  expect(screen.getByText("5101–6000 / 6000")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "5日" }));
  expect(screen.getByText("4501–6000 / 6000")).toBeTruthy();

  // Zoom in and zoom out buttons adjust span smoothly without remounting.
  fireEvent.click(screen.getByRole("button", { name: "放大" }));
  expect(screen.getByText("4951–6000 / 6000")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "缩小" }));
  expect(screen.getByText("4531–6000 / 6000")).toBeTruthy();

  // Dragging near the left edge of the 4000-bar buffer re-centers seamlessly on release.
  act(() => {
    chartState.lastProps?.onVisibleRangeChange?.(50, 350, true);
  });
  expect(screen.getByText("2051–2350 / 6000")).toBeTruthy();
  act(() => {
    chartState.lastProps?.onVisibleRangeChange?.(50, 350, false);
  });
  expect(screen.getByText("2051–2350 / 6000")).toBeTruthy();
  expect(chartState.lastProps?.viewRange?.start).toBeGreaterThan(250);

  // Jumping to an early date loads the earlier buffer in place without unmounting PriceChart.
  const dateInput = screen.getByLabelText("跳转到日期");
  fireEvent.change(dateInput, { target: { value: "2026-10-03" } });
  expect(screen.getByText("601–900 / 6000")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "最早数据" }));
  expect(screen.getByText("1–300 / 6000")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "3日" }));
  expect(screen.getByText("1–900 / 6000")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "最新数据" }));
  expect(screen.getByText("5101–6000 / 6000")).toBeTruthy();
  expect(chartState.mounts).toBe(1);
});
