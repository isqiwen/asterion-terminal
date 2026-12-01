const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld(
  "asterionDesktop",
  Object.freeze({
    platform: process.platform,
    arch: process.arch,
    versions: Object.freeze({
      electron: process.versions.electron,
      chrome: process.versions.chrome,
      node: process.versions.node,
    }),
    request: request => ipcRenderer.invoke("asterion:request", request),
    marketWatch: restart => ipcRenderer.invoke("asterion:market-watch", restart),
    lab: payload => ipcRenderer.invoke("asterion:lab", payload),
    openSettings: category => ipcRenderer.invoke("asterion:settings", category),
    openLogs: () => ipcRenderer.invoke("asterion:logs"),
    openResearch: () => ipcRenderer.invoke("asterion:research"),
    setPreventSleep: active => ipcRenderer.invoke("asterion:prevent-sleep", active),
    mcpStatus: () => ipcRenderer.invoke("asterion:mcp-status"),
    mcpConfigure: (clientId, action) =>
      ipcRenderer.invoke("asterion:mcp-configure", clientId, action),
    aiState: () => ipcRenderer.invoke("asterion:ai-state"),
    aiModels: (runnerId, force) => ipcRenderer.invoke("asterion:ai-models", runnerId, force),
    aiStart: params => ipcRenderer.invoke("asterion:ai-start", params),
    aiStop: topicId => ipcRenderer.invoke("asterion:ai-stop", topicId),
    aiOpenLog: topicId => ipcRenderer.invoke("asterion:ai-open-log", topicId),
    setTitle: title => ipcRenderer.invoke("asterion:title", title),
    close: () => ipcRenderer.invoke("asterion:close"),
  }),
);
