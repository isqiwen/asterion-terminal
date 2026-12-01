import { fireEvent, render, screen, waitFor, within, cleanup } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { readySnapshot, serveCore } from "../testing/core";
import { readPreferences, savePreferences } from "../ui/preferences";
import { useSplitSize } from "../ui/SplitSash";

import { Settings } from "./Settings";
import version from "../../../../../VERSION?raw";

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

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

test("about exposes build diagnostics, selectable fingerprint, logs folder and licenses", async () => {
  const snapshot = readySnapshot();
  snapshot.diagnostics.commit = "abc123456789";
  snapshot.diagnostics.log_directory = "/tmp/asterion-test";
  snapshot.client_fingerprint = "f".repeat(64);
  snapshot.market_endpoint = null;
  snapshot.warehouse_endpoint = null;
  snapshot.lab = { state: "ready", pid: 4321, restarts: 0, error: "" };

  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  const openLogs = vi.fn().mockResolvedValue(undefined);
  serveCore(() => ({
    ...snapshot,
    lab_info: {
      cache_directory: "/tmp/asterion-test/lab/data/warehouse-cache",
      cache_bytes: 2 * 1024 * 1024,
      python_state: "ready",
      python_version: "3.12.12",
    },
  }));
  vi.stubGlobal("asterionDesktop", {
    platform: "linux",
    arch: "x64",
    versions: { electron: "44.4.5", chrome: "136.0.0", node: "22.0.0" },
    request: vi.fn(),
    lab: vi.fn(),
    openSettings: vi.fn(),
    openLogs,
    setTitle: vi.fn(),
    close: vi.fn(),
  });

  render(<Settings snapshot={snapshot} busy={false} trade={vi.fn()} initialPage="about" />);

  expect(screen.getByText(`${version.trim()} (abc123456789)`)).toBeTruthy();
  expect(screen.getByText("Linux x64 · Electron 44.4.5 · Chromium 136.0.0")).toBeTruthy();
  expect(screen.getByText("f".repeat(64))).toBeTruthy();
  expect(screen.getByText("/tmp/asterion-test")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "复制" })).toBeNull();
  expect(screen.queryByRole("region", { name: "本机研究服务" })).toBeNull();
  expect(screen.queryByRole("region", { name: "快捷键" })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "打开本机日志目录" }));
  await waitFor(() => expect(openLogs).toHaveBeenCalledOnce());

  fireEvent.click(screen.getByRole("button", { name: "复制诊断信息" }));
  await waitFor(() => {
    const diagnostic = writeText.mock.calls.at(-1)?.[0] as string;
    expect(diagnostic).toContain(`${version.trim()} (abc123456789)`);
    expect(diagnostic).toContain("Linux x64");
    expect(diagnostic).toContain("ffffffffffff…");
    expect(diagnostic).toContain("Python 3.12.12");
  });

  expect(screen.getByText("第三方开源组件许可")).toBeTruthy();
  expect(screen.getByText("CodeMirror 6")).toBeTruthy();
});

