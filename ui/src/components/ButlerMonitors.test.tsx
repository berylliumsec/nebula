import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { ChatMessage } from "../api/types";
import { ButlerMonitorsBar, isMonitorWake, MonitorWakeCard, type ButlerMonitorView } from "./ButlerMonitors";

const packet = {
  monitors: [{ monitor_id: "m1", target: "Summarize the weekly sales export", project: "Sales", instruction: "When it writes the report, open it for review.",
    new_activity: [{ title: "Summarize the weekly sales export", status: "running" }] }],
};
const wake: ChatMessage = { role: "user", content: "Monitor check: new activity on Summarize the weekly sales export.",
  metadata: { context_attachments: [{ source_kind: "butler_monitor", source_label: "Butler monitors", text: JSON.stringify(packet) }] } };

function monitor(overrides: Partial<ButlerMonitorView> = {}): ButlerMonitorView {
  return { id: "m1", revision: 2, target_kind: "goal", target_label: "Summarize the weekly sales export", project_label: "Sales",
    instruction: "When it writes the report, open it for review.", until: "done", status: "active", wake_count: 1, waiting: false,
    last_checked_at: null, last_note: "No report yet.", last_error: "", created_at: new Date(Date.now() - (3 * 60 + 12) * 60_000 - 30_000).toISOString(), ...overrides };
}

