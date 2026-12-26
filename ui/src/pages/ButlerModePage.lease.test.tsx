import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { ButlerModePage } from "./ButlerModePage";

const holdProjectView = vi.fn(async () => ({ renewAfterSeconds: 60, runtime: { state: "ready" } }));
const releaseProjectView = vi.fn(async () => undefined);
const api = {
  holdProjectView, releaseProjectView,
  projectRuntime: { holdingView: vi.fn(), viewRuntime: vi.fn(), releasedView: vi.fn(), nudge: vi.fn() },
  request: vi.fn(async () => ({ items: [] })), requestIfChanged: vi.fn(async () => undefined), projectHolds: {},
};
const project = { id: "p1", name: "Research", status: "active" };
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => ({ api, coreState: "online", engagement: project, engagements: [project], providers: [], harnesses: [], resourceStatus: { providers: { state: "ready" }, harnesses: { state: "empty" } }, retryResource: vi.fn(), selectEngagement: vi.fn() }),
}));
vi.mock("../state/ButlerPanelBridge", () => ({ useButlerPanelBridge: () => null }));
vi.mock("../components/DialogSystem", () => ({ useConfirmation: () => vi.fn() }));
vi.mock("../hooks/useCompactLayout", () => ({ useCompactLayout: () => false, isNebulaShell: () => false }));
vi.mock("../components/NebulaVoice", () => ({ MicrophoneIcon: () => null }));
vi.mock("../components/ButlerOversight", () => ({ ButlerOversight: () => <p>Oversight content</p> }));
vi.mock("../components/ButlerMemory", () => ({ ButlerMemory: () => <p>Memory content</p> }));
vi.mock("../components/ButlerNightToggle", () => ({ ButlerNightToggle: () => null }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));

beforeEach(() => { holdProjectView.mockClear(); releaseProjectView.mockClear(); });

it("tells Core an idle project is on screen only in sections its worker answers", async () => {
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/butler?section=memory"]}><ButlerModePage /></MemoryRouter>);
  expect(await screen.findByText("Memory content")).toBeVisible();
  expect(holdProjectView).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Oversight" }));
  expect(await screen.findByText("Oversight content")).toBeVisible();
  await waitFor(() => expect(holdProjectView).toHaveBeenCalledWith("p1", expect.any(String), expect.anything()));
  await user.click(screen.getByRole("button", { name: "Memory" }));
  await waitFor(() => expect(releaseProjectView).toHaveBeenCalledWith("p1", expect.any(String)));
});
