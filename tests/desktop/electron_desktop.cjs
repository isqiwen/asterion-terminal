const { openView, openMarketSection } = require("./product-navigation.cjs");
// Editors such as VS Code export this; Electron would then start as plain Node.
delete process.env.ELECTRON_RUN_AS_NODE;
const { _electron: electron, expect } = require("@playwright/test");
const assert = require("node:assert/strict");
const { enterWorkbench, testNode } = require("./electron_startup.cjs");
const fs = require("node:fs/promises");
const { execFileSync } = require("node:child_process");
const os = require("node:os");
const path = require("node:path");
async function closeDesktop(application) {
  let timer;
  try {
    await Promise.race([
      application.close(),
      new Promise((_, reject) => {
        timer = setTimeout(
          () => reject(new Error("Electron did not release its process channels")),
          15000,
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}
(async () => {
  const temp = await fs.mkdtemp(path.join(os.tmpdir(), "asterion-electron-"));
  // The test Warehouse tests/support/e2e.py runs: this Terminal reads it with its reader identity.
  const identity = path.join(temp, "node/terminal/data/tls");
  await fs.mkdir(identity, { recursive: true });
  for (const extension of ["crt", "key"])
    await fs.copyFile(
      path.join(process.env.ASTERION_TEST_WAREHOUSE_TLS, `reader.${extension}`),
      path.join(identity, `client.${extension}`),
    );
  const python = path.resolve("build/electron-resources/python/bin/python3");
  const cli = path.join(temp, "bin");
  await fs.mkdir(cli);
  await fs.writeFile(
    path.join(cli, "codex"),
    `#!${python}\n` + (await fs.readFile(path.join(__dirname, "research_runner.py"), "utf8")),
    { mode: 0o755 },
  );
  const node = path.join(temp, "node");
  const session = (topic, operation) =>
    execFileSync(
      python,
      [
        "-I",
        "-B",
        "-c",
        [
          "from asterion_lab.ledger import ResearchLedger",
          "import sys, json",
          "ledger = ResearchLedger(sys.argv[1])",
          operation,
        ].join("\n"),
        path.join(node, "lab/data"),
        topic,
      ],
      { encoding: "utf8" },
    ).trim();
  const startRunner = async (page, id) => {
    session(
      id,
      "ledger.create_session(session_id=sys.argv[2], title='Process lifetime', dataset_version='test')",
    );
    await page.evaluate(
      id =>
        window.asterionDesktop.aiStart({
          topic: { id, title: "Process lifetime" },
          runnerId: "codex",
          locale: "en-US",
        }),
      id,
    );
    const record = path.join(node, id + ".json");
    await expect
      .poll(
        () =>
          fs.access(record).then(
            () => true,
            () => false,
          ),
        { timeout: 10000 },
      )
      .toBe(true);
    return JSON.parse(await fs.readFile(record, "utf8"));
  };
  const checkStopped = async (id, pids) => {
    await expect
      .poll(
        () =>
          pids.every(pid => {
            try {
              process.kill(pid, 0);
              return false;
            } catch (error) {
              if (error.code === "ESRCH") return true;
              throw error;
            }
          }),
        { timeout: 12000 },
      )
      .toBe(true);
    await expect
      .poll(
        () =>
          JSON.parse(
            session(
              id,
              [
                "data = ledger.get_session(sys.argv[2])",
                "print(json.dumps([[s['state'] for s in data['seats']], [e['summary'] for e in data['events'] if e['kind']=='hub']]))",
              ].join("\n"),
            ),
          ),
        { timeout: 10000 },
      )
      .toEqual([["idle"], ["Codex stopped"]]);
  };
  let application;
  const capture = async (page, name) => {
    if (!process.env.ASTERION_UI_SCREENSHOTS) return;
    await fs.mkdir(process.env.ASTERION_UI_SCREENSHOTS, { recursive: true });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.mouse.move(20, 20);
    const window = await application.browserWindow(page);
    // Capture the physical window; CDP screenshots crop Electron pages at native zoom.
    const pixels = await window.evaluate(async win =>
      (await win.webContents.capturePage()).toPNG().toString("base64"),
    );
    await fs.writeFile(
      path.join(process.env.ASTERION_UI_SCREENSHOTS, name + ".png"),
      Buffer.from(pixels, "base64"),
    );
  };
  const launch = () =>
    electron.launch({
      recordVideo: process.env.ASTERION_UI_VIDEO_DIR
        ? {
            dir: path.join(process.env.ASTERION_UI_VIDEO_DIR, "electron_desktop"),
            size: { width: 1440, height: 900 },
          }
        : undefined,
      chromiumSandbox: true,
      executablePath: require("../../scripts/desktop/electron-path.cjs")(),
      args: [path.resolve("apps/clients/terminal/electron"), `--user-data-dir=${temp}/ui`],
      env: {
        ...process.env,
        ASTERION_ROOT: node,
        PATH: cli + path.delimiter + process.env.PATH,
        ...testNode,
      },
      timeout: 30000,
    });
  try {
    application = await launch();
    const page = await application.firstWindow();
    page.on("pageerror", error => console.error("Renderer error:", error));
    await page.waitForFunction(() => !!window.asterionDesktop);
    assert.equal(await page.evaluate(() => typeof require), "undefined");
    assert.equal(await page.evaluate(() => typeof window.asterionDesktop.auth), "undefined");
    assert.equal(await page.evaluate(() => window.asterionDesktop.platform), process.platform);
    assert.equal(await page.evaluate(() => Notification.permission), "granted");

    // The page's title bar is the window's on both platforms.
    await expect(page.locator("html")).toHaveAttribute(
      "data-integrated-titlebar",
      process.platform === "darwin" ? "macos" : "overlay",
    );
    assert.equal(
      await page
        .locator(".terminal-titlebar")
        .evaluate(element => getComputedStyle(element).getPropertyValue("-webkit-app-region")),
      "drag",
    );
    if (process.platform !== "darwin") {
      // Linux draws the window buttons over the bar's right end.
      const bar = await page.evaluate(() => {
        const free = navigator.windowControlsOverlay.getTitlebarAreaRect();
        return {
          overlay: navigator.windowControlsOverlay.visible,
          free: free.x + free.width,
          width: innerWidth,
        };
      });
      assert.ok(bar.overlay && bar.free < bar.width, JSON.stringify(bar));
    }
    // "Copy diagnostic" writes the system clipboard; reading it stays denied.
    await page.bringToFront();
    await page.evaluate(() => navigator.clipboard.writeText("asterion diagnostic"));
    assert.equal(
      await application.evaluate(({ clipboard }) => clipboard.readText()),
      "asterion diagnostic",
    );
    await assert.rejects(page.evaluate(() => navigator.clipboard.readText()));
    const reply = await page.evaluate(async () =>
      JSON.parse(
        await window.asterionDesktop.request(
          JSON.stringify({ version: 1, method: "runtime.snapshot", params: {} }),
        ),
      ),
    );
    assert.equal(reply.result.protocol, 1);
    // Startup runs by itself and opens the workbench once every step passes.
    await enterWorkbench(page);
    await capture(page, "native-startup");
    if (process.platform !== "darwin") {
      // F11 fills the screen and gives the window back.
      const window = await application.browserWindow(page);
      const toggle = () =>
        application.evaluate(({ BrowserWindow, Menu }) => {
          const item = Menu.getApplicationMenu()
            .items.flatMap(entry => entry.submenu?.items ?? [])
            .find(entry => entry.role === "togglefullscreen");
          item.click(undefined, BrowserWindow.getAllWindows()[0]);
          return item.accelerator;
        });
      assert.equal(await toggle(), "F11");
      await expect.poll(() => window.evaluate(win => win.isFullScreen())).toBe(true);
      await toggle();
      await expect.poll(() => window.evaluate(win => win.isFullScreen())).toBe(false);
    }
    const call = async (method, params = {}) => {
      const reply = JSON.parse(
        await page.evaluate(
          body => window.asterionDesktop.request(body),
          JSON.stringify({ version: 1, method, params }),
        ),
      );
      assert.equal(reply.error, undefined, JSON.stringify(reply.error));
      return reply.result;
    };
    await call("warehouse.endpoint.save", {
      host: "127.0.0.1",
      port: Number(process.env.ASTERION_TEST_WAREHOUSE_PORT),
      fingerprint: process.env.ASTERION_TEST_WAREHOUSE_FINGERPRINT,
    });
    await call("market.endpoint.save", {
      host: "127.0.0.1",
      port: Number(process.env.ASTERION_TEST_MARKET_PORT),
      fingerprint: process.env.ASTERION_TEST_MARKET_FINGERPRINT,
    });
    await openView(page, "market");
    await expect(page.locator(".market-workspace")).toBeVisible();
    await expect(page.getByRole("button", { name: "断开", exact: true })).toHaveCount(0);

    await call("market.watchlist", { instruments: [{ exchange: "SHFE", symbol: "rb2610" }] });
    await openMarketSection(page, "自选");
    const priceHeading = page
      .locator(".market-quote-table table th")
      .filter({ hasText: /^现价/ })
      .first();
    await priceHeading.getByRole("button").click();
    await expect(priceHeading).toHaveAttribute("aria-sort", "descending");
    await openView(page, "dataset");
    await openMarketSection(page, "自选");
    await expect(priceHeading).toHaveAttribute("aria-sort", "descending");
    await openMarketSection(page, "期货全景");
    await expect(priceHeading).toHaveAttribute("aria-sort", "descending");
    await openMarketSection(page, "自选");
    await expect(priceHeading).toHaveAttribute("aria-sort", "descending");
    await capture(page, "native-watchlist-sort");
    await openView(page, "market");

    const columnButton = page.getByRole("button", { name: "表头设置", exact: true });
    // Dialog focus restoration is independent of the runner's foreground application.
    const columnFocus = () => columnButton.evaluate(button => document.activeElement === button);
    await columnButton.click();
    const columnDialog = page.getByRole("dialog", { name: "行情表头设置" });
    await expect(columnDialog).toBeVisible();
    await columnDialog.getByRole("checkbox", { name: "持仓量", exact: true }).uncheck();
    await columnDialog.getByRole("button", { name: "应用列设置", exact: true }).click();
    await expect.poll(columnFocus).toBe(true);
    await openView(page, "research");
    await openView(page, "market");
    await columnButton.click();
    await expect(
      columnDialog.getByRole("checkbox", { name: "持仓量", exact: true }),
    ).not.toBeChecked();
    await capture(page, "native-quote-columns");
    await page.keyboard.press("Escape");
    await expect(columnDialog).toHaveCount(0);
    await expect.poll(columnFocus).toBe(true);

    // The research page reaches the lab service the Terminal starts.
    await openView(page, "research");
    await expect(
      page.getByRole("table", { name: "策略库" }).getByRole("button", { name: /^MaCross/ }),
    ).toBeVisible();
    await capture(page, "native-research");
    // A draft of the market page, which must survive the settings window and a restart.
    await openView(page, "market");
    await page.getByRole("searchbox", { name: "搜索市场合约", exact: true }).fill("cu");

    const modifier = process.platform === "darwin" ? "Meta" : "Control";
    await page.keyboard.press(`${modifier}+b`);
    await expect(page.locator(".activity-rail")).toHaveClass(/collapsed/);
    await page.keyboard.press(`${modifier}+b`);
    await expect(page.locator(".activity-rail")).toHaveClass(/expanded/);
    const opened = application.waitForEvent("window");
    await page.keyboard.press(`${modifier}+,`);
    await opened;
    const windows = application.windows();
    assert.equal(windows.length, 2);
    const settings = windows.find(window => window !== page);
    await settings.waitForFunction(
      () => document.querySelector(".settings") || document.body.textContent.includes("偏好"),
    );
    await expect(settings.locator(".status-bar, .notification-center")).toHaveCount(0);
    // Settings messages must reach the main window.
    await settings.evaluate(() => {
      const channel = new BroadcastChannel("asterion.notifications");
      channel.postMessage({
        message: "fixture settings warning",
        namespace: "host",
        severity: "warning",
      });
      channel.close();
    });
    await expect(page.locator(".notification-latest")).toContainText("fixture settings warning");
    const first = await application.evaluate(({ BrowserWindow }) =>
      BrowserWindow.getAllWindows().map(w => ({
        id: w.id,
        parent: w.getParentWindow()?.id,
        bounds: w.getBounds(),
        preferences: w.webContents.getLastWebPreferences(),
      })),
    );
    const child = first.find(w => w.parent);
    assert.ok(child);
    for (const w of first) {
      assert.equal(w.preferences.nodeIntegration, false);
      assert.equal(w.preferences.contextIsolation, true);
      assert.equal(w.preferences.sandbox, true);
    }
    await settings.evaluate(() => {
      window.retainedDraft = "retained";
    });
    const visible = () =>
      application.evaluate(
        ({ BrowserWindow }, id) => BrowserWindow.fromId(id).isVisible(),
        child.id,
      );
    const bounds = () =>
      application.evaluate(
        ({ BrowserWindow }, id) => BrowserWindow.fromId(id).getBounds(),
        child.id,
      );
    // The page can load before its window is shown, and X11 reports a
    // window's place a moment after it appears: wait for two equal readings.
    await expect.poll(visible).toBe(true);
    let placed;
    await expect
      .poll(async () => {
        const previous = placed;
        placed = await bounds();
        return JSON.stringify(placed) === JSON.stringify(previous);
      })
      .toBe(true);
    await settings.keyboard.press(`${modifier}+w`);
    await expect.poll(visible).toBe(false);
    await page.evaluate(() => window.asterionDesktop.openSettings("preferences"));
    assert.equal(application.windows().length, 2);
    assert.equal(await settings.evaluate(() => window.retainedDraft), "retained");
    await expect.poll(bounds).toEqual(placed);
    assert.equal(
      await page.getByRole("searchbox", { name: "搜索市场合约", exact: true }).inputValue(),
      "cu",
    );
    // Real Chromium zoom exercises the installed host's layout, not a CSS transform.
    for (const window of [page, settings]) {
      const contents = await application.browserWindow(window);
      await contents.evaluate(win => win.webContents.setZoomFactor(1.25));
      await window.evaluate(
        () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))),
      );
      const overflow = await window.evaluate(() => {
        const main = document.querySelector(".settings-content, .terminal-business");
        return {
          root: document.documentElement.scrollWidth > innerWidth,
          content: main ? main.scrollWidth > main.clientWidth + 1 : true,
        };
      });
      assert.deepEqual(
        overflow,
        { root: false, content: false },
        "Desktop content must fit at 125% zoom",
      );
      await capture(window, window === settings ? "native-settings-125" : "native-workbench-125");
      await contents.evaluate(win => win.webContents.setZoomFactor(1));
    }
    await page.evaluate(() => {
      // The public settings helper selects reused windows through this storage event.
      localStorage.setItem(
        "asterion.settings.category",
        JSON.stringify({ page: "warehouse", nonce: Date.now() }),
      );
      return window.asterionDesktop.openSettings("warehouse");
    });
    await expect(settings.getByRole("heading", { name: "数据服务", exact: true })).toBeVisible();
    await settings.getByRole("button", { name: "偏好设置", exact: true }).click();
    await capture(settings, "native-settings");
    await settings.getByLabel("语言", { exact: true }).selectOption("en-US");
    await expect(
      page.getByRole("searchbox", { name: "Search market contracts", exact: true }),
    ).toHaveValue("cu");
    await settings.getByLabel("Language", { exact: true }).selectOption("zh-CN");
    await expect(page.getByRole("searchbox", { name: "搜索市场合约", exact: true })).toHaveValue(
      "cu",
    );
    assert.equal(await page.evaluate(() => window.open("https://example.com") === null), true);
    // The workspace in use survives a whole desktop restart.
    await settings.evaluate(() => window.asterionDesktop.close());

    await page.reload();
    await enterWorkbench(page);
    await openView(page, "research");
    const stoppedPids = await startRunner(page, "stop-runner");
    const closePids = await startRunner(page, "close-runner");
    await page.evaluate(() => window.asterionDesktop.aiStop("stop-runner"));
    await checkStopped("stop-runner", stoppedPids);
    closePids.forEach(pid => process.kill(pid, 0));
    const mainWindow = await application.browserWindow(page);
    await application.evaluate(({ dialog }) => {
      globalThis.__origShowMessageBoxSync = dialog.showMessageBoxSync;
      dialog.showMessageBoxSync = () => 0;
    });
    try {
      await mainWindow.evaluate(win => win.close());
      assert.equal(await mainWindow.evaluate(win => win.isDestroyed()), false);
      closePids.forEach(pid => process.kill(pid, 0));
      await application.evaluate(({ dialog }) => {
        dialog.showMessageBoxSync = () => 1;
      });
      await closeDesktop(application);
      application = undefined;
    } finally {
      if (application) {
        await application
          .evaluate(({ dialog }) => {
            if (globalThis.__origShowMessageBoxSync) {
              dialog.showMessageBoxSync = globalThis.__origShowMessageBoxSync;
              delete globalThis.__origShowMessageBoxSync;
            }
          })
          .catch(() => {});
      }
    }
    await checkStopped("close-runner", closePids);
    application = await launch();
    const restored = await application.firstWindow();
    await enterWorkbench(restored);
    await expect(
      restored.getByRole("navigation", { name: "业务工作区" }).getByRole("button"),
    ).toHaveCount(4);
    await expect(
      restored.locator(".workspace-tabs").getByRole("button", { name: "研究", exact: true }),
    ).toHaveAttribute("aria-current", "page", { timeout: 60000 });
    await openMarketSection(restored, "自选");
    await expect(restored.locator(".market-workspace")).toBeVisible();
    await capture(restored, "native-watchlist");
    const orphanPids = await startRunner(restored, "lost-owner");
    const closed = application.waitForEvent("close");
    application.process().kill("SIGKILL");
    await closed;
    application = undefined;
    await checkStopped("lost-owner", orphanPids);
    console.log(
      "Electron: direct startup without Cloud, no authentication IPC, startup, real C++ bridge, renderer isolation, settings ownership/reuse/bounds, cross-window locale, retained draft, shortcuts and workspace restore after desktop restart passed",
    );
  } finally {
    try {
      if (application) await closeDesktop(application);
    } finally {
      // The services exit with the application that started them.
      await new Promise(resolve => setTimeout(resolve, 2000));
      await fs.rm(temp, { recursive: true, force: true });
    }
  }
})().catch(error => {
  console.error(error);
  // A child left running by the failure would otherwise keep Node waiting forever.
  process.exit(1);
});
