import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { ButlerChatBrief } from "./ButlerChatBrief";

vi.mock("../components/ButlerMonitors", () => ({ GoalMonitoredBadge: () => null, GoalMonitorForm: () => null }));

const wire = (goal: Record<string, unknown>) => ({
  session_id: "chat", title: "Triage crashes", project: { id: "p", name: "Research" }, state: "idle",
  backend: "provider", updated_at: "2026-12-24T10:00:00Z", turn_count: 1, subagent_count: 0, turns: [], files: [],
  goal: { objective: "Triage", completion_criteria: ["Ranked"], status: "blocked", plan: [], turns_used: 1, blocked_reason: "Host unreachable", ...goal },
});
const show = (goal: Record<string, unknown>, extra = {}) => {
  const api = { requestIfChanged: vi.fn().mockResolvedValue({ value: wire(goal), etag: "1" }), ...extra } as unknown as ApiClient;
  const none = vi.fn();
  return render(<ButlerChatBrief api={api} sessionId="chat" onBack={none} onAsk={none} onOpenChat={none} onOpenTurn={none} onDecide={none} deciding={false} />);
};

it("edits a blocked goal's reason from the brief", async () => {
  const editChatGoalBlockReason = vi.fn().mockResolvedValue({ operatorBlockReason: { text: "Restarting it", author: "operator" } });
  show({}, { editChatGoalBlockReason });
  fireEvent.click(await screen.findByRole("button", { name: "Edit blocked reason" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Blocked reason" }), { target: { value: "Restarting it" } });
  fireEvent.click(screen.getByRole("button", { name: "Save reason" }));
  await waitFor(() => expect(editChatGoalBlockReason).toHaveBeenCalledWith("chat", "Host unreachable", "Restarting it"));
  expect(await screen.findByText("Restarting it")).toBeInTheDocument();
});

it("offers no reason editor while a completion awaits review", async () => {
  show({ awaiting_completion_review: true });
  expect(await screen.findByText("Host unreachable")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Edit blocked reason" })).toBeNull();
});
