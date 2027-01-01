import {act, render, screen, waitFor} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {beforeEach, describe, expect, it, vi} from "vitest";
import type {ApiClient} from "../api/client";
import {BUTLER_NIGHT_MODE_CHANGED_EVENT, deviceTimeZone, type ButlerNightMode} from "../api/butlerNightMode";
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
    await user.click(await screen.findByText("Overnight instructions"));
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

describe("ButlerNightModeSettings unsaved edits", () => {
  const instructions = "Instructions for Butler while you sleep (optional)";
  const fakeCore = (first: ButlerNightMode) => {
    const core = {value: first};
    const request = vi.fn(async (_path: string, init?: {method?: string; body?: string}) => {
      if (init?.method === "POST") core.value = {...core.value, revision: core.value.revision + 1, status: asleep.status};
      if (init?.method === "PUT") {
        const {expected_revision, ...settings} = JSON.parse(init.body!);
        if (expected_revision !== core.value.revision) throw new Error("Night mode changed; reload before saving");
        core.value = {...core.value, ...settings, revision: expected_revision + 1};
      }
      return core.value;
    });
    return {core, request, api: {request} as unknown as ApiClient};
  };

  it("keeps edits across our own sleep toggle and still saves them", async () => {
    const user = userEvent.setup();
    const {core, request, api} = fakeCore(awake);
    render(<ButlerNightModeSettings api={api} />);
    await user.click(await screen.findByText("Overnight instructions"));
    await user.type(await screen.findByLabelText(instructions), "Do not start new projects.");
    await user.click(screen.getByRole("button", {name: "Go to sleep now"}));
    expect(await screen.findByRole("button", {name: "I'm awake"})).toBeVisible();
    // Load, toggle, then the reload that the toggle's event asks for.
    await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
    await act(async () => {});
    expect(screen.getByLabelText(instructions)).toHaveValue("Do not start new projects.");
    await user.click(screen.getByRole("button", {name: "Save night mode"}));
    expect(await screen.findByText(/^Saved\. Night runs/)).toBeVisible();
    expect(core.value.instructions).toBe("Do not start new projects.");
  });

  it("keeps edits but refuses to save over a change made elsewhere", async () => {
    const user = userEvent.setup();
    const {core, request, api} = fakeCore(awake);
    render(<ButlerNightModeSettings api={api} />);
    await user.click(await screen.findByText("Overnight instructions"));
    await user.type(await screen.findByLabelText(instructions), "Mine");
    core.value = {...core.value, end: "05:00", revision: 3};
    act(() => window.dispatchEvent(new Event(BUTLER_NIGHT_MODE_CHANGED_EVENT)));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.getByLabelText(instructions)).toHaveValue("Mine");
    await user.click(screen.getByRole("button", {name: "Save night mode"}));
    expect(await screen.findByText("Night mode changed elsewhere. Reload before saving.")).toBeVisible();
    expect(core.value).toMatchObject({end: "05:00", instructions: ""});
    await user.click(screen.getByRole("button", {name: "Reload"}));
    await waitFor(() => expect(screen.getByLabelText("to")).toHaveValue("05:00"));
    expect(screen.getByLabelText(instructions)).toHaveValue("");
  });
});

describe("ButlerNightToggle", () => {
  const onError = vi.fn();
  beforeEach(() => onError.mockClear());

  it("goes back to awake and reports why when Core never got the change", async () => {
    const user = userEvent.setup();
    const request = vi.fn().mockResolvedValueOnce(awake).mockRejectedValue(new Error("Failed to fetch"));
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} onError={onError} />);
    await user.click(await screen.findByRole("button", {name: "Go to sleep"}));
    expect(await screen.findByRole("button", {name: "Go to sleep"})).toHaveAttribute("aria-pressed", "false");
    await waitFor(() => expect(onError).toHaveBeenLastCalledWith(expect.stringContaining("Going to sleep was not saved. Try again. Failed to fetch")));
    expect(screen.getByRole("button")).toBeEnabled();
  });

  it("clears the failure when Core did apply a change whose answer was lost", async () => {
    const user = userEvent.setup();
    let applied = false;
    const request = vi.fn(async (path: string) => {
      if (path.endsWith("toggle")) { applied = true; throw new Error("Connection lost"); }
      return applied ? asleep : awake;
    });
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} onError={onError} />);
    await user.click(await screen.findByRole("button", {name: "Go to sleep"}));
    await waitFor(() => expect(onError).toHaveBeenCalledTimes(3));
    expect(onError).toHaveBeenLastCalledWith(undefined);
    expect(screen.getByRole("button", {name: /Asleep until/})).toHaveAttribute("aria-pressed", "true");
  });

  it("saves this device's time zone before the first sleep", async () => {
    const user = userEvent.setup();
    const zone = vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({timeZone: "America/New_York"} as Intl.ResolvedDateTimeFormatOptions);
    try {
      expect(deviceTimeZone()).toBe("America/New_York");
      const fresh = {...awake, schedule_enabled: false, revision: 0};
      const request = vi.fn(async (_path: string, init?: {method?: string; body?: string}) => init?.method === "POST" ? asleep : fresh);
      render(<ButlerNightToggle api={{request} as unknown as ApiClient} onError={onError} />);
      await user.click(await screen.findByRole("button", {name: "Go to sleep"}));
      await screen.findByRole("button", {name: /Asleep until/});
      const writes = request.mock.calls.filter(([, init]) => init?.method);
      expect(writes.map(([path]) => path)).toEqual(["butler/night-mode", "butler/night-mode/toggle"]);
      expect(JSON.parse(writes[0][1]!.body!)).toMatchObject({timezone: "America/New_York", expected_revision: 0});
    } finally { zone.mockRestore(); }
  });

  it("shows sleep state and wakes in one tap", async () => {
    const user = userEvent.setup();
    const request = vi.fn().mockResolvedValueOnce(asleep).mockResolvedValueOnce(awake).mockResolvedValue(awake);
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} onError={onError} />);
    const button = await screen.findByRole("button", {name: /Asleep until .*Wake up/});
    expect(button).toHaveAttribute("aria-pressed", "true");
    await user.click(button);
    expect(request).toHaveBeenCalledWith("butler/night-mode/toggle", {method: "POST", body: JSON.stringify({state: "awake"})});
    expect(await screen.findByRole("button", {name: "Go to sleep"})).toHaveAttribute("aria-pressed", "false");
  });

  it("refreshes when Butler or Settings change night mode", async () => {
    const request = vi.fn().mockResolvedValueOnce(awake).mockResolvedValue(asleep);
    render(<ButlerNightToggle api={{request} as unknown as ApiClient} onError={onError} />);
    await screen.findByRole("button", {name: "Go to sleep"});
    act(() => window.dispatchEvent(new Event(BUTLER_NIGHT_MODE_CHANGED_EVENT)));
    expect(await screen.findByRole("button", {name: /Asleep until/})).toBeVisible();
  });
});
