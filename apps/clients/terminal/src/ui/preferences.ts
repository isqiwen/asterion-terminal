import { useEffect, useState } from "react";
export type Preferences = {
  density: "compact" | "comfortable";
  colors: "china" | "international";
  desktopNotifications: boolean;
  alertSound: boolean;
  // 0 means automatic (CPU threads - 1).
  labProcesses: number;
  preventSleepOnLab: boolean;
};
const key = "asterion.preferences";
const layoutResetEvent = "asterion-layout-reset";
const layoutResetChannel = "asterion.layout-reset";

export function maxLabCores(): number {
  return Math.max(1, Math.floor(navigator.hardwareConcurrency || 2));
}

export function effectiveLabProcesses(configured = readPreferences().labProcesses): number {
  const limit = maxLabCores();
  if (configured > 0) return Math.min(limit, configured);
  return Math.max(1, limit - 1);
}

export function readPreferences(): Preferences {
  try {
    const p = JSON.parse(localStorage.getItem(key) ?? "{}");
    const processes =
      typeof p.labProcesses === "number" && Number.isInteger(p.labProcesses) && p.labProcesses > 0
        ? Math.min(maxLabCores(), p.labProcesses)
        : 0;
    return {
      density: p.density === "comfortable" ? "comfortable" : "compact",
      colors: p.colors === "international" ? "international" : "china",
      desktopNotifications: p.desktopNotifications !== false,
      alertSound: p.alertSound === true,
      labProcesses: processes,
      preventSleepOnLab: p.preventSleepOnLab !== false,
    };
  } catch {
    return {
      density: "compact",
      colors: "china",
      desktopNotifications: true,
      alertSound: false,
      labProcesses: 0,
      preventSleepOnLab: true,
    };
  }
}
export function savePreferences(preferences: Preferences) {
  localStorage.setItem(key, JSON.stringify(preferences));
  window.dispatchEvent(new Event("asterion-preferences"));
}

// Clears persisted split-pane widths and navigation collapse state, then notifies open windows.
export function resetLayoutPreferences() {
  try {
    const removable: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const item = localStorage.key(i);
      if (item && (item === "asterion.rail.collapsed" || item.startsWith("asterion.split.")))
        removable.push(item);
    }
    for (const item of removable) localStorage.removeItem(item);
  } catch {
    /* Storage may be unavailable. */
  }
  window.dispatchEvent(new Event(layoutResetEvent));
  if (typeof BroadcastChannel !== "undefined") {
    const channel = new BroadcastChannel(layoutResetChannel);
    channel.postMessage("reset");
    channel.close();
  }
}

export function subscribeLayoutReset(listener: () => void) {
  window.addEventListener(layoutResetEvent, listener);
  const channel =
    typeof BroadcastChannel !== "undefined" ? new BroadcastChannel(layoutResetChannel) : null;
  if (channel) channel.onmessage = () => listener();
  return () => {
    window.removeEventListener(layoutResetEvent, listener);
    channel?.close();
  };
}

export function usePreferences() {
  const [preferences, setPreferences] = useState(readPreferences);
  useEffect(() => {
    const update = () => setPreferences(readPreferences());
    window.addEventListener("storage", update);
    window.addEventListener("asterion-preferences", update);
    return () => {
      window.removeEventListener("storage", update);
      window.removeEventListener("asterion-preferences", update);
    };
  }, []);
  useEffect(() => {
    document.documentElement.dataset.density = preferences.density;
    document.documentElement.dataset.quoteColors = preferences.colors;
  }, [preferences]);
  return preferences;
}
