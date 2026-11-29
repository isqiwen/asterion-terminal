import { create } from "@bufbuild/protobuf";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
import { lab } from "../../bridge/lab";
import { RunsSchema, StrategiesSchema } from "../../generated/asterion/lab_pb";
import { QuoteFrameSchema, Subscription } from "../../generated/asterion/market_pb";
import { MarketStoreContext, applyFrames, createMarketStore } from "../market";
import { CommandPalette } from "./CommandPalette";

vi.mock("../../bridge/lab", () => ({ lab: vi.fn() }));

beforeEach(() => {
  vi.mocked(lab).mockReset();
  HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) {
    this.removeAttribute("open");
  };
});

test("command palette searches contracts and strategies and dispatches primary and secondary actions", async () => {
  vi.mocked(lab).mockImplementation(async operation => {
    if (operation?.case === "listStrategies") {
      return create(StrategiesSchema, {
        strategies: [{ id: "dual_ma.DualMA", description: "Dual moving average" }],
        factors: [{ id: "price.momentum", description: "Momentum signal" }],
      }) as never;
    }
    return create(RunsSchema, {}) as never;
  });

  const marketView = applyFrames(
    null,
    [
      create(QuoteFrameSchema, {
        frame: {
          case: "full",
          value: {
            rows: [
              {
                instrument: { exchange: "SHFE", symbol: "rb2701" },
                subscription: Subscription.ACTIVE,
              },
            ],
          },
        },
      }),
    ],
    true,
  ).view!;
  const store = createMarketStore(marketView);
  const navigate = vi.fn();
  const onClose = vi.fn();
  const openSettings = vi.fn();

  const { rerender } = render(
    <MarketStoreContext.Provider value={store}>
      <CommandPalette
        open={true}
        onClose={onClose}
        snapshot={{ research_directory: "/research", trading_connections: [] } as never}
        navigate={navigate}
        openSettings={openSettings}
      />
    </MarketStoreContext.Provider>,
  );

  await waitFor(() => expect(lab).toHaveBeenCalled());
  const input = screen.getByRole("combobox", { name: "搜索合约、策略、因子或工作区" });

  // Search contract and trigger Shift+Enter for Trading ticket
  fireEvent.change(input, { target: { value: "rb2701" } });
  expect(screen.getByRole("option", { name: /rb2701/i })).toBeTruthy();
  fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
  expect(navigate).toHaveBeenCalledWith("workspace.trading", {
    params: { contract: "SHFE.rb2701" },
  });
  expect(onClose).toHaveBeenCalledTimes(1);

  // Re-open and click "研究" secondary action on the contract
  navigate.mockClear();
  rerender(
    <MarketStoreContext.Provider value={store}>
      <CommandPalette
        open={true}
        onClose={onClose}
        snapshot={{ research_directory: "/research", trading_connections: [] } as never}
        navigate={navigate}
        openSettings={openSettings}
      />
    </MarketStoreContext.Provider>,
  );
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "rb2701" } });
  fireEvent.click(screen.getByRole("button", { name: "研究" }));
  expect(navigate).toHaveBeenCalledWith("workspace.lab-strategies", {
    params: { symbols: "SHFE/rb" },
  });

  // Search strategy and press Enter
  navigate.mockClear();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "DualMA" } });
  fireEvent.keyDown(screen.getByRole("combobox"), { key: "Enter" });
  expect(navigate).toHaveBeenCalledWith("workspace.lab-strategies", {
    params: { openStrategy: "dual_ma.DualMA" },
  });
});
