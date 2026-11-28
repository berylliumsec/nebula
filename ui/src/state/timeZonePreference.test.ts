import { afterEach, describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { DEFAULT_TIME_ZONE, DEVICE_TIME_ZONE, formatTimestamp, normalizeTimeZonePreference, setTimeZonePreference, storedTimeZonePreference, useTimeZonePreference } from "./timeZonePreference";

const INSTANT = "2026-11-28T20:42:00Z";
const NOW = new Date("2026-11-29T00:00:00Z");

afterEach(() => localStorage.clear());

describe("time zone preference", () => {
  it("defaults to Eastern", () => {
    expect(storedTimeZonePreference()).toBe(DEFAULT_TIME_ZONE);
    expect(formatTimestamp(INSTANT, undefined, NOW)).toMatch(/3:42\s?PM EST/);
  });

  it("formats in the chosen zone with its abbreviation", () => {
    expect(formatTimestamp(INSTANT, "UTC", NOW)).toMatch(/8:42\s?PM UTC/);
    expect(formatTimestamp(INSTANT, "America/Los_Angeles", NOW)).toMatch(/12:42\s?PM PST/);
  });

  it("adds the year only for another year", () => {
    expect(formatTimestamp(INSTANT, "UTC", NOW)).not.toContain("2026");
    expect(formatTimestamp("2025-03-01T12:00:00Z", "UTC", NOW)).toContain("2025");
  });

  it("ignores missing or unreadable values and unknown zones", () => {
    expect(formatTimestamp(undefined)).toBeUndefined();
    expect(formatTimestamp("not a date")).toBeUndefined();
    expect(normalizeTimeZonePreference("Mars/Olympus")).toBe(DEFAULT_TIME_ZONE);
    expect(normalizeTimeZonePreference(DEVICE_TIME_ZONE)).toBe(DEVICE_TIME_ZONE);
  });

  it("saves the choice and notifies subscribers", () => {
    const { result } = renderHook(() => useTimeZonePreference());
    expect(result.current).toBe(DEFAULT_TIME_ZONE);
    act(() => setTimeZonePreference("UTC"));
    expect(result.current).toBe("UTC");
    expect(storedTimeZonePreference()).toBe("UTC");
    act(() => setTimeZonePreference(DEFAULT_TIME_ZONE));
    expect(localStorage.getItem("nebula.time-zone")).toBeNull();
  });
});
