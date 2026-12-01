"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const mcpClients = require("./mcp-clients.cjs");

const TOPIC_ID_RE = /^[A-Za-z0-9._-]{1,80}$/;
// Matches CSI and OSC terminal escape sequences so status summaries stay plain text.
const ANSI_RE =
  // eslint-disable-next-line no-control-regex
  /\x1B(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1B]*(?:\x07|\x1B\\)|[@-Z\\-_])/g;
const MAX_LINE_LEN = 240;
const KILL_GRACE_MS = 5000;

const RUNNER_DEFS = [
  {
    id: "claude",
    name: "Claude Code",
    mode: "headless",
    mcpClientId: "claude",
    binaries: ["claude"],
    macPaths: [],
  },
  {
    id: "codex",
    name: "Codex",
    mode: "headless",
    mcpClientId: "codex",
    binaries: ["codex"],
    macPaths: [],
  },
  {
    id: "antigravity-ide",
    name: "Antigravity IDE",
    mode: "ide",
    mcpClientId: "antigravity",
    binaries: ["antigravity-ide", "antigravity"],
    macPaths: [
      "/Applications/Antigravity.app/Contents/Resources/app/bin/antigravity",
      "/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide",
    ],
  },
];

function isExecutableFile(filePath) {
  try {
    if (!fs.statSync(filePath).isFile()) return false;
    fs.accessSync(filePath, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function searchDirectories(env = process.env, homeDir = os.homedir(), platform = process.platform) {
  const raw = String(env.PATH || "")
    .split(path.delimiter)
    .map(item => item.trim())
    .filter(Boolean);
  // Desktop launchers on Linux/macOS often omit user-local and Homebrew binary directories.
  const extras = [
    path.join(homeDir, ".local", "bin"),
    ...(platform === "darwin" ? ["/opt/homebrew/bin"] : []),
    "/usr/local/bin",
  ];
  const seen = new Set();
  const out = [];
  for (const dir of [...raw, ...extras]) {
    const resolved = path.resolve(dir);
    if (seen.has(resolved)) continue;
    seen.add(resolved);
    out.push(resolved);
  }
  return out;
}

function findExecutable(def, dirs, platform) {
  for (const dir of dirs) {
    for (const bin of def.binaries) {
      const candidate = path.join(dir, bin);
      if (isExecutableFile(candidate)) return candidate;
    }
  }
  if (platform === "darwin") {
    for (const candidate of def.macPaths) {
      if (isExecutableFile(candidate)) return candidate;
    }
  }
  return "";
}

function detectRunners({
  env = process.env,
  homeDir = os.homedir(),
  platform = process.platform,
  mcpStatuses = [],
} = {}) {
  const dirs = searchDirectories(env, homeDir, platform);
  const configured = new Set(
    (Array.isArray(mcpStatuses) ? mcpStatuses : [])
      .filter(item => item && item.state === "configured")
      .map(item => item.id),
  );
  return RUNNER_DEFS.map(def => {
    const executable = findExecutable(def, dirs, platform);
    return {
      id: def.id,
      name: def.name,
      mode: def.mode,
      available: Boolean(executable),
      mcpConfigured: configured.has(def.mcpClientId),
      executable,
    };
  });
}

function pickRunner(runners, requestedId = "") {
  const cleanId = String(requestedId || "").trim();
  if (cleanId) {
    const matched = runners.find(item => item.id === cleanId);
    if (!matched) throw new Error(`Unsupported AI runner: ${cleanId}`);
    if (!matched.available) throw new Error(`${matched.name} is not installed`);
    return matched;
  }
  const headless = runners.find(item => item.available && item.mode === "headless");
  if (headless) return headless;
  const ide = runners.find(item => item.available && item.mode === "ide");
  if (ide) return ide;
  throw new Error("No supported external AI launcher is installed");
}

function validateTopic(topic) {
  if (!topic || typeof topic !== "object") {
    throw new Error("Invalid research topic");
  }
  const id = String(topic.id || "").trim();
  if (!TOPIC_ID_RE.test(id)) {
    throw new Error("Invalid research topic ID");
  }
  const title = String(topic.title || "").trim();
  if (!title || title.length > 240) {
    throw new Error("Invalid research topic title");
  }
  const goal = String(topic.goal || "")
    .trim()
    .slice(0, 2000);
  const datasetVersion = String(topic.datasetVersion || "")
    .trim()
    .slice(0, 128);
  const holdoutBegin = String(topic.holdoutBegin || "")
    .trim()
    .slice(0, 32);
  const trialBudget = Number.isFinite(Number(topic.trialBudget))
    ? Math.max(0, Math.floor(Number(topic.trialBudget)))
    : 0;
  const trialsUsed = Number.isFinite(Number(topic.trialsUsed))
    ? Math.max(0, Math.floor(Number(topic.trialsUsed)))
    : 0;
  return { id, title, goal, datasetVersion, holdoutBegin, trialBudget, trialsUsed };
}

function buildTopicPrompt(topic, locale = "zh-CN") {
  const remaining = Math.max(0, topic.trialBudget - topic.trialsUsed);
  const english = /^en/i.test(String(locale || ""));
  if (english) {
    return [
      `Continue Asterion Lab research topic \`${topic.id}\` (${topic.title}) via the \`asterion-lab\` MCP server.`,
      topic.goal ? `Goal: ${topic.goal}` : "",
      topic.datasetVersion ? `Pinned dataset_version: ${topic.datasetVersion}` : "",
      topic.holdoutBegin
        ? `Sealed holdout_begin: ${topic.holdoutBegin} (keep all exploration strictly before this date; use allow_holdout=true only for final lab_red_team_audit).`
        : "",
      `Trial budget: ${topic.trialsUsed}/${topic.trialBudget} used (${remaining} remaining).`,
      `Workflow: inspect the topic via ledger_get_session and ledger_search_graveyard first, report live seat activity with ledger_update_seat throughout, advance hypotheses through Thinker -> Barrier (lab_barrier_check) -> Builder (lab_run_backtest / lab_run_sweep) -> Red Team (lab_red_team_audit), record every falsified idea in Graveyard with failure_tags and ledger_post_event, and mark seats idle before finishing.`,
    ]
      .filter(Boolean)
      .join("\n");
  }
  return [
    `通过 \`asterion-lab\` MCP 接入并推进研究课题 \`${topic.id}\`（${topic.title}）。`,
    topic.goal ? `研究目标：${topic.goal}` : "",
    topic.datasetVersion ? `固定数据版本：${topic.datasetVersion}` : "",
    topic.holdoutBegin
      ? `留出封存边界：${topic.holdoutBegin}（所有探索任务必须严格早于该日期，仅最终红队审计允许传 allow_holdout=true）。`
      : "",
    `试错预算：已用 ${topic.trialsUsed} / ${topic.trialBudget}（剩余 ${remaining} 次）。`,
    `流程要求：先调用 ledger_get_session 与 ledger_search_graveyard 了解进展并避开历史死路；全程通过 ledger_update_seat 实时上报席位状态；严格按 Thinker → Barrier（lab_barrier_check）→ Builder（lab_run_backtest / lab_run_sweep）→ Red Team（lab_red_team_audit）推进；所有证伪假设必须带 failure_tags 写入墓地并用 ledger_post_event 记录关键结论；结束前将席位更新为 idle。`,
  ]
    .filter(Boolean)
    .join("\n");
}

function cleanLine(text) {
  return String(text || "")
    .replace(ANSI_RE, "")
    .replace(/\r/g, "")
    .trim()
    .slice(0, MAX_LINE_LEN);
}

function updateLastLine(buffer, chunk, onLine) {
  const combined = buffer + chunk.toString("utf8");
  const lines = combined.split("\n");
  const remainder = lines.pop() ?? "";
  for (const raw of lines) {
    const line = cleanLine(raw);
    if (line) onLine(line);
  }
  return remainder.slice(-1024);
}

function serializeRun(entry) {
  return {
    topicId: entry.topicId,
    runnerId: entry.runnerId,
    runnerName: entry.runnerName,
    mode: entry.mode,
    state: entry.state,
    pid: entry.pid,
    startedMs: entry.startedMs,
    finishedMs: entry.finishedMs,
    exitCode: entry.exitCode,
    logPath: entry.logPath,
    lastLine: entry.lastLine,
    error: entry.error,
  };
}

function unlinkQuiet(filePath) {
  if (!filePath) return;
  try {
    fs.unlinkSync(filePath);
  } catch {
    /* Temporary MCP config may already be gone. */
  }
}

function createAiRunnerManager({
  spawnFn = childProcess.spawn,
  env = process.env,
  homeDir = os.homedir(),
  platform = process.platform,
  clipboardWrite = null,
} = {}) {
  const runs = new Map();

  function listRuns() {
    return Array.from(runs.values())
      .map(serializeRun)
      .sort((a, b) => b.startedMs - a.startedMs);
  }

  function state(mcpStatuses = []) {
    return {
      runners: detectRunners({ env, homeDir, platform, mcpStatuses }),
      runs: listRuns(),
    };
  }

  function buildChildEnv() {
    const dirs = searchDirectories(env, homeDir, platform);
    return { ...env, PATH: dirs.join(path.delimiter) };
  }

  async function start({
    topic,
    runnerId = "",
    pythonExecutable = "",
    asterionRoot = "",
    researchDirectory = "",
    logDirectory = "",
    locale = "zh-CN",
    mcpStatuses = [],
  }) {
    const cleanTopic = validateTopic(topic);
    const runners = detectRunners({ env, homeDir, platform, mcpStatuses });
    const runner = pickRunner(runners, runnerId);
    const workDir = String(researchDirectory || "").trim();
    if (!workDir || !path.isAbsolute(workDir)) {
      throw new Error("Research directory is unavailable");
    }
    fs.mkdirSync(workDir, { recursive: true });
    const prompt = buildTopicPrompt(cleanTopic, locale);
    const startedMs = Date.now();
    const childEnv = buildChildEnv();

    if (runner.mode === "ide") {
      if (typeof clipboardWrite === "function") {
        clipboardWrite(prompt);
      }
      const child = spawnFn(runner.executable, ["-r", workDir], {
        cwd: workDir,
        env: childEnv,
        detached: true,
        stdio: "ignore",
        shell: false,
      });
      await new Promise((resolve, reject) => {
        child.once("error", reject);
        child.once("spawn", resolve);
      });
      child.unref?.();
      const entry = {
        topicId: cleanTopic.id,
        runnerId: runner.id,
        runnerName: runner.name,
        mode: "ide",
        state: "opened",
        pid: child.pid || 0,
        startedMs,
        finishedMs: Date.now(),
        exitCode: 0,
        logPath: "",
        lastLine: "",
        error: "",
        child: null,
        mcpConfigPath: "",
        logStream: null,
        killTimer: null,
        stopRequested: false,
      };
      runs.set(cleanTopic.id, entry);
      return serializeRun(entry);
    }

    const existing = runs.get(cleanTopic.id);
    if (existing && existing.state === "running") {
      throw new Error("An AI runner is already active for this topic");
    }
    const spec = mcpClients.buildServerSpec({
      pythonExecutable,
      asterionRoot,
      homeDir,
      platform,
    });
    if (!spec.command) {
      throw new Error("Lab Python runtime is not ready yet");
    }
    const logsDir = String(logDirectory || "").trim();
    if (!logsDir || !path.isAbsolute(logsDir)) {
      throw new Error("Log directory is unavailable");
    }
    fs.mkdirSync(logsDir, { recursive: true, mode: 0o700 });
    const logPath = path.join(logsDir, `ai-${cleanTopic.id}-${startedMs}.log`);
    const logStream = fs.createWriteStream(logPath, { flags: "w", mode: 0o600 });

    let mcpConfigPath = "";
    let args;
    if (runner.id === "claude") {
      mcpConfigPath = path.join(
        logsDir,
        `ai-mcp-${cleanTopic.id}-${process.pid}-${startedMs}.json`,
      );
      fs.writeFileSync(
        mcpConfigPath,
        `${JSON.stringify(
          { mcpServers: { [mcpClients.SERVER_NAME]: { command: spec.command, args: spec.args } } },
          null,
          2,
        )}\n`,
        { encoding: "utf8", mode: 0o600 },
      );
      args = [
        "-p",
        "--restricted",
        "--strict-mcp-config",
        "--mcp-config",
        mcpConfigPath,
        "--allowedTools",
        `mcp__${mcpClients.SERVER_NAME}__*`,
        "--permission-mode",
        "dontAsk",
      ];
    } else if (runner.id === "codex") {
      args = [
        "exec",
        "--skip-git-repo-check",
        "--trust",
        "--color",
        "never",
        "-s",
        "read-only",
        "-C",
        workDir,
        "-c",
        'approval_policy="never"',
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.command=${JSON.stringify(spec.command)}`,
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.args=${JSON.stringify(spec.args)}`,
        "-",
      ];
    } else {
      unlinkQuiet(mcpConfigPath);
      logStream.end();
      throw new Error(`Unsupported headless runner: ${runner.id}`);
    }

    const child = spawnFn(runner.executable, args, {
      cwd: workDir,
      env: childEnv,
      stdio: ["pipe", "pipe", "pipe"],
      shell: false,
    });

    const entry = {
      topicId: cleanTopic.id,
      runnerId: runner.id,
      runnerName: runner.name,
      mode: "headless",
      state: "running",
      pid: child.pid || 0,
      startedMs,
      finishedMs: 0,
      exitCode: null,
      logPath,
      lastLine: "",
      error: "",
      child,
      mcpConfigPath,
      logStream,
      killTimer: null,
      stopRequested: false,
    };
    runs.set(cleanTopic.id, entry);

    let outBuf = "";
    let errBuf = "";
    const finish = (code, err) => {
      if (entry.state !== "running") return;
      if (entry.killTimer) {
        clearTimeout(entry.killTimer);
        entry.killTimer = null;
      }
      const trailingOut = cleanLine(outBuf);
      const trailingErr = cleanLine(errBuf);
      if (trailingOut) entry.lastLine = trailingOut;
      if (trailingErr) entry.lastLine = trailingErr;
      entry.finishedMs = Date.now();
      entry.exitCode = typeof code === "number" ? code : null;
      entry.child = null;
      unlinkQuiet(entry.mcpConfigPath);
      entry.mcpConfigPath = "";
      try {
        entry.logStream?.end();
      } catch {
        /* Ignore log stream close errors on exit. */
      }
      entry.logStream = null;

      if (entry.stopRequested) {
        entry.state = "stopped";
        entry.error = "";
      } else if (err) {
        entry.state = "failed";
        entry.error = err instanceof Error ? err.message : String(err);
      } else if (code === 0) {
        entry.state = "succeeded";
        entry.error = "";
      } else {
        entry.state = "failed";
        entry.error = entry.lastLine || `Exited with code ${code}`;
      }
    };

    child.stdout?.on("data", chunk => {
      logStream.write(chunk);
      outBuf = updateLastLine(outBuf, chunk, line => {
        entry.lastLine = line;
      });
    });
    child.stderr?.on("data", chunk => {
      logStream.write(chunk);
      errBuf = updateLastLine(errBuf, chunk, line => {
        entry.lastLine = line;
      });
    });
    child.once("error", err => finish(null, err));
    child.once("close", code => finish(code, null));

    child.stdin?.on("error", () => {
      /* Child may close stdin early on fast failure; close/error handlers record the outcome. */
    });
    child.stdin?.end(`${prompt}\n`);

    return serializeRun(entry);
  }

  function stop(topicId) {
    const cleanId = String(topicId || "").trim();
    const entry = runs.get(cleanId);
    if (!entry) return null;
    if (entry.state === "running" && entry.child) {
      entry.stopRequested = true;
      const proc = entry.child;
      try {
        proc.kill("SIGTERM");
      } catch {
        /* Child may have already exited. */
      }
      if (!entry.killTimer) {
        entry.killTimer = setTimeout(() => {
          entry.killTimer = null;
          if (entry.state === "running" && entry.child === proc) {
            try {
              proc.kill("SIGKILL");
            } catch {
              /* Ignore if process already exited. */
            }
          }
        }, KILL_GRACE_MS);
        entry.killTimer.unref?.();
      }
    }
    return serializeRun(entry);
  }

  function stopAll() {
    for (const entry of runs.values()) {
      if (entry.killTimer) {
        clearTimeout(entry.killTimer);
        entry.killTimer = null;
      }
      if (entry.state === "running" && entry.child) {
        entry.stopRequested = true;
        try {
          entry.child.kill("SIGTERM");
        } catch {
          /* Ignore already-exited children during shutdown. */
        }
        entry.state = "stopped";
        entry.finishedMs = Date.now();
        entry.child = null;
      }
      unlinkQuiet(entry.mcpConfigPath);
      entry.mcpConfigPath = "";
      try {
        entry.logStream?.end();
      } catch {
        /* Ignore log stream close errors during shutdown. */
      }
      entry.logStream = null;
    }
  }

  return { state, start, stop, stopAll };
}

module.exports = {
  RUNNER_DEFS,
  buildTopicPrompt,
  detectRunners,
  createAiRunnerManager,
};
