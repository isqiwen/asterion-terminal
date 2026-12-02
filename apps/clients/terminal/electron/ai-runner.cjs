"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const mcpClients = require("./mcp-clients.cjs");

const TOPIC_ID_RE = /^[A-Za-z0-9._-]{1,80}$/;
const MODEL_ID_RE = /^[A-Za-z0-9._:/-]{1,120}$/;
const EFFORT_LABELS = {
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "XHigh",
  max: "Max",
  ultra: "Ultra",
};
const EFFORT_RE = /^(minimal|low|medium|high|xhigh|max|ultra)$/;
// Matches CSI and OSC terminal escape sequences so status summaries stay plain text.
const ANSI_RE =
  // eslint-disable-next-line no-control-regex
  /\x1B(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1B]*(?:\x07|\x1B\\)|[@-Z\\-_])/g;
const MAX_LINE_LEN = 240;
const KILL_GRACE_MS = 5000;
const MODEL_CACHE_TTL_MS = 5 * 60 * 1000;
const MODEL_QUERY_TIMEOUT_MS = 12_000;

const RUNNER_DEFS = [
  {
    id: "antigravity",
    name: "Antigravity",
    mcpClientId: "antigravity",
    binaries: ["agy"],
  },
  {
    id: "claude",
    name: "Claude Code",
    mcpClientId: "claude",
    binaries: ["claude"],
  },
  {
    id: "codex",
    name: "Codex",
    mcpClientId: "codex",
    binaries: ["codex"],
  },
];

const CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"];

