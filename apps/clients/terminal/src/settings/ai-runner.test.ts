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
    mode: "headless" | "ide";
    available: boolean;
    mcpConfigured: boolean;
    executable: string;
  }>;
  createAiRunnerManager: (opts: {
    env: Record<string, string>;
    homeDir: string;
    platform?: string;
    clipboardWrite?: (text: string) => void;
  }) => {
    state: (mcpStatuses?: Array<{ id: string; state: string }>) => {
      runners: Array<{ id: string; available: boolean; mode: string; mcpConfigured: boolean }>;
      runs: Array<{
        topicId: string;
        runnerId: string;
        state: string;
        exitCode: number | null;
        logPath: string;
        lastLine: string;
        error: string;
      }>;
    };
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
      pythonExecutable: string;
      asterionRoot: string;
      researchDirectory: string;
      logDirectory: string;
      locale?: string;
    }) => Promise<{
      topicId: string;
      runnerId: string;
      state: string;
      logPath: string;
      lastLine: string;
    }>;
    stop: (topicId: string) => { state: string } | null;
    stopAll: () => void;
  };
};

const dirs: string[] = [];

afterEach(() => {
  while (dirs.length) {
    fs.rmSync(dirs.pop()!, { recursive: true, force: true });
  }
});

function writeExecutable(dir: string, name: string, script: string): string {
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

test("detects installed launchers and runs Claude restricted MCP-only, Codex stoppable, and Antigravity IDE open+copy", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "asterion-ai-runner-"));
  dirs.push(root);
  const binDir = path.join(root, "bin");
  const researchDir = path.join(root, "research");
  const logDir = path.join(root, "logs");
  const recordFile = path.join(root, "records.jsonl");
  fs.mkdirSync(binDir, { recursive: true });

  // Fake Claude CLI: verifies --mcp-config exists while running, echoes args & stdin to recordFile
  writeExecutable(
    binDir,
    "claude",
    `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
const mcpIdx = args.indexOf("--mcp-config");
const mcpPath = mcpIdx >= 0 ? args[mcpIdx + 1] : "";
const mcpJson = mcpPath ? JSON.parse(fs.readFileSync(mcpPath, "utf8")) : null;
let prompt = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", c => { prompt += c; });
process.stdin.on("end", () => {
  fs.appendFileSync(${JSON.stringify(recordFile)}, JSON.stringify({ tool: "claude", args, mcpPath, mcpJson, prompt }) + "\\n");
  console.log("\\u001b[32mthinker-1 connected to asterion-lab\\u001b[0m");
});
`,
  );

  // Fake Codex CLI: stays alive until SIGTERM so stop() can terminate it cleanly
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

  // Fake Antigravity IDE binary: records opened folder
  writeExecutable(
    binDir,
    "antigravity-ide",
    `#!${process.execPath}
const fs = require("node:fs");
fs.appendFileSync(${JSON.stringify(recordFile)}, JSON.stringify({ tool: "ide", args: process.argv.slice(2) }) + "\\n");
`,
  );

  const env = { PATH: binDir };
  const clipboardWrite = vi.fn();
  const manager = aiRunner.createAiRunnerManager({
    env,
    homeDir: root,
    platform: "linux",
    clipboardWrite,
  });

  const detected = aiRunner.detectRunners({
    env,
    homeDir: root,
    platform: "linux",
    mcpStatuses: [{ id: "antigravity", state: "configured" }],
  });
  expect(detected.map(r => [r.id, r.available, r.mode, r.mcpConfigured])).toEqual([
    ["claude", true, "headless", false],
    ["codex", true, "headless", false],
    ["antigravity-ide", true, "ide", true],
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

  // 1. Claude Code headless run: restricted MCP-only, ephemeral MCP file cleaned on exit
  const claudeRun = await manager.start({
    topic,
    runnerId: "claude",
    pythonExecutable: "/opt/asterion/python3",
    asterionRoot: path.join(root, "data"),
    researchDirectory: researchDir,
    logDirectory: logDir,
    locale: "zh-CN",
  });
  expect(claudeRun.state).toBe("running");

  await waitForCondition(() => manager.state().runs[0]?.state === "succeeded");
  const doneClaude = manager.state().runs.find(r => r.topicId === topic.id)!;
  expect(doneClaude.lastLine).toBe("thinker-1 connected to asterion-lab");
  expect(fs.readFileSync(doneClaude.logPath, "utf8")).toContain(
    "thinker-1 connected to asterion-lab",
  );

  const records1 = fs
    .readFileSync(recordFile, "utf8")
    .trim()
    .split("\n")
    .map(line => JSON.parse(line));
  expect(records1[0].tool).toBe("claude");
  expect(records1[0].args).toContain("--restricted");
  expect(records1[0].args).toContain("--strict-mcp-config");
  expect(records1[0].args).toContain("mcp__asterion-lab__*");
  expect(records1[0].args).toContain("dontAsk");
  expect(records1[0].mcpJson.mcpServers["asterion-lab"]).toEqual({
    command: "/opt/asterion/python3",
    args: ["-I", "-B", "-m", "asterion_lab.mcp", "--root", path.join(root, "data")],
  });
  expect(records1[0].prompt).toContain("rs-test-1");
  expect(records1[0].prompt).toContain("2026-01-20");
  // Ephemeral MCP config JSON is deleted after process exit
  expect(fs.existsSync(records1[0].mcpPath)).toBe(false);

  // 2. Codex headless run + duplicate guard + stop()
  const codexTopic = { ...topic, id: "rs-test-2" };
  await manager.start({
    topic: codexTopic,
    runnerId: "codex",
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
    () => manager.state().runs.find(r => r.topicId === "rs-test-2")?.lastLine === "codex-started",
  );
  manager.stop("rs-test-2");
  await waitForCondition(
    () => manager.state().runs.find(r => r.topicId === "rs-test-2")?.state === "stopped",
  );

  // 3. Antigravity IDE open + copy topic brief
  const ideTopic = { ...topic, id: "rs-test-3" };
  const ideRun = await manager.start({
    topic: ideTopic,
    runnerId: "antigravity-ide",
    pythonExecutable: "/opt/asterion/python3",
    asterionRoot: path.join(root, "data"),
    researchDirectory: researchDir,
    logDirectory: logDir,
    locale: "zh-CN",
  });
  expect(ideRun.state).toBe("opened");
  expect(clipboardWrite).toHaveBeenCalledOnce();
  expect(clipboardWrite.mock.calls[0][0]).toContain("rs-test-3");

  await waitForCondition(() =>
    fs
      .readFileSync(recordFile, "utf8")
      .trim()
      .split("\n")
      .some(line => JSON.parse(line).tool === "ide"),
  );
  const allRecords = fs
    .readFileSync(recordFile, "utf8")
    .trim()
    .split("\n")
    .map(line => JSON.parse(line));
  const codexRec = allRecords.find(r => r.tool === "codex");
  expect(codexRec.args).toContain("exec");
  expect(codexRec.args).toContain("--trust");
  expect(codexRec.args).toContain("read-only");
  expect(codexRec.args).toContain('approval_policy="never"');
  expect(codexRec.args).toContain('mcp_servers.asterion-lab.command="/opt/asterion/python3"');
  const ideRec = allRecords.find(r => r.tool === "ide");
  expect(ideRec.args).toEqual(["-r", researchDir]);

  manager.stopAll();
});
