import { readPreferences } from "../ui/preferences";

export type AlertSeverity = "error" | "warning" | "info";

let audioContext: AudioContext | null = null;

function tone(ctx: AudioContext, frequency: number, start: number, duration: number) {
  const oscillator = ctx.createOscillator();
  const gain = ctx.createGain();
  oscillator.type = "sine";
  oscillator.frequency.setValueAtTime(frequency, start);
  gain.gain.setValueAtTime(0.0001, start);
  gain.gain.exponentialRampToValueAtTime(0.08, start + 0.015);
  gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
  oscillator.connect(gain);
  gain.connect(ctx.destination);
  oscillator.start(start);
  oscillator.stop(start + duration + 0.01);
}

// Plays a brief synthesized chime without external audio assets.
export function playAlertSound(severity: AlertSeverity = "info", force = false) {
  if (!force && !readPreferences().alertSound) return;
  if (typeof AudioContext === "undefined") return;
  try {
    audioContext ??= new AudioContext();
    if (audioContext.state === "suspended") void audioContext.resume();
    const now = audioContext.currentTime;
    if (severity === "error") {
      tone(audioContext, 520, now, 0.11);
      tone(audioContext, 420, now + 0.13, 0.14);
    } else if (severity === "warning") {
      tone(audioContext, 660, now, 0.12);
    } else {
      tone(audioContext, 880, now, 0.11);
    }
  } catch {
    /* Audio playback may be unavailable in headless or restricted environments. */
  }
}

// Emits an optional OS desktop notification and sound alert according to user preferences.
// Never suppresses in-app NotificationCenter messages.
export function emitDesktopAlert(
  title: string,
  body: string,
  options: { severity?: AlertSeverity; alwaysNotify?: boolean } = {},
) {
  const preferences = readPreferences();
  const severity = options.severity ?? "info";
  if (
    preferences.desktopNotifications &&
    typeof Notification !== "undefined" &&
    Notification.permission !== "denied" &&
    (options.alwaysNotify || document.hidden)
  ) {
    try {
      new Notification(title, { body });
    } catch {
      /* Notification permission may be unavailable outside desktop hosts. */
    }
  }
  if (preferences.alertSound) playAlertSound(severity, true);
}