const CLAUDE_DEFAULT_MODELS = [
  { id: "opus", label: "Claude Opus", efforts: CLAUDE_EFFORTS },
  { id: "sonnet", label: "Claude Sonnet", efforts: CLAUDE_EFFORTS },
  { id: "haiku", label: "Claude Haiku", efforts: [] },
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
  // Desktop launchers often omit ~/.gemini/bin, ~/.local/bin, and Homebrew paths.
  const extras = [
    path.join(homeDir, ".gemini", "bin"),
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

function findExecutable(def, dirs) {
  for (const dir of dirs) {
    for (const bin of def.binaries) {
      const candidate = path.join(dir, bin);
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
    const executable = findExecutable(def, dirs);
    return {
      id: def.id,
      name: def.name,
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
  const available = runners.find(item => item.available);
  if (available) return available;
  throw new Error("No supported external AI CLI is installed");
}

function parseModelSpec(spec) {
  const raw = String(spec || "").trim();
  if (!raw) return { model: "", effort: "" };
  const idx = raw.indexOf("@");
  const model = idx === -1 ? raw : raw.slice(0, idx).trim();
  const effort = idx === -1 ? "" : raw.slice(idx + 1).trim();
  if (model && !MODEL_ID_RE.test(model)) {
    throw new Error("Invalid AI model identifier");
  }
  if (idx !== -1 && (!effort || !EFFORT_RE.test(effort))) {
    throw new Error("Invalid AI reasoning effort");
  }
  return { model, effort };
}

function validateModel(model) {
  const { model: cleanModel, effort } = parseModelSpec(model);
  return effort ? `${cleanModel}@${effort}` : cleanModel;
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
        ? `Sealed holdout_begin: ${topic.holdoutBegin} (only lab_red_team_audit can open this holdout once for the frozen candidate).`
        : "",
      `Trial budget: ${topic.trialsUsed}/${topic.trialBudget} used (${remaining} remaining). Register first_day, development_end, final_day, period and primary_horizon under hypothesis plan before running trials. Include session_id and hypothesis_id on every trial. At zero budget, audit existing evidence.`,
      `Multi-agent workflow: spawn independent subagents (without inheriting parent history) for the four adversarial roles so each works in an isolated context with MCP tools (especially Red Team auditing Builder without confirmation bias). Register and report seats strictly under the four role seats \`thinker\` (role=thinker), \`barrier\` (role=barrier), \`builder\` (role=builder), and \`redteam\` (role=red_team) via ledger_update_seat — do not register a generic coordinator seat like agent-lead.`,
      `Pipelined concurrency: run the four stages as an overlapping pipeline rather than a strictly serial relay whenever remaining budget allows — while builder builds and backtests a hypothesis that passed Barrier, run thinker in parallel to draft the next wave from freshly recorded Graveyard failure_tags and barrier to screen new factors; finish development, select a single frozen run and its matching slippage stress sweep, then open the final holdout.`,
      `Steps: (1) on your very first turn before waiting for subagents to boot, mark the active role seat(s) (e.g. thinker) working via ledger_update_seat in parallel with spawning the subagents so progress appears immediately, then thinker calls ledger_get_session & ledger_search_graveyard and proposes hypotheses via ledger_upsert_hypothesis; (2) barrier evaluates factors and runs lab_barrier_check; (3) builder writes strategy code via lab_save_source and runs lab_run_backtest / lab_run_sweep; (4) redteam adversarially audits with lab_red_team_audit, sending failures to Graveyard with failure_tags. Keep ledger_post_event concise without setting accepted=true on ordinary progress notes. Mark all seats idle before finishing.`,
    ]
      .filter(Boolean)
      .join("\n");
  }
  return [
    `通过 \`asterion-lab\` MCP 接入并推进研究课题 \`${topic.id}\`（${topic.title}）。`,
    topic.goal ? `研究目标：${topic.goal}` : "",
    topic.datasetVersion ? `固定数据版本：${topic.datasetVersion}` : "",
    topic.holdoutBegin
      ? `留出封存边界：${topic.holdoutBegin}（由 lab_red_team_audit 为选定的冻结候选开封一次）。`
      : "",
    `试错预算：已用 ${topic.trialsUsed} / ${topic.trialBudget}（剩余 ${remaining} 次）。先在假设的 plan 登记 first_day、development_end、final_day、period 与 primary_horizon，每次试验使用 session_id 与 hypothesis_id。预算用尽后审计已有结果。`,
    `多代理协作要求：请为四个对抗角色分别拉起不继承父历史的独立子代理（均携带 MCP 工具权限）协同推进，尤其确保红队在独立上下文中审查构建结果、避免确认偏误。请严格使用四个角色席位名上报 ledger_update_seat：\`thinker\`（role=thinker）、\`barrier\`（role=barrier）、\`builder\`（role=builder）、\`redteam\`（role=red_team），不要注册 \`agent-lead\` 这类通用总控席位。`,
    `流水线并发要求：在剩余预算允许时保持多席位流水线并发，不要退化成单棒串行等待——例如 builder 正在写策略跑回测时，同步让 thinker 吸收刚进墓地的死因起草下一批假设、让 barrier 并行筛查；结束探索后选定一个开发回测及同配置滑点压力扫描，再交红队开封。`,
    `执行流程：（1）首轮响应立即由主控调用 ledger_update_seat 将即将派发的角色席位（如 thinker）标为 working，并同步拉起子代理接管执行（不要干等子代理冷启动完才首次上报）；随后由 thinker 调用 ledger_get_session 与 ledger_search_graveyard 避开历史死路并通过 ledger_upsert_hypothesis 提案；（2）barrier 做因子评价并执行 lab_barrier_check 前置拦截；（3）builder 用 lab_save_source 写策略并运行 lab_run_backtest / lab_run_sweep；（4）redteam 用 lab_red_team_audit 做对抗审查，证伪假设带 failure_tags 写入墓地。普通进度说明调用 ledger_post_event 时勿传 accepted=true（仅门禁通过/驳回才标 accepted）。结束前将全部席位更新为 idle。`,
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

function parseAgyModelsOutput(stdout) {
  const out = [];
  const seen = new Set();
  for (const rawLine of String(stdout || "").split("\n")) {
    const lastFrame = rawLine.split("\r").pop() || "";
    const cleaned = lastFrame.replace(ANSI_RE, "").trim();
    const match = cleaned.match(/^([A-Za-z0-9._:/-]+)(?:\t|\s{2,})(.+)$/);
    if (!match) continue;
    const id = match[1].trim();
    const label = match[2].trim();
    if (!MODEL_ID_RE.test(id) || seen.has(id)) continue;
    seen.add(id);
    out.push({ id, label });
  }
  return out;
}

function formatClaudeModelName(id) {
  const match = id.match(/^claude-(fable|opus|sonnet|haiku)-(\d+)(?:-(\d+))?(?:-\d{8})?$/i);
  if (!match) return id;
  const family = match[1][0].toUpperCase() + match[1].slice(1).toLowerCase();
  return match[3] ? `Claude ${family} ${match[2]}.${match[3]}` : `Claude ${family} ${match[2]}`;
}

function claudeEffortsFor(id) {
  return /haiku/i.test(id) ? [] : CLAUDE_EFFORTS;
}

function readClaudeModels(homeDir) {
  const out = [];
  const seen = new Set();
  const seenSlugs = new Set();
  const addModel = (id, label, efforts) => {
    const slug = String(id || "").trim();
    if (!slug || !MODEL_ID_RE.test(slug) || seenSlugs.has(slug)) return;
    seenSlugs.add(slug);
    const name = String(label || formatClaudeModelName(slug)).trim();
    if (efforts.length > 0) {
      for (const effort of efforts) {
        const spec = `${slug}@${effort}`;
        if (seen.has(spec)) continue;
        seen.add(spec);
        out.push({ id: spec, label: `${name} (${EFFORT_LABELS[effort]})` });
      }
    } else if (!seen.has(slug)) {
      seen.add(slug);
      out.push({ id: slug, label: name });
    }
  };
  try {
    const settingsPath = path.join(homeDir, ".claude", "settings.json");
    if (fs.existsSync(settingsPath)) {
      const parsed = JSON.parse(fs.readFileSync(settingsPath, "utf8"));
      if (typeof parsed?.model === "string") {
        addModel(parsed.model, "", claudeEffortsFor(parsed.model));
      }
      if (parsed?.modelSettings && typeof parsed.modelSettings === "object") {
        for (const key of Object.keys(parsed.modelSettings)) {
          addModel(key, "", claudeEffortsFor(key));
        }
      }
    }
  } catch {
    /* Fall back to standard Claude aliases if settings.json is unreadable. */
  }
  for (const item of CLAUDE_DEFAULT_MODELS) addModel(item.id, item.label, item.efforts);
  return out;
}

function readCodexModels(homeDir) {
  const out = [];
  const seen = new Set();
  const seenSlugs = new Set();
  const add = (id, label) => {
    const clean = String(id || "").trim();
    if (!clean || seen.has(clean)) return;
    const { model, effort } = parseModelSpec(clean);
    if (!model || !MODEL_ID_RE.test(model)) return;
    if (effort && !EFFORT_RE.test(effort)) return;
    seen.add(clean);
    seenSlugs.add(model);
    out.push({ id: clean, label: label || clean });
  };
  try {
    const cachePath = path.join(homeDir, ".codex", "models_cache.json");
    if (fs.existsSync(cachePath)) {
      const parsed = JSON.parse(fs.readFileSync(cachePath, "utf8"));
      if (Array.isArray(parsed?.models)) {
        for (const item of parsed.models) {
          if (!item || typeof item !== "object" || item.visibility === "hide") continue;
          const slug = String(item.slug || "").trim();
          const name = String(item.display_name || slug).trim();
          if (!slug || !MODEL_ID_RE.test(slug)) continue;
          const efforts = Array.isArray(item.supported_reasoning_levels)
            ? item.supported_reasoning_levels
                .map(level => String(level?.effort || "").trim())
                .filter(effort => EFFORT_RE.test(effort))
            : [];
          if (efforts.length > 0) {
            for (const effort of efforts) {
              add(`${slug}@${effort}`, `${name} (${EFFORT_LABELS[effort]})`);
            }
          } else {
            add(slug, name);
          }
        }
      }
    }
  } catch {
    /* Ignore unreadable codex models cache. */
  }
  try {
    const configPath = path.join(homeDir, ".codex", "config.toml");
    if (fs.existsSync(configPath)) {
      const raw = fs.readFileSync(configPath, "utf8");
      const m = raw.match(/^\s*model\s*=\s*"([^"]+)"/m);
      if (m && !seenSlugs.has(m[1].trim())) add(m[1], m[1]);
    }
  } catch {
    /* Ignore unreadable codex config. */
  }
  return out;
}

function serializeRun(entry) {
  return {
    topicId: entry.topicId,
    runnerId: entry.runnerId,
    runnerName: entry.runnerName,
    model: entry.model,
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

function createAiRunnerManager({
  spawnFn = childProcess.spawn,
  execFileFn = childProcess.execFile,
  env = process.env,
  homeDir = os.homedir(),
  platform = process.platform,
} = {}) {
  const runs = new Map();
  const modelCache = new Map();
  const inflightModels = new Map();
  const modelProcs = new Set();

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

  async function listModels(runnerId, { force = false } = {}) {
    const cleanId = String(runnerId || "").trim();
    const runners = detectRunners({ env, homeDir, platform });
    const runner = runners.find(item => item.id === cleanId);
    if (!runner || !runner.available) return [];

    const cached = modelCache.get(cleanId);
    if (!force && cached && Date.now() - cached.fetchedMs < MODEL_CACHE_TTL_MS) {
      return cached.models;
    }
    if (!force && inflightModels.has(cleanId)) {
      return inflightModels.get(cleanId);
    }

    const fetchModels = async () => {
      let models = [];
      if (cleanId === "antigravity") {
        models = await new Promise(resolve => {
          const proc = execFileFn(
            runner.executable,
            ["models"],
            {
              env: buildChildEnv(),
              timeout: MODEL_QUERY_TIMEOUT_MS,
              maxBuffer: 2 * 1024 * 1024,
            },
            (error, stdout) => {
              if (proc) modelProcs.delete(proc);
              if (error) {
                resolve(cached?.models ?? []);
                return;
              }
              resolve(parseAgyModelsOutput(stdout));
            },
          );
          if (proc) modelProcs.add(proc);
        });
      } else if (cleanId === "claude") {
        models = readClaudeModels(homeDir);
      } else if (cleanId === "codex") {
        models = readCodexModels(homeDir);
      }
      if (models.length > 0 || cleanId !== "antigravity") {
        modelCache.set(cleanId, { models, fetchedMs: Date.now() });
      }
      return models;
    };

    const pending = fetchModels().finally(() => {
      if (inflightModels.get(cleanId) === pending) inflightModels.delete(cleanId);
    });
    inflightModels.set(cleanId, pending);
    return pending;
  }

  async function start({
    topic,
    runnerId = "",
    model = "",
    pythonExecutable = "",
    asterionRoot = "",
    researchDirectory = "",
    logDirectory = "",
    locale = "zh-CN",
    mcpStatuses = [],
  }) {
    const cleanTopic = validateTopic(topic);
    const cleanModel = validateModel(model);
    const runners = detectRunners({ env, homeDir, platform, mcpStatuses });
    const runner = pickRunner(runners, runnerId);

    const existing = runs.get(cleanTopic.id);
    if (existing && existing.state === "running") {
      throw new Error("An AI runner is already active for this topic");
    }

    const workDir = String(researchDirectory || "").trim();
    if (!workDir || !path.isAbsolute(workDir)) {
      throw new Error("Research directory is unavailable");
    }
    fs.mkdirSync(workDir, { recursive: true });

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

    const prompt = buildTopicPrompt(cleanTopic, locale);
    const startedMs = Date.now();
    const childEnv = { ...buildChildEnv(), ASTERION_RESEARCH_SESSION: cleanTopic.id };
    const logPath = path.join(logsDir, `ai-${cleanTopic.id}-${startedMs}.log`);
    const logStream = fs.createWriteStream(logPath, { flags: "w", mode: 0o600 });

    let args;
    let sendPromptOnStdin = true;

    if (runner.id === "antigravity") {
      // agy reads ~/.gemini/config/mcp_config.json; ensure asterion-lab matches the active Lab runtime.
      if (!runner.mcpConfigured) {
        mcpClients.configureClient("antigravity", "install", {
          pythonExecutable,
          asterionRoot,
          homeDir,
          platform,
        });
      }
      const settingsJson = JSON.stringify({
        permissions: {
          allow: [`mcp(${mcpClients.SERVER_NAME}/*)`],
          deny: ["command(*)", "read_url(*)", "execute_url(*)", "download_url(*)"],
        },
      });
      args = [
        "-p",
        prompt,
        "--sandbox",
        "--disable-slash-commands",
        "--settings",
        settingsJson,
        ...(cleanModel ? ["--model", cleanModel] : []),
      ];
      sendPromptOnStdin = false;
    } else if (runner.id === "claude") {
      const { model: claudeModel, effort: claudeEffort } = parseModelSpec(cleanModel);
      const mcpConfigJson = JSON.stringify({
        mcpServers: {
          [mcpClients.SERVER_NAME]: {
            command: spec.command,
            args: [...spec.args, "--session", cleanTopic.id],
          },
        },
      });
      args = [
        "-p",
        "--restricted",
        "--strict-mcp-config",
        "--mcp-config",
        mcpConfigJson,
        "--allowedTools",
        `mcp__${mcpClients.SERVER_NAME}__*,Agent`,
        "--permission-mode",
        "dontAsk",
        ...(claudeModel ? ["--model", claudeModel] : []),
        ...(claudeEffort ? ["--effort", claudeEffort] : []),
      ];
    } else if (runner.id === "codex") {
      const { model: codexModel, effort: codexEffort } = parseModelSpec(cleanModel);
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
        "agents.max_threads=4",
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.command=${JSON.stringify(spec.command)}`,
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.args=${JSON.stringify([...spec.args, "--session", cleanTopic.id])}`,
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.required=true`,
        "-c",
        `mcp_servers.${mcpClients.SERVER_NAME}.default_tools_approval_mode="approve"`,
        ...(codexModel ? ["-m", codexModel] : []),
        ...(codexEffort ? ["-c", `model_reasoning_effort=${JSON.stringify(codexEffort)}`] : []),
        "-",
      ];
    } else {
      logStream.end();
      throw new Error(`Unsupported AI runner: ${runner.id}`);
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
      model: cleanModel,
      state: "running",
      pid: child.pid || 0,
      startedMs,
      finishedMs: 0,
      exitCode: null,
      logPath,
      lastLine: "",
      error: "",
      child,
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
    if (sendPromptOnStdin) {
      child.stdin?.end(`${prompt}\n`);
    } else {
      child.stdin?.end();
    }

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

  function logPathFor(topicId) {
    const entry = runs.get(String(topicId || "").trim());
    return entry?.logPath || "";
  }

  function stopAll() {
    for (const proc of modelProcs) {
      try {
        proc.kill("SIGTERM");
      } catch {
        /* Ignore already-exited model query children during shutdown. */
      }
    }
    modelProcs.clear();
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
      try {
        entry.logStream?.end();
      } catch {
        /* Ignore log stream close errors during shutdown. */
      }
      entry.logStream = null;
    }
  }

  return { state, listModels, start, stop, logPathFor, stopAll };
}

module.exports = {
  RUNNER_DEFS,
  buildTopicPrompt,
  detectRunners,
  parseAgyModelsOutput,
  createAiRunnerManager,
};
