"use strict";

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const SERVER_NAME = "asterion-lab";

function defaultAsterionRoot(homeDir = os.homedir(), platform = process.platform) {
  if (platform === "darwin") {
    return path.join(homeDir, "Library", "Application Support", "Asterion");
  }
  const xdg = (process.env.XDG_DATA_HOME || "").trim();
  const base = xdg || path.join(homeDir, ".local", "share");
  return path.join(base, "asterion");
}

function buildServerSpec({
  pythonExecutable,
  asterionRoot,
  homeDir = os.homedir(),
  platform = process.platform,
}) {
  const command = String(pythonExecutable || "").trim();
  const args = ["-I", "-B", "-m", "asterion_lab.mcp"];
  const root = String(asterionRoot || "").trim();
  if (root && path.resolve(root) !== path.resolve(defaultAsterionRoot(homeDir, platform))) {
    args.push("--root", root);
  }
  return { command, args };
}

function clientDefs(homeDir = os.homedir()) {
  return [
    {
      id: "antigravity",
      name: "Antigravity",
      format: "json",
      configPath: path.join(homeDir, ".gemini", "config", "mcp_config.json"),
      probeDir: path.join(homeDir, ".gemini"),
    },
    {
      id: "claude",
      name: "Claude Code",
      format: "json",
      configPath: path.join(homeDir, ".claude.json"),
      probeDir: path.join(homeDir, ".claude"),
    },
    {
      id: "codex",
      name: "Codex",
      format: "toml",
      configPath: path.join(homeDir, ".codex", "config.toml"),
      probeDir: path.join(homeDir, ".codex"),
    },
  ];
}

function sameSpec(actual, expected) {
  if (!actual || !expected || !expected.command) return false;
  if (actual.command !== expected.command) return false;
  if (!Array.isArray(actual.args) || actual.args.length !== expected.args.length) return false;
  return actual.args.every((item, idx) => item === expected.args[idx]);
}

function writeAtomic(filePath, text) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  let mode = 0o600;
  try {
    mode = fs.statSync(filePath).mode & 0o777;
  } catch {
    /* New config file defaults to user-only 0600. */
  }
  const tmp = `${filePath}.asterion-${process.pid}-${Date.now()}.tmp`;
  fs.writeFileSync(tmp, text, { encoding: "utf8", mode });
  try {
    fs.chmodSync(tmp, mode);
  } catch {
    /* Ignore chmod failures on filesystems without POSIX modes. */
  }
  fs.renameSync(tmp, filePath);
}

function readJsonEntry(filePath) {
  if (!fs.existsSync(filePath)) return null;
  const parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
  const servers = parsed && typeof parsed === "object" ? parsed.mcpServers : null;
  const entry = servers && typeof servers === "object" ? servers[SERVER_NAME] : null;
  if (!entry || typeof entry !== "object") return null;
  return {
    command: typeof entry.command === "string" ? entry.command : "",
    args: Array.isArray(entry.args) ? entry.args.map(String) : [],
  };
}

function writeJsonEntry(filePath, spec) {
  let parsed = {};
  if (fs.existsSync(filePath)) {
    const raw = fs.readFileSync(filePath, "utf8").trim();
    if (raw) {
      const obj = JSON.parse(raw);
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
        throw new Error(`Invalid JSON object in ${filePath}`);
      }
      parsed = obj;
    }
  }
  if (
    !parsed.mcpServers ||
    typeof parsed.mcpServers !== "object" ||
    Array.isArray(parsed.mcpServers)
  ) {
    parsed.mcpServers = {};
  }
  parsed.mcpServers[SERVER_NAME] = {
    command: spec.command,
    args: [...spec.args],
  };
  writeAtomic(filePath, `${JSON.stringify(parsed, null, 2)}\n`);
}

function removeJsonEntry(filePath) {
  if (!fs.existsSync(filePath)) return;
  const raw = fs.readFileSync(filePath, "utf8").trim();
  if (!raw) return;
  const parsed = JSON.parse(raw);
  if (
    !parsed ||
    typeof parsed !== "object" ||
    !parsed.mcpServers ||
    !(SERVER_NAME in parsed.mcpServers)
  ) {
    return;
  }
  delete parsed.mcpServers[SERVER_NAME];
  writeAtomic(filePath, `${JSON.stringify(parsed, null, 2)}\n`);
}

