import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { ButlerModePage } from "./ButlerModePage";

const project = { id: "p1", name: "Sales" };
const at = "2026-12-29T10:00:00Z";
let threads = [{ session_id: "t1", title: "Watch sales", project, state: "idle", updated_at: at }];
const deleteChatSession = vi.fn(async () => { threads = []; });
const brief = { session_id: "goal-chat", title: "Weekly sales", project, state: "idle", backend: "provider", updated_at: at, turn_count: 1, subagent_count: 0, turns: [], files: [],
  goal: { objective: "Summarize", completion_criteria: ["Report"], status: "running", plan: [], turns_used: 1 } };
const api = {
  deleteChatSession,
  listChatMessages: vi.fn(async () => []),
  getPendingChatTurn: vi.fn(async () => null),
  request: vi.fn(async (path: string) => path.endsWith("/monitored-by")
    ? { monitors: threads.map((thread) => ({ id: "m1", session_id: thread.session_id, thread_title: thread.title, status: "active", created_at: at })) }
    : { monitors: [], items: [], revision: 0, paused: false }),
  requestIfChanged: vi.fn(async (path: string) => {
    if (path.includes("/queue")) return { value: { revision: 0, paused: false, items: [] }, etag: '"q"' };
    if (path.startsWith("butler/threads")) return { value: { items: threads }, etag: `"t${threads.length}"` };
    if (path.includes("goal-chat")) return { value: brief, etag: '"c"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  }),
};
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => ({ api, coreState: "online", engagement: project, engagements: [project], providers: [], harnesses: [], resourceStatus: { providers: { state: "ready" }, harnesses: { state: "ready" } }, retryResource: vi.fn(), selectEngagement: vi.fn() }),
}));
vi.mock("../state/ButlerPanelBridge", () => ({ useButlerPanelBridge: () => null }));
vi.mock("../components/DialogSystem", () => ({ useConfirmation: () => vi.fn() }));
vi.mock("../hooks/useCompactLayout", () => ({ useCompactLayout: () => false, isNebulaShell: () => false }));
vi.mock("../components/NebulaVoice", () => ({ MicrophoneIcon: () => null }));
vi.mock("../components/ButlerNightToggle", () => ({ ButlerNightToggle: () => null }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn(), logDiagnostic: vi.fn() }));

it("drops the open goal card's Monitored badge as soon as its thread is deleted", async () => {
  render(<MemoryRouter initialEntries={["/butler?project=p1&chat=goal-chat&thread=t1"]}><ButlerModePage /></MemoryRouter>);
  await screen.findByRole("button", { name: /^Monitored/ }, { timeout: 5_000 });
  await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
  await userEvent.click(screen.getByRole("button", { name: "Delete thread" }));
  await waitFor(() => expect(deleteChatSession).toHaveBeenCalledWith("t1"));
  await waitFor(() => expect(screen.queryByRole("button", { name: /^Monitored/ })).toBeNull());
});
