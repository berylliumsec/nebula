import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { checkInPath } from "../api/butlerCheckIns";
import { setTimeZonePreference } from "../state/timeZonePreference";
import { ButlerCheckIns } from "./ButlerCheckIns";

const now = Date.now();
const minutesAgo = (minutes: number) => new Date(now - minutes * 60_000).toISOString();

const blocked = {
  id: "case-1", project: { id: "beta", name: "Beta" }, scope: "project", signal: "goal.blocked", trigger: "immediate",
  status: "needs_attention", title: 'goal "Sample parser run" blocked', result: "Waiting for an operator decision to run the next step",
  summary: "Waiting for an operator decision to run the next step.\n\nApprove or deny it in the chat.", outcome: "Goal step 3 waits.",
  finished_at: minutesAgo(5), check_session_id: "check-chat", source_session: { id: "goal-chat", title: "Sample parser run" },
};
const quiet = {
  id: "case-2", project: { id: "lab", name: "Alpha" }, scope: "nebula", signal: "butler.global_periodic_check", trigger: "periodic",
  status: "resolved", title: "Nebula-wide check", result: "42 working chats, no stalls", summary: "42 working chats, no stalls.", outcome: "",
  finished_at: minutesAgo(30 * 60), check_session_id: null, source_session: null,
};

function client(items = [blocked, quiet]) {
  const requestIfChanged = vi.fn(async (path: string) => {
    const params = new URL(path, "http://core/").searchParams;
    const statuses = params.getAll("status");
    const shown = items.filter((item) => !statuses.length || statuses.includes(item.status));
    return { value: { items: shown, counts: { all: 2, needs_attention: 1, uncertain: 0, resolved: 1, cancelled: 0 }, total: shown.length, days: Number(params.get("days")) }, etag: `"${path}"` };
  });
  return { api: { requestIfChanged } as unknown as ApiClient, requestIfChanged };
}

