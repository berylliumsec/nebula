import type { ApiClient } from "./client";

export const BUTLER_NIGHT_MODE_CHANGED_EVENT = "nebula:butler-night-mode-changed";

export interface ButlerNightModeStatus {
  asleep: boolean;
  source: "manual" | "schedule" | null;
  until: string | null;
  next_start: string | null;
}

export interface ButlerNightMode {
  schedule_enabled: boolean;
  start: string;
  end: string;
  timezone: string;
  hold_alerts: boolean;
  instructions: string;
  revision: number;
  status: ButlerNightModeStatus;
}

export type ButlerNightModeDraft = Omit<ButlerNightMode, "revision" | "status">;

export function getButlerNightMode(api: ApiClient, signal?: AbortSignal): Promise<ButlerNightMode> {
  return api.request<ButlerNightMode>("butler/night-mode", {signal});
}

export function saveButlerNightMode(api: ApiClient, draft: ButlerNightModeDraft, expectedRevision: number): Promise<ButlerNightMode> {
  return api.request<ButlerNightMode>("butler/night-mode", {
    method: "PUT", body: JSON.stringify({...draft, expected_revision: expectedRevision}),
  });
}

export function nightModeDraft(value: ButlerNightMode): ButlerNightModeDraft {
  const {schedule_enabled, start, end, timezone, hold_alerts, instructions} = value;
  // Nothing saved yet: use this device's clock, not Core's UTC default.
  return {schedule_enabled, start, end, timezone: value.revision === 0 ? deviceTimeZone() : timezone, hold_alerts, instructions};
}

/**
 * Go to sleep until the next wake time, or wake up now. Before the first save
 * Core has only a UTC default, so sleeping first saves `draft` (or the defaults
 * in this device's time zone).
 */
export async function setButlerAsleep(api: ApiClient, state: "asleep" | "awake", current: ButlerNightMode, draft?: ButlerNightModeDraft): Promise<ButlerNightMode> {
  if (state === "asleep" && current.revision === 0) {
    // This view may be older than a save made elsewhere.
    const latest = await getButlerNightMode(api);
    if (latest.revision === 0) await saveButlerNightMode(api, draft ?? nightModeDraft(latest), 0);
  }
  const result = await api.request<ButlerNightMode>("butler/night-mode/toggle", {
    method: "POST", body: JSON.stringify({state}),
  });
  window.dispatchEvent(new Event(BUTLER_NIGHT_MODE_CHANGED_EVENT));
  return result;
}

/** "07:00" in the night's own time zone. */
export function nightClock(iso: string | null, timeZone: string): string {
  if (!iso) return "";
  try {
    return new Intl.DateTimeFormat(undefined, {hour: "2-digit", minute: "2-digit", timeZone}).format(new Date(iso));
  } catch {
    // diagnostic-expected: an unknown saved zone falls back to this device's clock.
    return new Date(iso).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  }
}

export function deviceTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
}
