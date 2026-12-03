const {
  app,
  crashReporter,
  BrowserWindow,
  dialog,
  ipcMain,
  Menu,
  powerSaveBlocker,
  protocol,
  net,
  session,
  screen,
  shell,
} = require("electron");
const path = require("node:path");
const fs = require("node:fs");
const os = require("node:os");
const { diagnostics, processCrashReports } = require("./diagnostics.cjs");
const { pathToFileURL } = require("node:url");
const { labChannel } = require("./lab-channel.cjs");
const mcpClients = require("./mcp-clients.cjs");
const { createAiRunnerManager } = require("./ai-runner.cjs");
const root = path.resolve(__dirname, "../../../..");
const devUrl = !app.isPackaged ? process.env.ASTERION_DEV_URL : undefined;
if (devUrl && !/^http:\/\/127\.0\.0\.1:\d+$/.test(devUrl))
  throw new Error("Invalid desktop development URL");
const origin = devUrl || "asterion://app";
const renderer = app.isPackaged
  ? path.join(__dirname, "dist")
  : path.join(root, "apps/clients/terminal/dist");
const resources = app.isPackaged
  ? process.resourcesPath
  : path.join(root, "build/electron-resources");
// The native programs, libraries and configuration defaults the Terminal's
// local services run from.
process.env.ASTERION_APPLICATION_DIRECTORY = path.join(resources, "native");
// The built-in strategies and factors: research/ of the project, or the copy
// the package ships. They are copied read only into the strategy directory.
process.env.ASTERION_BUILTIN_RESEARCH = app.isPackaged
  ? path.join(process.resourcesPath, "research")
  : path.join(root, "research");
