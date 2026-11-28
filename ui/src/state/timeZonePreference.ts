import { useSyncExternalStore } from "react";
import { readStorage, removeStorage, writeStorage } from "./browserStorage";

/** Timestamps follow the operator's chosen zone, saved per device. Eastern unless changed. */
export const DEFAULT_TIME_ZONE = "America/New_York";
/** Follow whatever zone this device is set to. */
export const DEVICE_TIME_ZONE = "device";
const STORAGE_KEY = "nebula.time-zone";
const CHANGE_EVENT = "nebula:time-zone";

export const COMMON_TIME_ZONES: ReadonlyArray<{ value: string; label: string }> = [
  { value: "America/New_York", label: "Eastern (New York)" },
  { value: "America/Chicago", label: "Central (Chicago)" },
  { value: "America/Denver", label: "Mountain (Denver)" },
  { value: "America/Phoenix", label: "Arizona (Phoenix)" },
  { value: "America/Los_Angeles", label: "Pacific (Los Angeles)" },
  { value: "America/Anchorage", label: "Alaska (Anchorage)" },
  { value: "Pacific/Honolulu", label: "Hawaii (Honolulu)" },
  { value: "UTC", label: "UTC" },
  { value: "Europe/London", label: "London" },
  { value: "Europe/Berlin", label: "Central Europe (Berlin)" },
  { value: "Asia/Kolkata", label: "India (Kolkata)" },
  { value: "Asia/Tokyo", label: "Japan (Tokyo)" },
  { value: "Australia/Sydney", label: "Sydney" },
];

export function isValidTimeZone(value: string): boolean {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: value });
    return true;
  } catch {
    return false; // diagnostic-expected: an unknown zone name is rejected, not an error
  }
}

/** Every IANA zone this browser knows, for the "Other" list. */
export function supportedTimeZones(): string[] {
  const intl = Intl as typeof Intl & { supportedValuesOf?: (key: string) => string[] };
  try {
    return intl.supportedValuesOf?.("timeZone") ?? COMMON_TIME_ZONES.map((zone) => zone.value);
  } catch {
    return COMMON_TIME_ZONES.map((zone) => zone.value); // diagnostic-expected: older engines lack the list
  }
}

export function normalizeTimeZonePreference(value: string | null | undefined): string {
  if (!value) return DEFAULT_TIME_ZONE;
  if (value === DEVICE_TIME_ZONE) return DEVICE_TIME_ZONE;
  return isValidTimeZone(value) ? value : DEFAULT_TIME_ZONE;
}

export function storedTimeZonePreference(): string {
  return normalizeTimeZonePreference(readStorage(STORAGE_KEY));
}

export function setTimeZonePreference(value: string): void {
  const next = normalizeTimeZonePreference(value);
  if (next === DEFAULT_TIME_ZONE) removeStorage(STORAGE_KEY);
  else writeStorage(STORAGE_KEY, next);
  window.dispatchEvent(new Event(CHANGE_EVENT));
}

/** The zone a preference resolves to; `undefined` lets Intl use the device's zone. */
export function resolvedTimeZone(preference: string): string | undefined {
  return preference === DEVICE_TIME_ZONE ? undefined : preference;
}

function subscribe(onChange: () => void): () => void {
  const onStorage = (event: StorageEvent) => { if (event.key === null || event.key === STORAGE_KEY) onChange(); };
  window.addEventListener(CHANGE_EVENT, onChange);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(CHANGE_EVENT, onChange);
    window.removeEventListener("storage", onStorage);
  };
}

/** The saved preference: an IANA zone or `"device"`. Re-renders when it changes in any tab. */
export function useTimeZonePreference(): string {
  return useSyncExternalStore(subscribe, storedTimeZonePreference, () => DEFAULT_TIME_ZONE);
}

/**
 * "Nov 28, 3:42 PM EST" in the chosen zone. The year appears only when it is not
 * the current one. Returns undefined for a missing or unreadable value.
 */
export function formatTimestamp(value: string | number | Date | undefined | null, preference = storedTimeZonePreference(), now = new Date()): string | undefined {
  if (value === undefined || value === null || value === "") return undefined;
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return undefined;
  const timeZone = resolvedTimeZone(preference);
  const year = (moment: Date) => new Intl.DateTimeFormat("en-US", { timeZone, year: "numeric" }).format(moment);
  return new Intl.DateTimeFormat(undefined, {
    timeZone,
    month: "short",
    day: "numeric",
    ...(year(date) !== year(now) ? { year: "numeric" as const } : {}),
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(date);
}

/** A `<time>`-ready label and its full form for the tooltip. */
export function useTimestamp(value: string | undefined | null): { label?: string; title?: string } {
  const preference = useTimeZonePreference();
  const label = formatTimestamp(value, preference);
  if (!label || !value) return {};
  const date = new Date(value);
  const title = new Intl.DateTimeFormat(undefined, { timeZone: resolvedTimeZone(preference), dateStyle: "full", timeStyle: "long" }).format(date);
  return { label, title };
}
