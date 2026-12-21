import {act, render, screen, waitFor} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {describe, expect, it, vi} from "vitest";
import type {ApiClient} from "../api/client";
import {BUTLER_NIGHT_MODE_CHANGED_EVENT, type ButlerNightMode} from "../api/butlerNightMode";
import {ButlerNightModeSettings} from "./ButlerNightModeSettings";
import {ButlerNightToggle} from "./ButlerNightToggle";

const awake: ButlerNightMode = {
  schedule_enabled: true, start: "23:00", end: "07:00", timezone: "UTC", hold_alerts: true, instructions: "",
  revision: 2, status: {asleep: false, source: null, until: null, next_start: "2026-12-21T23:00:00Z"},
};
const asleep: ButlerNightMode = {...awake, revision: 3, status: {asleep: true, source: "manual", until: "2026-12-22T07:00:00Z", next_start: null}};

describe("ButlerNightModeSettings", () => {
  it("saves the schedule and instructions and confirms Core readback", async () => {
    const user = userEvent.setup();
    const saved = {...awake, revision: 3, start: "22:30", instructions: "Keep goals moving."};
    const request = vi.fn().mockResolvedValueOnce(awake).mockResolvedValueOnce(saved).mockResolvedValueOnce(saved);
    render(<ButlerNightModeSettings api={{request} as unknown as ApiClient} />);
    const start = await screen.findByLabelText("From");
    await user.clear(start);
    await user.type(start, "22:30");
    await user.type(screen.getByLabelText("Instructions for Butler while you sleep (optional)"), "Keep goals moving.");
    await user.click(screen.getByRole("button", {name: "Save night mode"}));
    await waitFor(() => expect(request).toHaveBeenNthCalledWith(2, "butler/night-mode", expect.objectContaining({method: "PUT"})));
    expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({start: "22:30", instructions: "Keep goals moving.", expected_revision: 2});
    expect(await screen.findByText("Saved. Night runs 22:30–07:00 (UTC).")).toBeVisible();
  });

  it("goes to sleep now and wakes, from Core's answer", async () => {
    const user = userEvent.setup();
    const request = vi.fn().mockResolvedValueOnce(awake).mockResolvedValueOnce(asleep).mockResolvedValue(asleep);
    render(<ButlerNightModeSettings api={{request} as unknown as ApiClient} />);
    await user.click(await screen.findByRole("button", {name: "Go to sleep now"}));
    expect(request).toHaveBeenCalledWith("butler/night-mode/toggle", {method: "POST", body: JSON.stringify({state: "asleep"})});
    expect(await screen.findByRole("button", {name: "I'm awake"})).toBeVisible();
    expect(screen.getByText(/Asleep until/)).toHaveTextContent("by hand");
  });
});

describe("ButlerNightToggle", () => {
  it("shows sleep state and wakes in one tap", async () => {
    const user = userEvent.setup();
    const request = vi.fn().mockResolvedValueOnce(asleep).mockResolvedValueOnce(awake).mockResolvedValue(awake);
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} />);
    const button = await screen.findByRole("button", {name: /Asleep until .*Wake up/});
    expect(button).toHaveAttribute("aria-pressed", "true");
    await user.click(button);
    expect(request).toHaveBeenCalledWith("butler/night-mode/toggle", {method: "POST", body: JSON.stringify({state: "awake"})});
    expect(await screen.findByRole("button", {name: "Go to sleep"})).toHaveAttribute("aria-pressed", "false");
  });

  it("refreshes when Butler or Settings change night mode", async () => {
    const request = vi.fn().mockResolvedValueOnce(awake).mockResolvedValue(asleep);
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} />);
    await screen.findByRole("button", {name: "Go to sleep"});
    act(() => window.dispatchEvent(new Event(BUTLER_NIGHT_MODE_CHANGED_EVENT)));
    expect(await screen.findByRole("button", {name: /Asleep until/})).toBeVisible();
  });
});
