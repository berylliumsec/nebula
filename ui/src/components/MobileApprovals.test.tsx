import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { MobileApprovals } from "./MobileApprovals";

const workspace = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace.value }));
afterEach(cleanup);

it("keeps each card closed until its own decision is answered", async () => {
  const finish: Record<string, () => void> = {};
  const resolveApproval = vi.fn((id: string) => new Promise<void>((resolve) => { finish[id] = resolve; }));
  const approval = (id: string) => ({ id, toolName: id, agentName: "agent", target: "target", risk: "high", arguments: {}, command: ["true"] });
  workspace.value = { approvals: [approval("one"), approval("two")], previewMode: false, resolveApproval };
  render(<MobileApprovals />);
  const reject = (index: number) => screen.getAllByRole("button", { name: /Reject/ })[index];
  const approve = (index: number) => screen.getAllByRole("button", { name: /Approve once/ })[index];

  fireEvent.click(approve(0));
  fireEvent.click(approve(1));
  expect(reject(0)).toBeDisabled();
  expect(reject(1)).toBeDisabled();

  await act(async () => { finish.two(); });
  expect(reject(0)).toBeDisabled();
  expect(reject(1)).toBeEnabled();
});