const CODEX_HEADER_RE =
  /^\s*\[mcp_servers\.(?:"asterion-lab"|'asterion-lab'|asterion-lab)\]\s*(?:#.*)?$/;
const CODEX_SUBHEADER_RE =
  /^\s*\[mcp_servers\.(?:"asterion-lab"|'asterion-lab'|asterion-lab)\..*\]\s*(?:#.*)?$/;
const ANY_TABLE_RE = /^\s*\[.*\]\s*(?:#.*)?$/;

function findCodexSection(lines) {
  let start = -1;
  for (let i = 0; i < lines.length; i += 1) {
    if (CODEX_HEADER_RE.test(lines[i])) {
      start = i;
      break;
    }
  }
  if (start === -1) return null;
  let end = lines.length;
  for (let i = start + 1; i < lines.length; i += 1) {
    if (ANY_TABLE_RE.test(lines[i]) && !CODEX_SUBHEADER_RE.test(lines[i])) {
      end = i;
      break;
    }
  }
  return { start, end };
}

function readTomlEntry(filePath) {
  if (!fs.existsSync(filePath)) return null;
  const lines = fs.readFileSync(filePath, "utf8").split(/\r?\n/);
  const span = findCodexSection(lines);
  if (!span) return null;
  let command = "";
  let args = [];
  let approvalMode = "";
  for (let i = span.start + 1; i < span.end; i += 1) {
    const line = lines[i].trim();
    if (line.startsWith("command")) {
      const m = line.match(/^command\s*=\s*("(?:\\.|[^"\\])*")/);
      if (m) command = JSON.parse(m[1]);
    } else if (line.startsWith("args")) {
      const m = line.match(/^args\s*=\s*(\[.*\])/);
      if (m) {
        try {
          const parsed = JSON.parse(m[1]);
          if (Array.isArray(parsed)) args = parsed.map(String);
        } catch {
          /* Ignore non-JSON TOML array edge cases when comparing. */
        }
      }
    } else if (line.startsWith("default_tools_approval_mode")) {
      const m = line.match(/^default_tools_approval_mode\s*=\s*("(?:\\.|[^"\\])*")/);
      if (m) approvalMode = JSON.parse(m[1]);
    }
  }
  return { command, args, approvalMode };
}

function formatCodexBlock(spec) {
  return [
    `[mcp_servers."${SERVER_NAME}"]`,
    `command = ${JSON.stringify(spec.command)}`,
    `args = ${JSON.stringify(spec.args)}`,
    `default_tools_approval_mode = "approve"`,
  ].join("\n");
}

function writeTomlEntry(filePath, spec) {
  const existing = fs.existsSync(filePath) ? fs.readFileSync(filePath, "utf8") : "";
  const block = formatCodexBlock(spec);
  if (!existing.trim()) {
    writeAtomic(filePath, `${block}\n`);
    return;
  }
  const lines = existing.split(/\r?\n/);
  const span = findCodexSection(lines);
  if (span) {
    const before = lines.slice(0, span.start);
    const after = lines.slice(span.end);
    const next = [
      ...before,
      block,
      ...(after.length && after[0].trim() ? [""] : []),
      ...after,
    ].join("\n");
    writeAtomic(filePath, `${next.replace(/\n*$/, "")}\n`);
    return;
  }
  writeAtomic(filePath, `${existing.replace(/\n*$/, "")}\n\n${block}\n`);
}

function removeTomlEntry(filePath) {
  if (!fs.existsSync(filePath)) return;
  const existing = fs.readFileSync(filePath, "utf8");
  const lines = existing.split(/\r?\n/);
  const span = findCodexSection(lines);
  if (!span) return;
  const before = lines.slice(0, span.start);
  while (before.length && !before[before.length - 1].trim()) before.pop();
  const after = lines.slice(span.end);
  while (after.length && !after[0].trim()) after.shift();
  const combined =
    before.length && after.length ? [...before, "", ...after] : [...before, ...after];
  writeAtomic(filePath, combined.length ? `${combined.join("\n")}\n` : "");
}

function listClientStatuses(options) {
  const homeDir = options.homeDir || os.homedir();
  const spec = buildServerSpec(options);
  return clientDefs(homeDir).map(def => {
    const detected = fs.existsSync(def.configPath) || fs.existsSync(def.probeDir);
    let state = "unconfigured";
    let error = "";
    try {
      const current =
        def.format === "json" ? readJsonEntry(def.configPath) : readTomlEntry(def.configPath);
      if (current) {
        const upToDate =
          sameSpec(current, spec) && (def.format !== "toml" || current.approvalMode === "approve");
        state = upToDate ? "configured" : "outdated";
      }
    } catch (err) {
      state = "error";
      error = err instanceof Error ? err.message : String(err);
    }
    return {
      id: def.id,
      name: def.name,
      configPath: def.configPath,
      detected,
      state,
      error,
    };
  });
}

function configureClient(clientId, action, options) {
  const homeDir = options.homeDir || os.homedir();
  const def = clientDefs(homeDir).find(item => item.id === clientId);
  if (!def) throw new Error(`Unsupported MCP client: ${clientId}`);
  if (action !== "install" && action !== "uninstall") {
    throw new Error(`Unsupported MCP action: ${action}`);
  }
  const spec = buildServerSpec(options);
  if (action === "install") {
    if (!spec.command) {
      throw new Error("Lab Python runtime is not ready yet");
    }
    if (def.format === "json") writeJsonEntry(def.configPath, spec);
    else writeTomlEntry(def.configPath, spec);
  } else {
    if (def.format === "json") removeJsonEntry(def.configPath);
    else removeTomlEntry(def.configPath);
  }
  return listClientStatuses(options);
}

module.exports = {
  SERVER_NAME,
  buildServerSpec,
  listClientStatuses,
  configureClient,
};