describe("Butler monitors", () => {
  it("shows Core's wake as a monitor card, not an operator message", () => {
    expect(isMonitorWake(wake)).toBe(true);
    expect(isMonitorWake({ role: "user", content: "Hello" })).toBe(false);
    render(<MonitorWakeCard message={wake} />);
    fireEvent.click(screen.getByText(wake.content));
    expect(screen.getByText(/1 goal:/)).toBeTruthy();
    expect(screen.getByText(packet.monitors[0].instruction)).toBeTruthy();
  });

  it("shows Core's follow-through check as a card listing the promised steps", () => {
    const check: ChatMessage = { role: "user", content: "Follow-through check: your last reply promised a step.",
      metadata: { context_attachments: [{ source_kind: "butler_monitor", source_label: "Butler monitors",
        text: JSON.stringify({ monitors: [], promises: ["I'll run the independent review again."] }) }] } };
    expect(isMonitorWake(check)).toBe(true);
    render(<MonitorWakeCard message={check} />);
    expect(screen.getByLabelText("Follow-through check")).toBeTruthy();
    expect(screen.getByText("I'll run the independent review again.")).toBeTruthy();
  });

  it("lists active monitors and stops one at its saved revision", async () => {
    let monitors = [monitor()];
    const request = vi.fn(async (path: string, init?: { method?: string; body?: string }) => {
      if (init?.method === "PATCH") {
        expect(path).toBe("chat/sessions/butler/butler-monitors/m1");
        expect(JSON.parse(init.body ?? "{}")).toEqual({ expected_revision: 2, action: "cancel" });
        monitors = [];
        return {};
      }
      expect(path).toBe("chat/sessions/butler/butler-monitors?include_ended=true");
      return { monitors };
    });
    const api = { request } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    render(<ButlerMonitorsBar api={api} sessionId="butler" creating={false} onCreatingChange={() => undefined} />);
    fireEvent.click(await screen.findByRole("button", { name: "1 active monitor, watching for 3h 12m" }));
    expect(screen.getByText("Last: No report yet.")).toBeTruthy();
    expect(screen.getByText("Watching for 3h 12m")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Stop monitor on Summarize the weekly sales export" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "1 active monitor, watching for 3h 12m" })).toBeNull());
  });

  it("starts a monitor on a chosen goal from the picker", async () => {
    const posts: Record<string, unknown>[] = [];
    const request = vi.fn(async (path: string, init?: { method?: string; body?: string }) => {
      if (path.endsWith("/targets")) return { project_id: "p", projects: [
        { project_id: "p", name: "Operations", sub_project: false, goals: [] },
        { project_id: "sales", name: "Sales", sub_project: true, goals: [{ goal_id: "g1", title: "Summarize the weekly sales export", status: "running" }] },
      ] };
      if (init?.method === "POST") { posts.push(JSON.parse(init.body ?? "{}")); return monitor(); }
      return { monitors: posts.length ? [monitor()] : [] };
    });
    const api = { request } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    const onCreatingChange = vi.fn();
    render(<ButlerMonitorsBar api={api} sessionId="butler" creating onCreatingChange={onCreatingChange} />);
    fireEvent.click(await screen.findByRole("radio", { name: /^Summarize the weekly sales export/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "What should Butler watch for, and do?" }), { target: { value: "Tell me when the report exists." } });
    fireEvent.click(screen.getByRole("button", { name: "Start monitor" }));
    await waitFor(() => expect(onCreatingChange).toHaveBeenCalledWith(false));
    expect(posts[0]).toMatchObject({ goal: "g1", instruction: "Tell me when the report exists.", until: "done" });
    expect(String(posts[0].request_key)).toMatch(/^monitor-/);
  });
});

describe("Goal card monitor form", () => {
  it("starts a monitor with the operator's instruction and keeps it open with Core's error", async () => {
    const { GoalMonitorForm } = await import("./ButlerMonitors");
    const onStart = vi.fn()
      .mockRejectedValueOnce(new Error("Core is restarting."))
      .mockResolvedValueOnce(undefined);
    render(<GoalMonitorForm goalTitle="Summarize the weekly sales export" onStart={onStart} onClose={() => undefined} />);
    const start = screen.getByRole("button", { name: "Start monitor" });
    expect((start as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByRole("textbox", { name: "What should Butler watch for, and do?" }), { target: { value: "Tell me when the report exists." } });
    fireEvent.click(screen.getByRole("radio", { name: "Until the goal ends" }));
    fireEvent.click(start);
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByText("Core is restarting.")).toBeTruthy();
    fireEvent.click(start);
    await waitFor(() => expect(onStart).toHaveBeenCalledTimes(2));
    expect(onStart).toHaveBeenLastCalledWith("Tell me when the report exists.", "target_ends", { wake_on: ["status", "step", "blocked", "completion", "evidence", "subgoals", "stalled", "needs_you"], reply_interval_minutes: 10 });
  });
});

describe("Monitor timer", () => {
  it("formats how long a monitor has watched", async () => {
    const { formatWatching, watchedMs } = await import("./ButlerMonitors");
    expect(formatWatching(20_000)).toBe("<1m");
    expect(formatWatching(42 * 60_000)).toBe("42m");
    expect(formatWatching((3 * 60 + 12) * 60_000)).toBe("3h 12m");
    expect(formatWatching((52 * 60) * 60_000)).toBe("2d 4h");
    expect(watchedMs({ created_at: "2026-12-10T10:00:00Z", ended_at: "2026-12-12T14:00:00Z" }, Date.parse("2026-12-13T00:00:00Z"))).toBe(52 * 3_600_000);
    expect(watchedMs({ created_at: null }, 0)).toBeUndefined();
  });

  it("freezes an ended monitor's time in the list", async () => {
    const monitors = [monitor(), monitor({ id: "m2", status: "done", target_label: "Quarterly close", created_at: "2026-12-10T10:00:00Z", ended_at: "2026-12-12T14:00:00Z", wake_count: 31, last_note: "Report opened for review." })];
    const api = { request: vi.fn(async () => ({ monitors })) } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    render(<ButlerMonitorsBar api={api} sessionId="butler" creating={false} onCreatingChange={() => undefined} />);
    fireEvent.click(await screen.findByRole("button", { name: /^1 active monitor/ }));
    expect(screen.getByText("Ended")).toBeTruthy();
    expect(screen.getByText(/Done · watched for 2d 4h · 31 checks/)).toBeTruthy();
  });

  it("badges a goal card with its monitor's time and opens that thread", async () => {
    const { GoalMonitoredBadge } = await import("./ButlerMonitors");
    const request = vi.fn(async (path: string) => {
      expect(path).toBe("chat/sessions/goal-chat/monitored-by");
      return { monitors: [{ ...monitor(), session_id: "butler-thread", thread_title: "Monitor: Summarize the weekly sales export" }] };
    });
    const onOpenThread = vi.fn();
    render(<GoalMonitoredBadge api={{ request } as never} goalSessionId="goal-chat" onOpenThread={onOpenThread} />);
    fireEvent.click(await screen.findByRole("button", { name: /^Monitored · 3h 12m/ }));
    expect(onOpenThread).toHaveBeenCalledWith("butler-thread");
  });

  it("drops the chip once Core says the thread is gone, but not when Core is unreachable", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const request = vi.fn<(path: string) => Promise<unknown>>().mockResolvedValueOnce({ monitors: [monitor()] })
        .mockRejectedValueOnce(new TypeError("Failed to fetch"))
        .mockRejectedValue(new ApiError("Butler thread not found", 422));
      render(<ButlerMonitorsBar api={{ request } as never} sessionId="butler" creating={false} onCreatingChange={() => undefined} />);
      await screen.findByRole("button", { name: /^1 active monitor/ });
      await act(() => vi.advanceTimersByTimeAsync(15_000));
      expect(request).toHaveBeenCalledTimes(2);
      expect(screen.getByRole("button", { name: /^1 active monitor/ })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(15_000));
      expect(screen.queryByRole("button", { name: /^1 active monitor/ })).toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it("shows no badge when nothing watches the goal", async () => {
    const { GoalMonitoredBadge } = await import("./ButlerMonitors");
    const request = vi.fn(async () => ({ monitors: [] }));
    const { container } = render(<GoalMonitoredBadge api={{ request } as never} goalSessionId="goal-chat" />);
    await waitFor(() => expect(request).toHaveBeenCalled());
    expect(container.querySelector("button")).toBeNull();
  });
});

describe("Monitor events", () => {
  it("starts a monitor with the events the operator picked", async () => {
    const { GoalMonitorForm } = await import("./ButlerMonitors");
    const onStart = vi.fn(async () => undefined);
    render(<GoalMonitorForm goalTitle="Sales" onStart={onStart} onClose={() => undefined} />);
    fireEvent.change(screen.getByPlaceholderText(/When it writes the report/), { target: { value: "Tell me when it is blocked." } });
    expect((screen.getByRole("checkbox", { name: "Every reply" }) as HTMLInputElement).checked).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: "Next plan step" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Every reply" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Reply interval" }), { target: { value: "30" } });
    fireEvent.click(screen.getByRole("button", { name: "Start monitor" }));
    await waitFor(() => expect(onStart).toHaveBeenCalled());
    const [, , events] = onStart.mock.calls[0] as unknown as [string, string, { wake_on: string[]; reply_interval_minutes: number }];
    expect(events.wake_on).not.toContain("step");
    expect(events.wake_on).toContain("replies");
    expect(events.reply_interval_minutes).toBe(30);
  });

  it("summarizes a monitor's events in the list", async () => {
    const { eventsSummary } = await import("./ButlerMonitors");
    expect(eventsSummary(undefined)).toBe("Wakes on key goal events");
    expect(eventsSummary(["blocked", "needs_you"])).toBe("Wakes on blocked, needs you");
  });

  it("keeps an edit open on one monitor while another one saves", async () => {
    let finish: () => void = () => undefined;
    const request = vi.fn((_path: string, init?: { method?: string }) => init?.method === "PATCH"
      ? new Promise((resolve) => { finish = () => resolve({}); })
      : Promise.resolve({ monitors: [monitor({ id: "a", target_label: "Alpha" }), monitor({ id: "b", target_label: "Beta" })] }));
    const api = { request } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    render(<ButlerMonitorsBar api={api} sessionId="butler" creating={false} onCreatingChange={() => undefined} />);
    fireEvent.click(await screen.findByRole("button", { name: /2 active monitors/ }));
    fireEvent.click(screen.getByRole("button", { name: "Edit monitor on Alpha" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit monitor on Beta" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Monitor instruction" }), { target: { value: "New Beta instruction" } });
    await act(async () => finish());
    expect(screen.getByRole("textbox", { name: "Monitor instruction" })).toHaveValue("New Beta instruction");
    // Its own save still closes it.
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await act(async () => finish());
    expect(screen.queryByRole("textbox", { name: "Monitor instruction" })).toBeNull();
  });

  it("saves a monitor edit without a form nested in the composer's form", async () => {
    const request = vi.fn((_path: string, _init?: { method?: string }) => Promise.resolve({ monitors: [monitor({ id: "a", target_label: "Alpha" })] }));
    const api = { request } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    const { container } = render(<form><ButlerMonitorsBar api={api} sessionId="butler" creating={false} onCreatingChange={() => undefined} /></form>);
    fireEvent.click(await screen.findByRole("button", { name: /1 active monitor/ }));
    fireEvent.click(screen.getByRole("button", { name: "Edit monitor on Alpha" }));
    // Browsers stop a nested form's submit before React sees it, then reload the page.
    expect(container.querySelector("form form")).toBeNull();
    // Enter on a checkbox would otherwise submit the composer around it.
    expect(fireEvent.keyDown(screen.getByRole("checkbox", { name: "Next plan step" }), { key: "Enter" })).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(request.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true));
  });

  it("does not show one thread's failed monitor change in the next thread", async () => {
    let fail: () => void = () => undefined;
    const request = vi.fn((path: string, init?: { method?: string }) => init?.method === "PATCH"
      ? new Promise((_resolve, reject) => { fail = () => reject(new Error("Monitor change refused")); })
      : Promise.resolve({ monitors: path.includes("/one/") ? [monitor({ target_label: "Alpha" })] : [] }));
    const api = { request } as unknown as Parameters<typeof ButlerMonitorsBar>[0]["api"];
    const bar = (sessionId: string) => <ButlerMonitorsBar api={api} sessionId={sessionId} creating={false} onCreatingChange={() => undefined} />;
    const view = render(bar("one"));
    fireEvent.click(await screen.findByRole("button", { name: /1 active monitor/ }));
    fireEvent.click(screen.getByRole("button", { name: "Stop monitor on Alpha" }));
    view.rerender(bar("two"));
    await act(async () => fail());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
