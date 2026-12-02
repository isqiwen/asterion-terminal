import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { afterEach, expect, test, vi } from "vitest";

const require = createRequire(import.meta.url);
const aiRunner = require("../../electron/ai-runner.cjs") as {
  detectRunners: (opts: {
    env: Record<string, string>;
    homeDir: string;
    platform?: string;
    mcpStatuses?: Array<{ id: string; state: string }>;
  }) => Array<{
    id: string;
    name: string;
    available: boolean;
    mcpConfigured: boolean;
    executable: string;
  }>;
  parseAgyModelsOutput: (stdout: string) => Array<{ id: string; label: string }>;
  createAiRunnerManager: (opts: {
    spawnFn?: typeof spawn;
    env: Record<string, string>;
    homeDir: string;
    platform?: string;
  }) => {
    state: (mcpStatuses?: Array<{ id: string; state: string }>) => {
      runners: Array<{ id: string; available: boolean; mcpConfigured: boolean }>;
      runs: Array<{
        topicId: string;
        runnerId: string;
        model: string;
        state: string;
        exitCode: number | null;
        logPath: string;
        lastLine: string;
        error: string;
      }>;
    };
    listModels: (
      runnerId: string,
      opts?: { force?: boolean },
    ) => Promise<Array<{ id: string; label: string }>>;
    start: (opts: {
      topic: {
        id: string;
        title: string;
        goal: string;
        datasetVersion: string;
        holdoutBegin: string;
        trialBudget: number;
        trialsUsed: number;
      };
      runnerId?: string;
      model?: string;
      pythonExecutable: string;
      asterionRoot: string;
      researchDirectory: string;
      logDirectory: string;
      locale?: string;
    }) => Promise<{
      topicId: string;
      runnerId: string;
      model: string;
      state: string;
      logPath: string;
      lastLine: string;
    }>;
    stop: (topicId: string) => Promise<{ state: string } | null>;
    logPathFor: (topicId: string) => string;
    stopAll: () => Promise<unknown>;
  };
};

const dirs: string[] = [];

afterEach(() => {
  while (dirs.length) {
    fs.rmSync(dirs.pop()!, { recursive: true, force: true });
  }
});

function writeExecutable(dir: string, name: string, script: string): string {
  fs.mkdirSync(dir, { recursive: true });
  const full = path.join(dir, name);
  fs.writeFileSync(full, script, { encoding: "utf8", mode: 0o755 });
  return full;
}

async function waitForCondition(check: () => boolean, timeoutMs = 4000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (check()) return;
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  throw new Error("Timed out waiting for AI runner state");
}

