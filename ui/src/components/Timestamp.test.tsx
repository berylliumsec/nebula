import { afterEach, expect, it } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { Timestamp } from "./Timestamp";
import { setTimeZonePreference } from "../state/timeZonePreference";

afterEach(() => localStorage.clear());

it("shows Eastern by default and follows a changed zone", () => {
  render(<Timestamp value="2026-11-28T20:42:00Z" prefix="Asked " />);
  const time = screen.getByText(/Asked .*3:42\s?PM EST/);
  expect(time.tagName).toBe("TIME");
  expect(time.getAttribute("datetime")).toBe("2026-11-28T20:42:00Z");
  act(() => setTimeZonePreference("UTC"));
  expect(screen.getByText(/Asked .*8:42\s?PM UTC/)).toBeTruthy();
});

it("renders nothing without a value", () => {
  const { container } = render(<Timestamp value={undefined} />);
  expect(container.textContent).toBe("");
});
