import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { ButlerChatBrief } from "./ButlerChatBrief";

const wire = {
  session_id: "chat", title: "Weekly sales", project: { id: "p", name: "Sales" }, state: "idle",
  backend: "provider", updated_at: "2026-12-29T10:00:00Z", turn_count: 1, subagent_count: 0, turns: [], files: [],
  goal: { objective: "Summarize", completion_criteria: ["Report"], status: "running", plan: [], turns_used: 1 },
};
const watcher = (thread: string) => ({ id: `m-${thread}`, session_id: thread, thread_title: thread, status: "active", created_at: new Date().toISOString() });

it("clears a removed thread's monitor from the goal card and keeps another thread's", async () => {
  let watching = [watcher("other")];
  const api = {
    requestIfChanged: vi.fn().mockResolvedValue({ value: wire, etag: "1" }),
    request: vi.fn(async () => ({ monitors: watching })),
  } as unknown as ApiClient;
  const none = vi.fn();
  const onMonitor = vi.fn(async () => {
    watching = [watcher("started"), watcher("other")];
    return { threadId: "started", threadTitle: "Started", open: none };
  });
  const brief = (threadRemovals: number) => <ButlerChatBrief api={api} sessionId="chat" threadRemovals={threadRemovals} onMonitor={onMonitor}
    onBack={none} onAsk={none} onOpenChat={none} onOpenTurn={none} onDecide={none} deciding={false} />;
  const { rerender } = render(brief(0));
  fireEvent.click(await screen.findByRole("button", { name: "Monitor" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Tell me when the report is ready." } });
  fireEvent.click(screen.getByRole("button", { name: "Start monitor" }));
  await screen.findByRole("button", { name: /^Monitored.*2 monitors/ });
  expect(screen.getByText(/Butler is monitoring this goal in “Started”/)).toBeInTheDocument();

  watching = [watcher("other")];
  rerender(brief(1));
  await waitFor(() => expect(screen.queryByText(/Butler is monitoring this goal/)).toBeNull());
  expect(screen.getByRole("button", { name: /^Monitored.*Open the Butler thread/ })).toBeInTheDocument();

  watching = [];
  rerender(brief(2));
  await waitFor(() => expect(screen.queryByRole("button", { name: /^Monitored/ })).toBeNull());
});