test("discovers Antigravity, Claude, and Codex CLIs, lists models, and passes scoped MCP + --model flags", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "asterion-ai-runner-"));
  dirs.push(root);
  const binDir = path.join(root, "bin");
  const geminiBinDir = path.join(root, ".gemini", "bin");
  const researchDir = path.join(root, "research");
  const logDir = path.join(root, "logs");
  const recordFile = path.join(root, "records.jsonl");

  // Seed Claude settings and Codex models cache
  fs.mkdirSync(path.join(root, ".claude"), { recursive: true });
  fs.writeFileSync(
    path.join(root, ".claude", "settings.json"),
    JSON.stringify({ modelSettings: { "claude-opus-5-5": { effortLevel: "high" } } }),
  );
  fs.mkdirSync(path.join(root, ".codex"), { recursive: true });
  fs.writeFileSync(
    path.join(root, ".codex", "config.toml"),
    'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n',
  );
  fs.writeFileSync(
    path.join(root, ".codex", "models_cache.json"),
    JSON.stringify({
      models: [
        {
          slug: "gpt-6.2-sol",
          display_name: "GPT-6.2-Sol",
          visibility: "list",
          default_reasoning_level: "low",
          supported_reasoning_levels: [{ effort: "low" }, { effort: "medium" }, { effort: "high" }],
        },
        { slug: "hidden-model", display_name: "Hidden", visibility: "hide" },
      ],
    }),
  );

  // Fake Antigravity CLI (installed in ~/.gemini/bin/agy, not on PATH)
  writeExecutable(
    geminiBinDir,
    "agy",
    `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
if (args[0] === "models") {
  process.stdout.write("gemini-4-neon-high\\tGemini 4 Neon (High)\\nclaude-opus-5-5-high\\tClaude Opus 5.5 (High)\\n");
  process.exit(0);
}
const settingsIdx = args.indexOf("--settings");
const settingsJson = settingsIdx >= 0 ? JSON.parse(args[settingsIdx + 1]) : null;
fs.appendFileSync(${JSON.stringify(recordFile)}, JSON.stringify({ tool: "agy", args, settingsJson }) + "\\n");
console.log("agy-connected-to-asterion-lab");
`,
  );

  // Fake Claude CLI
  writeExecutable(
    binDir,
    "claude",
    `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
const mcpIdx = args.indexOf("--mcp-config");
const mcpJson = mcpIdx >= 0 ? JSON.parse(args[mcpIdx + 1]) : null;
let prompt = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", c => { prompt += c; });
process.stdin.on("end", () => {
  fs.appendFileSync(${JSON.stringify(recordFile)}, JSON.stringify({ tool: "claude", args, mcpJson, prompt }) + "\\n");
  console.log("\\u001b[32mthinker-1 connected to asterion-lab\\u001b[0m");
});
`,
  );

  // Fake Codex CLI: stays alive until SIGTERM
  writeExecutable(
    binDir,
    "codex",
    `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
let prompt = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", c => { prompt += c; });
process.stdin.on("end", () => {
  fs.appendFileSync(${JSON.stringify(recordFile)}, JSON.stringify({ tool: "codex", args, prompt }) + "\\n");
  console.log("codex-started");
});
process.on("SIGTERM", () => process.exit(0));
setInterval(() => {}, 1000);
`,
  );

  const env = { PATH: binDir };
  const pythonEnv = { ...process.env, PYTHONPATH: path.resolve("apps/services/lab") };
  execFileSync(
    "python3",
    [
      "-c",
      [
        "from asterion_lab.ledger import ResearchLedger",
        "import sys",
        "ledger = ResearchLedger(sys.argv[1])",
        "for i in (1, 2, 3):",
        "    session = ledger.create_session(title='test', dataset_version='abc', session_id=f'rs-test-{i}')",
        "    ledger.update_seat(session_id=session['id'], seat='builder', role='builder', state='working')",
      ].join("\n"),
      path.join(root, "data/lab/data"),
    ],
    { env: pythonEnv },
  );
  const manager = aiRunner.createAiRunnerManager({
    env,
    homeDir: root,
    platform: "linux",
    spawnFn: ((_executable, args, options) =>
      spawn(
        "python3",
        (args ?? []).filter(arg => arg !== "-I"),
        {
          ...options,
          env: { ...options?.env, ...pythonEnv },
        },
      )) as typeof spawn,
  });

  // Detects ~/.gemini/bin/agy even when not in PATH
  const detected = aiRunner.detectRunners({
    env,
    homeDir: root,
    platform: "linux",
    mcpStatuses: [{ id: "antigravity", state: "configured" }],
  });
  expect(detected.map(r => [r.id, r.available, r.mcpConfigured])).toEqual([
    ["antigravity", true, true],
    ["claude", true, false],
    ["codex", true, false],
  ]);

  // Parses both tab-delimited and padded agy models output
  expect(
    aiRunner.parseAgyModelsOutput(
      "\r⠋ Fetching...\ngemini-4-neon-high\tGemini 4 Neon (High)\nclaude-opus-5-5-high   Claude Opus 5.5 (High)\n",
    ),
  ).toEqual([
    { id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" },
    { id: "claude-opus-5-5-high", label: "Claude Opus 5.5 (High)" },
  ]);

  // Dynamic model discovery across all 3 CLIs (concurrent agy calls coalesce)
  const [agyFirst, agySecond] = await Promise.all([
    manager.listModels("antigravity"),
    manager.listModels("antigravity"),
  ]);
  expect(agyFirst).toEqual([
    { id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" },
    { id: "claude-opus-5-5-high", label: "Claude Opus 5.5 (High)" },
  ]);
  expect(agySecond).toEqual(agyFirst);
  const claudeModels = await manager.listModels("claude");
  expect(claudeModels).toContainEqual({
    id: "claude-opus-5-5@xhigh",
    label: "Claude Opus 5.5 (XHigh)",
  });
  expect(claudeModels).toContainEqual({ id: "opus@high", label: "Claude Opus (High)" });
  expect(claudeModels).toContainEqual({ id: "sonnet@medium", label: "Claude Sonnet (Medium)" });
  expect(claudeModels).toContainEqual({ id: "haiku", label: "Claude Haiku" });
  expect(claudeModels.some(m => m.id === "claude-opus-5-5")).toBe(false);
  expect(claudeModels.some(m => m.id === "opus")).toBe(false);
  expect(await manager.listModels("codex")).toEqual([
    { id: "gpt-6.2-sol@low", label: "GPT-6.2-Sol (Low)" },
    { id: "gpt-6.2-sol@medium", label: "GPT-6.2-Sol (Medium)" },
    { id: "gpt-6.2-sol@high", label: "GPT-6.2-Sol (High)" },
  ]);

  const topic = {
    id: "rs-test-1",
    title: "黑色系展期动量",
    goal: "探索期限结构",
    datasetVersion: "abc123456789",
    holdoutBegin: "2026-01-20",
    trialBudget: 40,
    trialsUsed: 2,
  };

  // 1. Antigravity CLI run: auto-configures ~/.gemini/config/mcp_config.json, scoped permissions + --model
  const agyRun = await manager.start({
    topic,
    runnerId: "antigravity",
    model: "gemini-4-neon-high",
    pythonExecutable: "/opt/asterion/python3",
    asterionRoot: path.join(root, "data"),
    researchDirectory: researchDir,
    logDirectory: logDir,
    locale: "zh-CN",
  });
  expect(agyRun.state).toBe("running");
  expect(agyRun.model).toBe("gemini-4-neon-high");

  await waitForCondition(
    () => manager.state().runs.find(r => r.topicId === "rs-test-1")?.state === "succeeded",
  );
  expect(fs.existsSync(path.join(root, ".gemini", "config", "mcp_config.json"))).toBe(true);

  // 2. Claude Code headless run with --model and --effort
  const claudeTopic = { ...topic, id: "rs-test-2" };
  await manager.start({
    topic: claudeTopic,
    runnerId: "claude",
    model: "claude-opus-5-5@xhigh",
    pythonExecutable: "/opt/asterion/python3",
    asterionRoot: path.join(root, "data"),
    researchDirectory: researchDir,
    logDirectory: logDir,
    locale: "zh-CN",
  });
  await waitForCondition(
    () => manager.state().runs.find(r => r.topicId === "rs-test-2")?.state === "succeeded",
  );
  const doneClaude = manager.state().runs.find(r => r.topicId === "rs-test-2")!;
  expect(doneClaude.lastLine).toBe("thinker-1 connected to asterion-lab");

  // 3. Codex headless run with -m + reasoning effort + duplicate guard + stop()
  const codexTopic = { ...topic, id: "rs-test-3" };
  await manager.start({
    topic: codexTopic,
    runnerId: "codex",
    model: "gpt-6.2-sol@high",
    pythonExecutable: "/opt/asterion/python3",
    asterionRoot: path.join(root, "data"),
    researchDirectory: researchDir,
    logDirectory: logDir,
    locale: "en-US",
  });
  await expect(
    manager.start({
      topic: codexTopic,
      runnerId: "codex",
      pythonExecutable: "/opt/asterion/python3",
      asterionRoot: path.join(root, "data"),
      researchDirectory: researchDir,
      logDirectory: logDir,
    }),
  ).rejects.toThrow("already active");

  await waitForCondition(
    () => manager.state().runs.find(r => r.topicId === "rs-test-3")?.lastLine === "codex-started",
  );
  expect((await manager.stop("rs-test-3"))?.state).toBe("stopped");
  const recorded = execFileSync(
    "python3",
    [
      "-c",
      [
        "from asterion_lab.ledger import ResearchLedger",
        "import sys",
        "db = ResearchLedger(sys.argv[1]).db",
        "print(db.execute('select count(*) from seats where state != ?',(\"idle\",)).fetchone()[0])",
        'print(db.execute(\'select summary from events where session_id = ? and kind = ?\',("rs-test-3","hub")).fetchone()[0])',
      ].join("\n"),
      path.join(root, "data/lab/data"),
    ],
    { env: pythonEnv, encoding: "utf8" },
  );
  expect(recorded.trim()).toBe("0\nCodex stopped");

  // Verify exact inline CLI flags, zero stray JSON files in logDir, and logPathFor lookup
  const records = fs
    .readFileSync(recordFile, "utf8")
    .trim()
    .split("\n")
    .map(line => JSON.parse(line));

  const agyRec = records.find(r => r.tool === "agy");
  expect(agyRec.args).toContain("--sandbox");
  expect(agyRec.args).toContain("--disable-slash-commands");
  expect(agyRec.args).not.toContain("--mode");
  expect(agyRec.args).toContain("--model");
  expect(agyRec.args).toContain("gemini-4-neon-high");
  expect(agyRec.settingsJson.permissions.allow).toEqual(["mcp(asterion-lab/*)"]);
  expect(agyRec.settingsJson.permissions.deny).toContain("command(*)");

  const claudeRec = records.find(r => r.tool === "claude");
  expect(claudeRec.args).toContain("--restricted");
  expect(claudeRec.args).toContain("--strict-mcp-config");
  expect(claudeRec.args).toContain("mcp__asterion-lab__*,Agent");
  expect(claudeRec.args).toContain("--model");
  expect(claudeRec.args).toContain("claude-opus-5-5");
  expect(claudeRec.args).toContain("--effort");
  expect(claudeRec.args).toContain("xhigh");
  expect(claudeRec.prompt).toContain("thinker");
  expect(claudeRec.prompt).toContain("redteam");
  expect(claudeRec.mcpJson.mcpServers["asterion-lab"]).toEqual({
    command: "/opt/asterion/python3",
    args: [
      "-I",
      "-B",
      "-m",
      "asterion_lab.mcp",
      "--root",
      path.join(root, "data"),
      "--session",
      "rs-test-2",
    ],
  });

  // Only .log files are written into logDirectory (no temp .json files)
  const logFiles = fs.readdirSync(logDir);
  expect(logFiles.length).toBe(3);
  expect(logFiles.every(name => name.endsWith(".log"))).toBe(true);
  expect(manager.logPathFor("rs-test-1")).toBe(agyRun.logPath);

  const codexRec = records.find(r => r.tool === "codex");
  expect(codexRec.args).toContain("exec");
  expect(codexRec.args).toContain("--trust");
  expect(codexRec.args).toContain("read-only");
  expect(codexRec.args).toContain("agents.max_threads=4");
  expect(codexRec.args).toContain("-m");
  expect(codexRec.args).toContain("gpt-6.2-sol");
  expect(codexRec.args).toContain('model_reasoning_effort="high"');
  expect(codexRec.args).toContain('mcp_servers.asterion-lab.command="/opt/asterion/python3"');
  expect(codexRec.args).toContain("mcp_servers.asterion-lab.required=true");
  expect(codexRec.args).toContain('mcp_servers.asterion-lab.default_tools_approval_mode="approve"');

  // Rejects invalid model characters and invalid reasoning efforts
  await expect(
    manager.start({
      topic: { ...topic, id: "rs-test-bad" },
      runnerId: "claude",
      model: "opus; rm -rf /",
      pythonExecutable: "/opt/asterion/python3",
      asterionRoot: path.join(root, "data"),
      researchDirectory: researchDir,
      logDirectory: logDir,
    }),
  ).rejects.toThrow("Invalid AI model");
  await expect(
    manager.start({
      topic: { ...topic, id: "rs-test-bad-effort" },
      runnerId: "codex",
      model: "gpt-6.2-sol@bogus",
      pythonExecutable: "/opt/asterion/python3",
      asterionRoot: path.join(root, "data"),
      researchDirectory: researchDir,
      logDirectory: logDir,
    }),
  ).rejects.toThrow("Invalid AI reasoning effort");

  await manager.stopAll();
  vi.restoreAllMocks();
});
