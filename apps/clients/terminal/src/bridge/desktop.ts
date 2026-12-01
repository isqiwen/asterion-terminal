export interface MarketWatchBatch {
  frames: Uint8Array[];
  online: boolean;
  error: string;
}
export interface McpClientStatus {
  id: "antigravity" | "claude" | "codex";
  name: string;
  configPath: string;
  detected: boolean;
  state: "configured" | "outdated" | "unconfigured" | "error";
  error: string;
}
export type AiRunnerId = "antigravity" | "claude" | "codex";
export interface AiRunnerInfo {
  id: AiRunnerId;
  name: string;
  available: boolean;
  mcpConfigured: boolean;
  executable: string;
}
export interface AiModelOption {
  id: string;
  label: string;
}

export function formatModelSpec(value: string): string {
  const clean = value.trim();
  const idx = clean.indexOf("@");
  if (idx === -1) return clean;
  const model = clean.slice(0, idx);
  const effort = clean.slice(idx + 1);
  return model && effort ? `${model} (${effort})` : model || effort;
}

const AI_MODELS_CACHE_KEY = "asterion.ai-models-cache";

export function readCachedAiModels(): Partial<Record<AiRunnerId, AiModelOption[]>> {
  try {
    const raw = JSON.parse(localStorage.getItem(AI_MODELS_CACHE_KEY) ?? "{}");
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
    const out: Partial<Record<AiRunnerId, AiModelOption[]>> = {};
    for (const id of ["antigravity", "claude", "codex"] as const) {
      const list = (raw as Record<string, unknown>)[id];
      if (!Array.isArray(list)) continue;
      const items = list.filter(
        (m): m is AiModelOption =>
          Boolean(m) &&
          typeof m === "object" &&
          typeof (m as AiModelOption).id === "string" &&
          typeof (m as AiModelOption).label === "string",
      );
      if (items.length > 0) out[id] = items;
    }
    return out;
  } catch {
    return {};
  }
}

export function writeCachedAiModels(runnerId: AiRunnerId, models: AiModelOption[]): void {
  if (models.length === 0) return;
  try {
    const next = { ...readCachedAiModels(), [runnerId]: models };
    localStorage.setItem(AI_MODELS_CACHE_KEY, JSON.stringify(next));
  } catch {
    /* Storage may be unavailable in restricted contexts. */
  }
}
export interface AiRunStatus {
  topicId: string;
  runnerId: AiRunnerId;
  runnerName: string;
  model: string;
  state: "running" | "succeeded" | "failed" | "stopped";
  pid: number;
  startedMs: number;
  finishedMs: number;
  exitCode: number | null;
  logPath: string;
  lastLine: string;
  error: string;
}
export interface AiRunnerState {
  runners: AiRunnerInfo[];
  runs: AiRunStatus[];
}
export interface AiTopicLaunchInput {
  id: string;
  title: string;
  goal: string;
  datasetVersion: string;
  holdoutBegin: string;
  trialBudget: number;
  trialsUsed: number;
}
export interface AiStartRequest {
  topic: AiTopicLaunchInput;
  runnerId?: "" | AiRunnerId;
  model?: string;
  locale?: string;
}
export interface AiStartResult extends AiRunnerState {
  started: AiRunStatus;
}
export interface DesktopBridge {
  readonly platform: string;
  readonly arch?: string;
  readonly versions?: Readonly<{ electron?: string; chrome?: string; node?: string }>;
  request(body: string): Promise<string>;
  marketWatch?(restart: boolean): Promise<MarketWatchBatch | null>;
  lab(payload: Uint8Array): Promise<Uint8Array>;
  openSettings(category: string): Promise<void>;
  openLogs(): Promise<void>;
  openResearch?(): Promise<void>;
  setPreventSleep?(active: boolean): Promise<void>;
  mcpStatus?(): Promise<McpClientStatus[]>;
  mcpConfigure?(
    clientId: McpClientStatus["id"],
    action: "install" | "uninstall",
  ): Promise<McpClientStatus[]>;
  aiState?(): Promise<AiRunnerState>;
  aiModels?(runnerId: AiRunnerId, force?: boolean): Promise<AiModelOption[]>;
  aiStart?(params: AiStartRequest): Promise<AiStartResult>;
  aiStop?(topicId: string): Promise<AiRunnerState>;
  aiOpenLog?(topicId: string): Promise<void>;
  setTitle(title: string): Promise<void>;
  close(): Promise<void>;
}
declare global {
  interface Window {
    asterionDesktop?: DesktopBridge;
  }
}
export const nativeDesktop = typeof window.asterionDesktop !== "undefined";
export function desktop(): DesktopBridge {
  if (!window.asterionDesktop) throw new Error("Desktop bridge is unavailable");
  return window.asterionDesktop;
}
