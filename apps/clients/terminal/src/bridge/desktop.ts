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
  efforts?: string[];
  defaultEffort?: string;
}

export function splitModelSpec(value: string): { model: string; effort: string } {
  const clean = value.trim();
  const idx = clean.indexOf("@");
  if (idx === -1) return { model: clean, effort: "" };
  return { model: clean.slice(0, idx), effort: clean.slice(idx + 1) };
}

export function joinModelSpec(model: string, effort: string): string {
  const cleanModel = model.trim();
  const cleanEffort = effort.trim();
  if (!cleanEffort) return cleanModel;
  return `${cleanModel}@${cleanEffort}`;
}

export function formatModelSpec(value: string): string {
  const { model, effort } = splitModelSpec(value);
  if (model && effort) return `${model} · ${effort}`;
  return model || effort;
}

export function resolveEffortOptions(
  models: AiModelOption[],
  modelId: string,
): { efforts: string[]; defaultEffort: string } {
  const matched =
    (modelId ? models.find(item => item.id === modelId) : null) ??
    models.find(item => (item.efforts?.length ?? 0) > 0) ??
    null;
  return {
    efforts: matched?.efforts ?? [],
    defaultEffort: matched?.defaultEffort ?? "",
  };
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
