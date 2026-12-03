import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { afterEach, expect, test } from "vitest";

const require = createRequire(import.meta.url);
const mcpClients = require("../../electron/mcp-clients.cjs") as {
  listClientStatuses: (opts: {
    pythonExecutable: string;
    asterionRoot: string;
    homeDir: string;
    platform?: string;
  }) => Array<{
    id: string;
    name: string;
    configPath: string;
    detected: boolean;
    state: string;
    error: string;
  }>;
  configureClient: (
    clientId: string,
    action: "install" | "uninstall",
    opts: {
      pythonExecutable: string;
      asterionRoot: string;
      homeDir: string;
      platform?: string;
    },
  ) => Array<{ id: string; state: string; configPath: string }>;
};

const dirs: string[] = [];

afterEach(() => {
  while (dirs.length) {
    fs.rmSync(dirs.pop()!, { recursive: true, force: true });
  }
});

test("installs, updates, and uninstalls MCP config across Antigravity, Claude Code, and Codex without clobbering unrelated settings", () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "asterion-mcp-clients-"));
  dirs.push(home);

  // Seed pre-existing user config in Claude JSON and Codex TOML
  fs.writeFileSync(
    path.join(home, ".claude.json"),
    JSON.stringify({ theme: "dark", mcpServers: { other: { command: "other-bin", args: [] } } }),
  );
  fs.mkdirSync(path.join(home, ".codex"), { recursive: true });
  fs.writeFileSync(
    path.join(home, ".codex", "config.toml"),
    'model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "other"\n',
  );

  const opts = {
    pythonExecutable: "/opt/asterion/python/bin/python3",
    asterionRoot: path.join(home, ".local", "share", "asterion"),
    homeDir: home,
    platform: "linux",
  };

  const initial = mcpClients.listClientStatuses(opts);
  expect(initial.every(c => c.state === "unconfigured")).toBe(true);

  // Install into all three clients
  mcpClients.configureClient("antigravity", "install", opts);
  mcpClients.configureClient("claude", "install", opts);
  const afterInstall = mcpClients.configureClient("codex", "install", opts);
  expect(afterInstall.every(c => c.state === "configured")).toBe(true);

  // Unrelated Claude keys and other MCP servers stay intact
  const claude = JSON.parse(fs.readFileSync(path.join(home, ".claude.json"), "utf8"));
  expect(claude.theme).toBe("dark");
  expect(claude.mcpServers.other.command).toBe("other-bin");
  expect(claude.mcpServers["asterion-lab"]).toEqual({
    command: "/opt/asterion/python/bin/python3",
    args: ["-I", "-B", "-m", "asterion_lab.mcp"],
  });

  // Antigravity config created at ~/.gemini/config/mcp_config.json
  const agy = JSON.parse(
    fs.readFileSync(path.join(home, ".gemini", "config", "mcp_config.json"), "utf8"),
  );
  expect(agy.mcpServers["asterion-lab"].command).toBe("/opt/asterion/python/bin/python3");

  // Codex TOML retains existing top-level keys and other MCP server blocks
  const codexToml = fs.readFileSync(path.join(home, ".codex", "config.toml"), "utf8");
  expect(codexToml).toContain('model = "gpt-5"');
  expect(codexToml).toContain("[mcp_servers.other]");
  expect(codexToml).toContain('[mcp_servers."asterion-lab"]');
  expect(codexToml).toContain('default_tools_approval_mode = "approve"');

  // Changing python path marks clients outdated until updated
  const movedOpts = { ...opts, pythonExecutable: "/new/python3" };
  expect(mcpClients.listClientStatuses(movedOpts).every(c => c.state === "outdated")).toBe(true);
  mcpClients.configureClient("codex", "install", movedOpts);
  expect(mcpClients.listClientStatuses(movedOpts).find(c => c.id === "codex")?.state).toBe(
    "configured",
  );

  // Uninstalling removes only asterion-lab while keeping existing settings
  mcpClients.configureClient("claude", "uninstall", movedOpts);
  mcpClients.configureClient("codex", "uninstall", movedOpts);
  const claudeAfter = JSON.parse(fs.readFileSync(path.join(home, ".claude.json"), "utf8"));
  expect(claudeAfter.mcpServers["asterion-lab"]).toBeUndefined();
  expect(claudeAfter.mcpServers.other.command).toBe("other-bin");
  const codexAfter = fs.readFileSync(path.join(home, ".codex", "config.toml"), "utf8");
  expect(codexAfter).not.toContain("asterion-lab");
  expect(codexAfter).toContain("[mcp_servers.other]");
});

test("marks Codex MCP config outdated when default_tools_approval_mode is missing", () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "asterion-mcp-codex-"));
  dirs.push(home);
  const opts = {
    pythonExecutable: "/opt/asterion/python/bin/python3",
    asterionRoot: path.join(home, ".local", "share", "asterion"),
    homeDir: home,
    platform: "linux",
  };
  fs.mkdirSync(path.join(home, ".codex"), { recursive: true });
  fs.writeFileSync(
    path.join(home, ".codex", "config.toml"),
    [
      '[mcp_servers."asterion-lab"]',
      'command = "/opt/asterion/python/bin/python3"',
      'args = ["-I", "-B", "-m", "asterion_lab.mcp"]',
    ].join("\n") + "\n",
  );
  expect(mcpClients.listClientStatuses(opts).find(c => c.id === "codex")?.state).toBe("outdated");
  mcpClients.configureClient("codex", "install", opts);
  expect(mcpClients.listClientStatuses(opts).find(c => c.id === "codex")?.state).toBe("configured");
});
