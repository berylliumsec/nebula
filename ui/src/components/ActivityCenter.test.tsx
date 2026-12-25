import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { ActivityCenter } from "./ActivityCenter";

const workspace = vi.hoisted(() => ({
  engagement: { id: "project-1", name: "Synthetic project" },
  approvals: [] as unknown[],
  previewMode: false,
  resolveApproval: vi.fn(),
}));
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
  useWorkspaceMissions: () => ({ streamState: "connected" }),
  useWorkspaceEvents: () => [],
}));

const approval = (id: string) => ({
  id, engagementId: "project-1", origin: "chat", title: `Run ${id}`, toolName: `Run ${id}`, summary: `Run ${id}`,
  rationale: "Synthetic", risk: "local_write", arguments: { name: id }, target: "local", requestedAt: "2026-12-25T00:00:00Z",
  createdAt: "2026-12-25T00:00:00Z", expectedEffects: [], argumentEditing: true, status: "pending",
});

it("keeps another review and its edit open when an earlier decision is recorded", async () => {
  workspace.approvals = [approval("one"), approval("two")];
  let answer!: () => void;
  workspace.resolveApproval.mockImplementationOnce(() => new Promise<void>((done) => { answer = done; }));
  const user = userEvent.setup();
  render(<MemoryRouter><ActivityCenter open onClose={() => {}} view="approvals" onViewChange={() => {}} /></MemoryRouter>);
  const review = async (index: number) => user.click(screen.getAllByRole("button", { name: /review/i }).filter((item) => !/close/i.test(item.getAttribute("aria-label") ?? ""))[index]);

  await review(0);
  await user.click(screen.getByRole("button", { name: "Approve once" }));
  await user.click(screen.getByRole("button", { name: "Close approval review" }));
  await review(1);
  const dialog = screen.getByRole("dialog", { name: /two/i });
  await user.click(within(dialog).getByRole("button", { name: /edit/i }));
  await user.type(within(dialog).getByRole("textbox"), " ");
  await act(async () => { answer(); });

  expect(within(screen.getByRole("dialog", { name: /two/i })).getByRole("textbox")).toHaveValue(`${JSON.stringify({ name: "two" }, null, 2)} `);
});
