import { fireEvent, render, screen, waitFor, within, cleanup } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { readySnapshot } from "../testing/core";

import { Settings } from "./Settings";
import version from "../../../../../VERSION?raw";

test("every settings page has its title, and trading connections have their own page", () => {
  const props = {
    snapshot: readySnapshot(),
    refresh: () => {},
    busy: false,
    trade: vi.fn().mockResolvedValue(undefined),
  };
  render(<Settings {...props} initialPage="trading" />);
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("交易服务");
  expect(screen.getByRole("button", { name: "添加交易连接" })).toBeTruthy();
  expect(screen.queryByRole("region", { name: "CTP 行情账户" })).toBeNull();
});

test("the two data pages each configure their own service without counter credentials", async () => {
  const snapshot = readySnapshot();
  snapshot.market_endpoint = null;
  const trade = vi.fn().mockResolvedValue(undefined);
  render(<Settings snapshot={snapshot} busy={false} trade={trade} initialPage="market" />);
  expect(screen.getByRole("heading", { name: "行情服务", level: 1 })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "历史数据供应商" })).toBeNull();
  expect(screen.queryByRole("button", { name: "CTP 行情账户" })).toBeNull();
  const market = screen.getByRole("region", { name: "连接" });
  fireEvent.click(within(market).getByRole("button", { name: "添加行情连接" }));
  const marketHost = within(market).getByLabelText("主机地址") as HTMLInputElement;
  expect(marketHost.value).toBe("");
  expect(marketHost.placeholder).toBe("192.168.50.20");
  fireEvent.change(within(market).getByLabelText("主机地址"), {
    target: { value: " 192.168.50.20 " },
  });
  fireEvent.change(within(market).getByLabelText("行情服务证书指纹"), {
    target: { value: "a".repeat(64) },
  });
  fireEvent.click(within(market).getByRole("button", { name: "保存连接" }));
  await waitFor(() =>
    expect(trade).toHaveBeenCalledWith("market.endpoint.save", {
      host: "192.168.50.20",
      port: 7451,
      fingerprint: "a".repeat(64),
    }),
  );
  cleanup();
  snapshot.warehouse_endpoint = null;
  render(<Settings snapshot={snapshot} busy={false} trade={trade} initialPage="warehouse" />);
  expect(screen.getByRole("heading", { name: "数据服务", level: 1 })).toBeTruthy();
  const warehouse = screen.getByRole("region", { name: "连接" });
  fireEvent.click(within(warehouse).getByRole("button", { name: "添加数据连接" }));
  const warehouseHost = within(warehouse).getByLabelText("主机地址") as HTMLInputElement;
  expect(warehouseHost.value).toBe("");
  expect(warehouseHost.placeholder).toBe("192.168.50.20");
  fireEvent.change(within(warehouse).getByLabelText("主机地址"), { target: { value: "h" } });
  fireEvent.change(within(warehouse).getByLabelText("数据服务证书指纹"), {
    target: { value: "b".repeat(64) },
  });
  fireEvent.click(within(warehouse).getByRole("button", { name: "保存连接" }));
  await waitFor(() =>
    expect(trade).toHaveBeenCalledWith("warehouse.endpoint.save", {
      host: "h",
      port: 7450,
      fingerprint: "b".repeat(64),
    }),
  );
});

test("about identifies the product version, native build commit, and selectable fingerprint without a copy button", () => {
  const snapshot = readySnapshot();
  snapshot.diagnostics.commit = "abc123456789";
  snapshot.client_fingerprint = "f".repeat(64);
  render(<Settings snapshot={snapshot} busy={false} trade={vi.fn()} initialPage="about" />);
  expect(screen.getByText(`${version.trim()} (abc123456789)`)).toBeTruthy();
  expect(screen.getByText("f".repeat(64))).toBeTruthy();
  expect(screen.queryByRole("button", { name: "复制" })).toBeNull();
});

test("about rotates the client TLS certificate only after explicit two-step confirmation", async () => {
  const snapshot = readySnapshot();
  snapshot.client_fingerprint = "f".repeat(64);
  const trade = vi.fn().mockResolvedValue(undefined);
  render(<Settings snapshot={snapshot} busy={false} trade={trade} initialPage="about" />);

  fireEvent.click(screen.getByRole("button", { name: "轮换本机证书" }));
  expect(
    screen.getByText(
      "轮换后原有客户端证书立即作废；请将新指纹登记至行情、数据与交易主机后再移除旧指纹。",
    ),
  ).toBeTruthy();
  expect(trade).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "确认轮换" }));
  await waitFor(() => expect(trade).toHaveBeenCalledWith("client.tls.rotate"));
});