test("lab settings page shows runtime, strategy/cache paths, concurrency setting and maintenance actions", async () => {
  const snapshot = readySnapshot();
  snapshot.research_directory = "/tmp/asterion-test/research";
  snapshot.lab = { state: "ready", pid: 4321, restarts: 0, error: "" };
  const openResearch = vi.fn().mockResolvedValue(undefined);
  const mcpStatus = vi.fn().mockResolvedValue([
    {
      id: "antigravity",
      name: "Antigravity",
      configPath: "/home/test/.gemini/config/mcp_config.json",
      detected: true,
      state: "unconfigured",
      error: "",
    },
    {
      id: "claude",
      name: "Claude Code",
      configPath: "/home/test/.claude.json",
      detected: true,
      state: "configured",
      error: "",
    },
  ]);
  const mcpConfigure = vi.fn().mockResolvedValue([
    {
      id: "antigravity",
      name: "Antigravity",
      configPath: "/home/test/.gemini/config/mcp_config.json",
      detected: true,
      state: "configured",
      error: "",
    },
    {
      id: "claude",
      name: "Claude Code",
      configPath: "/home/test/.claude.json",
      detected: true,
      state: "configured",
      error: "",
    },
  ]);
  const aiState = vi.fn().mockResolvedValue({
    runners: [
      {
        id: "antigravity",
        name: "Antigravity",
        available: true,
        mcpConfigured: false,
        executable: "/home/test/.gemini/bin/agy",
      },
      {
        id: "claude",
        name: "Claude Code",
        available: true,
        mcpConfigured: true,
        executable: "/usr/local/bin/claude",
      },
    ],
    runs: [],
  });
  const aiModels = vi
    .fn()
    .mockResolvedValue([{ id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" }]);
  vi.stubGlobal("asterionDesktop", {
    platform: "linux",
    request: vi.fn(),
    lab: vi.fn(),
    openSettings: vi.fn(),
    openLogs: vi.fn(),
    openResearch,
    mcpStatus,
    mcpConfigure,
    aiState,
    aiModels,
    setTitle: vi.fn(),
    close: vi.fn(),
  });
  serveCore(() => ({
    ...snapshot,
    lab_info: {
      cache_directory: "/tmp/asterion-test/lab/data/warehouse-cache",
      cache_bytes: 2 * 1024 * 1024,
      python_state: "ready",
      python_version: "3.12.12",
      python_executable: "/opt/asterion/python/bin/python3",
      asterion_root: "/home/test/.local/share/asterion",
    },
  }));
  const trade = vi.fn().mockResolvedValue(undefined);
  render(<Settings snapshot={snapshot} busy={false} trade={trade} initialPage="lab" />);

  expect(screen.getByRole("heading", { name: "研究服务", level: 1 })).toBeTruthy();
  expect(await screen.findByText("Python 3.12.12 · 已就绪")).toBeTruthy();
  expect(screen.getByText("4321")).toBeTruthy();
  expect(screen.getByText("/tmp/asterion-test/research")).toBeTruthy();
  expect(screen.getByText("2 MiB")).toBeTruthy();
  expect(screen.getByText("/tmp/asterion-test/lab/data/warehouse-cache")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "打开策略目录" }));
  await waitFor(() => expect(openResearch).toHaveBeenCalledOnce());

  fireEvent.change(screen.getByLabelText("并行任务数"), { target: { value: "2" } });
  expect(readPreferences().labProcesses).toBe(2);

  const sleepToggle = screen.getByRole("checkbox", {
    name: "运行研究任务时阻止系统休眠",
  }) as HTMLInputElement;
  expect(sleepToggle.checked).toBe(true);
  fireEvent.click(sleepToggle);
  expect(readPreferences().preventSleepOnLab).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: "清理缓存" }));
  await waitFor(() => expect(trade).toHaveBeenCalledWith("lab.cache.clear"));

  fireEvent.click(screen.getByRole("button", { name: "重启 Lab" }));
  await waitFor(() => expect(trade).toHaveBeenCalledWith("lab.restart"));

  // External AI MCP integration & default CLI/model preferences
  expect(await screen.findByRole("heading", { name: "Antigravity" })).toBeTruthy();
  const launcherSelect = await screen.findByLabelText("默认 AI 启动器");
  fireEvent.change(launcherSelect, { target: { value: "antigravity" } });
  expect(readPreferences().aiRunner).toBe("antigravity");
  const modelSelect = await screen.findByLabelText("默认模型");
  await waitFor(() => expect(screen.getByText("Gemini 4 Neon (High)")).toBeTruthy());
  fireEvent.change(modelSelect, { target: { value: "gemini-4-neon-high" } });
  expect(readPreferences().aiModels?.antigravity).toBe("gemini-4-neon-high");
  fireEvent.click(screen.getByRole("button", { name: "接入" }));
  await waitFor(() => expect(mcpConfigure).toHaveBeenCalledWith("antigravity", "install"));
});

test("preferences toggle alerts and reset persisted layout live", () => {
  serveCore(() => readySnapshot());
  savePreferences({
    density: "compact",
    colors: "china",
    desktopNotifications: true,
    alertSound: false,
    labProcesses: 0,
    preventSleepOnLab: true,
  });
  localStorage.setItem("asterion.split.market-pane", "612");
  localStorage.setItem("asterion.rail.collapsed", "1");

  function SplitProbe() {
    const [size] = useSplitSize("asterion.split.market-pane", 400, 240, 800);
    return <output data-testid="split-size">{size}</output>;
  }

  render(
    <>
      <SplitProbe />
      <Settings snapshot={readySnapshot()} busy={false} trade={vi.fn()} initialPage="preferences" />
    </>,
  );

  expect(screen.getByTestId("split-size").textContent).toBe("612");

  const desktopToggle = screen.getByRole("checkbox", { name: /桌面通知/ }) as HTMLInputElement;
  const soundToggle = screen.getByRole("checkbox", { name: /提示音/ }) as HTMLInputElement;
  expect(desktopToggle.checked).toBe(true);
  expect(soundToggle.checked).toBe(false);

  fireEvent.click(desktopToggle);
  fireEvent.click(soundToggle);
  expect(readPreferences().desktopNotifications).toBe(false);
  expect(readPreferences().alertSound).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: "恢复默认布局" }));
  expect(localStorage.getItem("asterion.split.market-pane")).toBeNull();
  expect(localStorage.getItem("asterion.rail.collapsed")).toBeNull();
  expect(screen.getByTestId("split-size").textContent).toBe("400");
  expect(screen.getByText("已恢复默认布局")).toBeTruthy();
});