describe("ButlerCheckIns", () => {
  afterEach(() => setTimeZonePreference("America/New_York"));

  it("lists check results by day and expands one to Butler's reply and its actions", async () => {
    const user = userEvent.setup();
    const { api } = client();
    const openChat = vi.fn();
    const ask = vi.fn();
    render(<ButlerCheckIns api={api} projects={[{ id: "beta", name: "Beta" }, { id: "lab", name: "Alpha" }]} onOpenChat={openChat} onAsk={ask} />);

    const row = await screen.findByRole("button", { name: /Beta · goal "Sample parser run" blocked/ });
    expect(row).toHaveAttribute("aria-expanded", "false");
    expect(within(row).getByText("Needs you")).toBeVisible();
    expect(within(row).getByText("Waiting for an operator decision to run the next step")).toBeVisible();
    expect(screen.getByRole("button", { name: /Nebula-wide · Nebula-wide check/ })).toBeVisible();
    expect(screen.getByRole("button", { name: /^Needs you\s*1$/ })).toBeVisible();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Approve or deny it in the chat.")).toBeVisible();
    expect(screen.getByText("Core: Goal step 3 waits.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Open check chat" }));
    expect(openChat).toHaveBeenCalledWith("check-chat", 'Butler check · goal "Sample parser run" blocked', "beta");
    await user.click(screen.getByRole("button", { name: "Open Sample parser run" }));
    expect(openChat).toHaveBeenLastCalledWith("goal-chat", "Sample parser run", "beta");
    await user.click(screen.getByRole("button", { name: "Ask Butler about this" }));
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ id: "case-1" }));
  });

  it("asks Core for the chosen result, project and window", async () => {
    const user = userEvent.setup();
    const { api, requestIfChanged } = client();
    render(<ButlerCheckIns api={api} projects={[{ id: "beta", name: "Beta" }]} onOpenChat={vi.fn()} onAsk={vi.fn()} />);
    await screen.findByRole("button", { name: /Sample parser run/ });

    await user.click(screen.getByRole("button", { name: /^Needs you\s*1$/ }));
    await waitFor(() => expect(requestIfChanged).toHaveBeenLastCalledWith(checkInPath({ statuses: ["needs_attention"], days: 7, limit: 50 }), undefined, expect.anything()));
    expect(screen.queryByRole("button", { name: /Nebula-wide check/ })).not.toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Check-ins project" }), "beta");
    await user.selectOptions(screen.getByRole("combobox", { name: "Check-ins time window" }), "30");
    await waitFor(() => expect(requestIfChanged).toHaveBeenLastCalledWith(checkInPath({ projectId: "beta", statuses: ["needs_attention"], days: 30, limit: 50 }), undefined, expect.anything()));
  });

  it("shows goal-ID-linked scheduled coverage and missing assessments", async () => {
    const user = userEvent.setup();
    const openChat = vi.fn();
    const scheduled = {
      ...quiet,
      status: "uncertain",
      goal_coverage: {
        total: 2, reviewed: 1, held_excluded: 1, missing_goal_ids: ["goal-2"],
        goals: [
          { goal_id: "goal-1", project_id: "lab", project_name: "Alpha", session_id: "chat-1", title: "Parser research", objective: "Research parser", status: "running", revision: 3, exempted: false,
            review: { verdict: "action_taken", evidence: "Core reports the goal at step 4.", next_step: "Verify the next turn.", observed_status: "running", observed_revision: 4 } },
          { goal_id: "goal-2", project_id: "lab", project_name: "Alpha", session_id: "chat-2", title: "Idle research", objective: "Resume research", status: "paused", revision: 2, exempted: false, review: null },
        ],
      },
    };
    const { api } = client([scheduled]);
    render(<ButlerCheckIns api={api} projects={[{ id: "lab", name: "Alpha" }]} onOpenChat={openChat} onAsk={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /Nebula-wide check/ }));
    expect(screen.getByText(/Goal coverage: 1 of 2 assessed/)).toHaveTextContent("1 held excluded");
    expect(screen.getByText(/Goal coverage: 1 of 2 assessed/)).toHaveTextContent("1 missing");
    await user.click(within(screen.getByRole("region", { name: "Goal coverage" })).getByText("Alpha"));
    expect(screen.getByText("Goal ID: goal-1 · running at snapshot")).toBeVisible();
    expect(screen.getByText("Core reports the goal at step 4.")).toBeVisible();
    expect(screen.getByText("Missing assessment")).toBeVisible();
    await user.click(screen.getAllByRole("button", { name: "Open goal chat" })[0]);
    expect(openChat).toHaveBeenCalledWith("chat-1", "Parser research", "lab");
  });

  it("says when nothing finished and offers a retry when the read fails", async () => {
    const user = userEvent.setup();
    const requestIfChanged = vi.fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ value: { items: [], counts: { all: 0, needs_attention: 0, uncertain: 0, resolved: 0, cancelled: 0 }, total: 0, days: 7 }, etag: '"e"' });
    render(<ButlerCheckIns api={{ requestIfChanged } as unknown as ApiClient} projects={[]} onOpenChat={vi.fn()} onAsk={vi.fn()} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Check-ins could not be read");
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No Butler check finished in the last 7 days.")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("drops older check-ins that arrive after the project filter changed", async () => {
    const user = userEvent.setup();
    const row = (project: string, index: number) => ({ id: `${project}-${index}`, project: { id: project, name: project }, scope: "project", signal: "s", trigger: "periodic", status: "resolved", title: `check ${index}`, result: "", summary: "", outcome: "", finished_at: "2026-12-20T10:00:00Z" });
    const answer = (items: unknown[], total: number) => ({ value: { items, counts: { all: total, needs_attention: 0, uncertain: 0, resolved: total, cancelled: 0 }, total, days: 7 }, etag: '"e"' });
    let finish: () => void = () => undefined;
    const requestIfChanged = vi.fn((path: string) => {
      const query = new URLSearchParams(path.split("?")[1]);
      if (query.get("project_id") === "Beta") return Promise.resolve(answer([row("Beta", 1)], 101));
      if (query.get("offset")) return new Promise((resolve) => { finish = () => resolve(answer([row("Alpha", 100)], 101)); });
      return Promise.resolve(answer(Array.from({ length: Number(query.get("limit")) }, (_, index) => row("Alpha", index)), 101));
    });
    render(<ButlerCheckIns api={{ requestIfChanged } as unknown as ApiClient} projects={[{ id: "Alpha", name: "Alpha" }, { id: "Beta", name: "Beta" }]} onOpenChat={vi.fn()} onAsk={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Show older check-ins (51)" }));
    await user.click(await screen.findByRole("button", { name: "Show older check-ins (1)" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Check-ins project" }), "Beta");
    await screen.findByText("Beta · check 1");
    // The new filter's own button is not held by the dropped read.
    expect(screen.getByRole("button", { name: "Show older check-ins (100)" })).toBeEnabled();
    await act(async () => finish());
    expect(screen.queryByText("Alpha · check 100")).toBeNull();
  });
});
