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

/** Go to sleep until the next wake time, or wake up now. */
export async function setButlerAsleep(api: ApiClient, state: "asleep" | "awake"): Promise<ButlerNightMode> {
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