// Development runs on the runtime `pnpm prepare:python` made; an installed
// application installs its own at the first launch.
if (!app.isPackaged) process.env.ASTERION_PYTHON = path.join(resources, "python", "bin", "python3");
protocol.registerSchemesAsPrivileged([
  { scheme: "asterion", privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);
app.setName("Asterion Terminal");
// Run from source or installed, the Terminal keeps one set of settings.
if (!app.commandLine.hasSwitch("user-data-dir"))
  app.setPath("userData", path.join(app.getPath("appData"), "me.asterion.terminal"));
const dataRoot =
  process.env.ASTERION_ROOT ||
  (process.platform === "darwin"
    ? path.join(os.homedir(), "Library", "Application Support", "Asterion")
    : path.join(
        process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"),
        "asterion",
      ));
if (!path.isAbsolute(dataRoot)) throw new Error("Invalid Asterion root directory");
const product = app.isPackaged
  ? { version: app.getVersion(), commit: require("./package.json").buildCommit }
  : JSON.parse(
      fs.readFileSync(
        path.join(
          process.env.ASTERION_CPP_BUILD || path.join(root, "build/Release"),
          "product.json",
        ),
        "utf8",
      ),
    );
const logs = path.join(dataRoot, "terminal", "logs");
const report = diagnostics(logs, product);
const dumps = path.join(logs, "crashes");
fs.mkdirSync(dumps, { recursive: true, mode: 0o700 });
app.setPath("crashDumps", dumps);
crashReporter.start({
  uploadToServer: false,
  globalExtra: { version: product.version, commit: product.commit },
});
let main, settings, native, lab, aiRunner;
let sleepBlockerId = null;
let quitting = false;
let forceQuit = false;
let stoppingHost;
function setPreventSleep(active) {
  if (active) {
    if (sleepBlockerId === null || !powerSaveBlocker.isStarted(sleepBlockerId))
      sleepBlockerId = powerSaveBlocker.start("prevent-app-suspension");
  } else if (sleepBlockerId !== null) {
    if (powerSaveBlocker.isStarted(sleepBlockerId)) powerSaveBlocker.stop(sleepBlockerId);
    sleepBlockerId = null;
  }
}
function shutdownHost() {
  return (stoppingHost ??= (async () => {
    setPreventSleep(false);
    crashParsing.abort();
    try {
      await aiRunner?.stopAll();
    } catch (error) {
      report("ai.stop.failed", error);
    }
    try {
      lab?.close();
    } catch {
      // Closing sockets during exit must not mask quit completion.
    }
    try {
      native?.shutdown();
    } catch {
      // Native teardown still runs on environment exit if shutdown threw.
    }
  })());
}
const crashParsing = new AbortController();
app.once("will-quit", event => {
  event.preventDefault();
  void shutdownHost().finally(() => app.exit(0));
});
void processCrashReports(dumps, resources, report, crashParsing.signal).catch(error =>
  report("crash.report.failed", error),
);
process.on("uncaughtException", error => {
  report("uncaughtException", error);
  void shutdownHost().finally(() => app.exit(1));
});
process.on("unhandledRejection", error => {
  report("unhandledRejection", error);
  void shutdownHost().finally(() => app.exit(1));
});
app.on("child-process-gone", (_event, details) =>
  report("child-process-gone", JSON.stringify(details)),
);
// Quitting ends the Terminal's process; every local service watches it and
// stops by itself.
if (!app.isPackaged) {
  process.on("SIGINT", () => {
    forceQuit = true;
    app.quit();
  });
  process.on("SIGTERM", () => {
    forceQuit = true;
    app.quit();
  });
  process.on("message", message => {
    if (message?.type === "asterion:development-quit") {
      forceQuit = true;
      app.quit();
    }
  });
}
const owned = new Set();
function authorized(event) {
  const win = BrowserWindow.fromWebContents(event.sender);
  const frame = event.senderFrame;
  if (!win || !owned.has(win) || frame !== event.sender.mainFrame || !trusted(frame.url))
    throw new Error("Untrusted desktop request");
  return win;
}
function trusted(value) {
  try {
    const url = new URL(value);
    return `${url.protocol}//${url.host}` === origin;
  } catch {
    return false;
  }
}
function configure(win) {
  owned.add(win);
  win.on("closed", () => owned.delete(win));
  win.webContents.setWindowOpenHandler(({ url }) => {
    // Lightweight Charts' attribution opens its publisher in the system browser.
    if (url === "https://www.tradingview.com/")
      void shell.openExternal("https://www.tradingview.com/");
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    if (!trusted(url)) event.preventDefault();
  });
  win.webContents.on("will-attach-webview", event => event.preventDefault());
  win.webContents.on("console-message", details => {
    if (details.level === "error") report("renderer-error", details.message);
  });
  win.webContents.on("render-process-gone", (_event, details) => {
    report("render-process-gone", JSON.stringify(details));
    if (win === main) {
      quitting = true;
      if (settings && !settings.isDestroyed()) settings.destroy();
      app.quit();
    }
  });
}
// The page draws the title bar. macOS keeps the main window's buttons inset in
// it. Linux's own title bar follows the desktop's theme, not the Terminal's, so
// there every window drops it and has its buttons drawn over the page's right
// edge, in the theme's --canvas and --text colours and one pixel short of the
// bar's height so that its bottom rule stays whole.
// Every window draws its own title strip; the system's is hidden.
function chrome() {
  if (process.platform === "darwin")
    return { titleBarStyle: "hiddenInset", trafficLightPosition: { x: 12, y: 10 } };
  return {
    titleBarStyle: "hidden",
    titleBarOverlay: { color: "#121822", symbolColor: "#d0d7e2", height: 33 },
  };
}
function preferences() {
  return {
    preload: path.join(__dirname, "preload.cjs"),
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    webSecurity: true,
    // Quotes, data and accounts keep updating while the window is hidden.
    backgroundThrottling: false,
  };
}
function fit(bounds, area) {
  const width = Math.min(bounds.width, area.width),
    height = Math.min(bounds.height, area.height);
  return {
    width,
    height,
    x: Math.max(area.x, Math.min(bounds.x, area.x + area.width - width)),
    y: Math.max(area.y, Math.min(bounds.y, area.y + area.height - height)),
  };
}
function positionSettings(first) {
  const current = settings.getBounds();
  if (
    !first &&
    screen
      .getAllDisplays()
      .some(({ workArea }) =>
        Object.entries(fit(current, workArea)).every(([key, value]) => current[key] === value),
      )
  )
    return;
  const owner = main.getBounds(),
    area = screen.getDisplayMatching(owner).workArea;
  settings.setMinimumSize(Math.min(640, area.width), Math.min(440, area.height));
  settings.setBounds(
    fit(
      {
        ...current,
        x: Math.round(owner.x + (owner.width - current.width) / 2),
        y: Math.round(owner.y + (owner.height - current.height) / 2),
      },
      area,
    ),
  );
}
let openingSettings = null;
async function openSettings(category) {
  if (!["preferences", "market", "warehouse", "trading", "lab", "about"].includes(category))
    throw new Error("Invalid settings category");
  if (openingSettings) await openingSettings;
  if (settings && !settings.isDestroyed()) {
    if (settings.isMinimized()) settings.restore();
    positionSettings(false);
    settings.show();
    settings.focus();
    return;
  }
  const win = new BrowserWindow({
    ...chrome(),
    parent: main,
    modal: false,
    // A dialog-sized window over the main one, even when that is full screen.
    fullscreenable: false,
    maximizable: false,
    width: 820,
    height: 540,
    minWidth: 640,
    minHeight: 440,
    show: false,
    backgroundColor: "#0c1017",
    title: "Asterion Terminal — Settings",
    autoHideMenuBar: true,
    webPreferences: preferences(),
  });
  settings = win;
  configure(win);
  win.on("close", event => {
    if (!quitting) {
      event.preventDefault();
      win.hide();
      main?.focus();
    }
  });
  win.on("closed", () => {
    if (settings === win) settings = undefined;
  });
  positionSettings(true);
  openingSettings = win.loadURL(`${origin}/index.html?screen=settings&category=${category}`);
  try {
    await openingSettings;
  } catch (error) {
    if (settings === win) settings = undefined;
    if (!win.isDestroyed()) win.destroy();
    throw error;
  } finally {
    openingSettings = null;
  }
  if (!win.isDestroyed()) {
    win.show();
    win.focus();
  }
}
app.on("before-quit", () => {
  quitting = true;
});
app.on("window-all-closed", () => app.quit());
app
  .whenReady()
  .then(async () => {
    const allowed = permission =>
      permission === "clipboard-sanitized-write" || permission === "notifications";
    session.defaultSession.setPermissionRequestHandler((_web, permission, callback, details) =>
      callback(allowed(permission) && trusted(details.requestingUrl)),
    );
    session.defaultSession.setPermissionCheckHandler(
      (_web, permission, requestingOrigin) => allowed(permission) && trusted(requestingOrigin),
    );
    protocol.handle("asterion", request => {
      const url = new URL(request.url);
      if (url.host !== "app" || !["GET", "HEAD"].includes(request.method))
        return new Response("Forbidden", { status: 403 });
      let file;
      try {
        file = path.resolve(renderer, "." + decodeURIComponent(url.pathname));
      } catch {
        return new Response("Invalid path", { status: 400 });
      }
      if (!file.startsWith(renderer + path.sep)) return new Response("Forbidden", { status: 403 });
      return net.fetch(pathToFileURL(file).href);
    });
    session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
      const csp = devUrl
        ? "default-src 'self'; connect-src 'self' ws://127.0.0.1:*; style-src 'self' 'unsafe-inline'; img-src 'self' data:; script-src 'self' 'unsafe-inline'"
        : "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-src 'none'";
      callback({
        responseHeaders: { ...details.responseHeaders, "Content-Security-Policy": [csp] },
      });
    });
    native = require(path.join(resources, "native/asterion_terminal.node"));
    ipcMain.handle("asterion:request", async (event, body) => {
      authorized(event);
      if (
        typeof body !== "string" ||
        Buffer.byteLength(body) > 8 * 1024 * 1024 ||
        body.includes("\0")
      )
        throw new Error("Invalid native request");
      let parsed;
      try {
        parsed = JSON.parse(body);
      } catch {
        throw new Error("Invalid native request");
      }
      const method = parsed?.method;
      const maxBytes = method === "trading.call" ? 8 * 1024 * 1024 : 65536;
      if (typeof method !== "string" || Buffer.byteLength(body) > maxBytes)
        throw new Error("Invalid native request");
      return native.request(body);
    });
    ipcMain.handle("asterion:market-watch", async (event, restart) => {
      authorized(event);
      if (typeof restart !== "boolean") throw new Error("Invalid market watch request");
      return native.marketWatch(restart);
    });
    lab = labChannel(async () => {
      const reply = JSON.parse(
        await native.request(JSON.stringify({ version: 1, method: "lab.endpoint", params: {} })),
      );
      if (reply.error) throw new Error(reply.error.message);
      return reply.result.lab_endpoint.endpoint;
    });
    ipcMain.handle("asterion:lab", async (event, payload) => {
      authorized(event);
      if (!(payload instanceof Uint8Array)) throw new Error("Invalid lab request");
      return new Uint8Array(await lab(payload));
    });
    ipcMain.handle("asterion:settings", async (event, category) => {
      authorized(event);
      return openSettings(category);
    });
    ipcMain.handle("asterion:logs", async event => {
      authorized(event);
      // Native owns the environment's path. The renderer cannot supply a path
      // or substitute a remote node's directory.
      const reply = JSON.parse(
        await native.request(
          JSON.stringify({ version: 1, method: "runtime.snapshot", params: {} }),
        ),
      );
      if (reply.error) throw new Error(reply.error.message);
      const failure = await shell.openPath(reply.result.diagnostics.log_directory);
      if (failure) throw new Error(failure);
    });
    ipcMain.handle("asterion:research", async event => {
      authorized(event);
      const reply = JSON.parse(
        await native.request(
          JSON.stringify({ version: 1, method: "runtime.snapshot", params: {} }),
        ),
      );
      if (reply.error) throw new Error(reply.error.message);
      const directory = reply.result.research_directory;
      if (typeof directory !== "string" || !directory)
        throw new Error("Research directory is unavailable");
      fs.mkdirSync(directory, { recursive: true });
      const failure = await shell.openPath(directory);
      if (failure) throw new Error(failure);
    });
    ipcMain.handle("asterion:prevent-sleep", (event, active) => {
      authorized(event);
      if (typeof active !== "boolean") throw new Error("Invalid power save request");
      setPreventSleep(active);
    });
    const mcpRuntimeOptions = async () => {
      const reply = JSON.parse(
        await native.request(JSON.stringify({ version: 1, method: "lab.info", params: {} })),
      );
      if (reply.error) throw new Error(reply.error.message);
      const info = reply.result.lab_info || {};
      return {
        pythonExecutable: typeof info.python_executable === "string" ? info.python_executable : "",
        asterionRoot: typeof info.asterion_root === "string" ? info.asterion_root : "",
      };
    };
    ipcMain.handle("asterion:mcp-status", async event => {
      authorized(event);
      return mcpClients.listClientStatuses(await mcpRuntimeOptions());
    });
    ipcMain.handle("asterion:mcp-configure", async (event, clientId, action) => {
      authorized(event);
      if (typeof clientId !== "string" || typeof action !== "string") {
        throw new Error("Invalid MCP configuration request");
      }
      return mcpClients.configureClient(clientId, action, await mcpRuntimeOptions());
    });
    const aiLogs = path.join(logs, "ai");
    aiRunner = createAiRunnerManager();
    const readMcpStatusesSafe = async () => {
      try {
        return mcpClients.listClientStatuses(await mcpRuntimeOptions());
      } catch {
        return [];
      }
    };
    ipcMain.handle("asterion:ai-state", async event => {
      authorized(event);
      return aiRunner.state(await readMcpStatusesSafe());
    });
    ipcMain.handle("asterion:ai-models", async (event, runnerId, force) => {
      authorized(event);
      if (typeof runnerId !== "string" || !runnerId.trim()) {
        throw new Error("Invalid AI model list request");
      }
      return aiRunner.listModels(runnerId, { force: Boolean(force) });
    });
    ipcMain.handle("asterion:ai-start", async (event, params) => {
      authorized(event);
      if (!params || typeof params !== "object") {
        throw new Error("Invalid AI launch request");
      }
      const runtime = await mcpRuntimeOptions();
      const snapshotReply = JSON.parse(
        await native.request(
          JSON.stringify({ version: 1, method: "runtime.snapshot", params: {} }),
        ),
      );
      if (snapshotReply.error) throw new Error(snapshotReply.error.message);
      const researchDirectory = snapshotReply.result?.research_directory || "";
      const mcpStatuses = mcpClients.listClientStatuses(runtime);
      const started = await aiRunner.start({
        topic: params.topic,
        runnerId: typeof params.runnerId === "string" ? params.runnerId : "",
        model: typeof params.model === "string" ? params.model : "",
        pythonExecutable: runtime.pythonExecutable,
        asterionRoot: runtime.asterionRoot,
        researchDirectory,
        logDirectory: aiLogs,
        locale: typeof params.locale === "string" ? params.locale : app.getLocale(),
        mcpStatuses,
      });
      return { ...aiRunner.state(mcpClients.listClientStatuses(runtime)), started };
    });
    ipcMain.handle("asterion:ai-stop", async (event, topicId) => {
      authorized(event);
      if (typeof topicId !== "string" || !topicId.trim()) {
        throw new Error("Invalid AI stop request");
      }
      await aiRunner.stop(topicId);
      return aiRunner.state(await readMcpStatusesSafe());
    });
    ipcMain.handle("asterion:ai-open-log", async (event, topicId) => {
      authorized(event);
      const logPath = typeof topicId === "string" ? aiRunner.logPathFor(topicId) : "";
      const target =
        logPath &&
        path.dirname(path.resolve(logPath)) === path.resolve(aiLogs) &&
        fs.existsSync(logPath)
          ? logPath
          : aiLogs;
      fs.mkdirSync(aiLogs, { recursive: true, mode: 0o700 });
      const failure = await shell.openPath(target);
      if (failure) throw new Error(failure);
    });
    ipcMain.handle("asterion:close", event => authorized(event).close());
    ipcMain.handle("asterion:title", (event, title) => {
      const win = authorized(event);
      if (typeof title !== "string" || title.length > 256) throw new Error("Invalid window title");
      win.setTitle(title);
    });
    Menu.setApplicationMenu(
      Menu.buildFromTemplate([
        ...(process.platform === "darwin"
          ? [
              {
                label: app.name,
                submenu: [
                  { role: "about" },
                  { type: "separator" },
                  {
                    label: "Preferences…",
                    accelerator: "CmdOrCtrl+,",
                    click: () => void openSettings("preferences").catch(() => {}),
                  },
                  { type: "separator" },
                  { role: "services" },
                  { type: "separator" },
                  { role: "hide" },
                  { role: "hideOthers" },
                  { role: "unhide" },
                  { type: "separator" },
                  { role: "quit" },
                ],
              },
            ]
          : []),
        { role: "editMenu" },
        {
          label: "Window",
          submenu: [
            ...(process.platform !== "darwin"
              ? [
                  {
                    label: "Settings",
                    accelerator: "CmdOrCtrl+,",
                    click: () => void openSettings("preferences").catch(() => {}),
                  },
                  { type: "separator" },
                ]
              : []),
            { role: "minimize" },
            { role: "zoom" },
            { role: "togglefullscreen" },
            { role: "close" },
          ],
        },
      ]),
    );
    main = new BrowserWindow({
      ...chrome(),
      width: 1440,
      height: 940,
      minWidth: 800,
      minHeight: 600,
      show: false,
      backgroundColor: "#0c1017",
      title: "Asterion Terminal",
      autoHideMenuBar: true,
      webPreferences: preferences(),
    });
    configure(main);
    const confirmResearchClose = () => {
      const zh = /^zh/i.test(app.getLocale());
      const choice = dialog.showMessageBoxSync(main, {
        type: "warning",
        buttons: zh ? ["继续运行", "关闭并中断"] : ["Keep running", "Close and interrupt"],
        defaultId: 0,
        cancelId: 0,
        title: "Asterion Terminal",
        message: zh
          ? "仍有研究任务正在运行，关闭窗口会中断这些任务。"
          : "Research tasks are still running. Closing the window will interrupt them.",
      });
      return choice === 1;
    };
    main.webContents.on("will-prevent-unload", event => {
      if (forceQuit || confirmResearchClose()) event.preventDefault();
      else quitting = false;
    });
    main.on("close", event => {
      if (!forceQuit && aiRunner.hasActive()) {
        if (!confirmResearchClose()) {
          quitting = false;
          event.preventDefault();
          return;
        }
        forceQuit = true;
      }
      quitting = true;
    });
    main.on("closed", () => {
      quitting = true;
      if (settings && !settings.isDestroyed()) settings.destroy();
    });
    await main.loadURL(`${origin}/index.html`);
    // Opens filling the screen; it can still be resized or restored.
    main.maximize();
    main.show();
    // Pre-warm slow network-backed model discovery (`agy models`) in the background.
    void aiRunner.listModels("antigravity").catch(() => {});
  })
  .catch(error => {
    report("startup.failed", error);
    void shutdownHost().finally(() => app.exit(1));
  });
