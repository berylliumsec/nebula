import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ButlerModePage } from "./ButlerModePage";

const requestIfChanged = vi.fn();
const writeChatGoal = vi.fn();
const getChatGoal = vi.fn();
const confirm = vi.fn();
const listChatMessages = vi.fn(async () => []);
const getPendingChatTurn = vi.fn(async () => null);
const holdChats = vi.fn();
const releaseChats = vi.fn();
const setChatSessionPriority = vi.fn();
const setChatSessionArchived = vi.fn();
const request = vi.fn();
const getChatSession = vi.fn();
const updateChatAssistantConfig = vi.fn();
const api = { getChatSession, updateChatAssistantConfig, request, requestIfChanged, writeChatGoal, getChatGoal, listChatMessages, getPendingChatTurn, setChatSessionPriority, setChatSessionArchived, projectHolds: { holdChats, releaseChats } };
const runtimes = vi.hoisted(() => ({
  status: { providers: { state: "ready" }, harnesses: { state: "ready" } } as Record<string, { state: string }>,
  retryResource: (() => undefined) as (resource: string) => unknown,
  providers: [{ id: "router", name: "OpenRouter", enabled: true, models: ["flash", "pro"], defaultModel: "flash", modelAllowlist: [], permitsSensitiveData: true }],
  harnesses: [{ id: "claude", name: "Claude Code", enabled: true, models: ["opus"], defaultModel: "opus", modelOptions: [{ model: "opus", reasoningEfforts: [{ id: "low", label: "Low" }, { id: "high", label: "High" }], serviceTiers: [] }] }],
}));
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => ({ api, coreState: "online", engagement: undefined, engagements: [], providers: runtimes.providers, harnesses: runtimes.harnesses, resourceStatus: runtimes.status, retryResource: async (resource: string) => runtimes.retryResource(resource), selectEngagement: vi.fn() }),
}));
vi.mock("../state/ButlerPanelBridge", () => ({ useButlerPanelBridge: () => null }));
vi.mock("../components/DialogSystem", () => ({ useConfirmation: () => confirm }));
const layout = vi.hoisted(() => ({ compact: false, shell: false }));
vi.mock("../hooks/useCompactLayout", () => ({ useCompactLayout: () => layout.compact, isNebulaShell: () => layout.shell }));
vi.mock("../components/NebulaVoice", () => ({ MicrophoneIcon: () => null }));
vi.mock("../components/ButlerOversight", () => ({ ButlerOversight: () => null }));
vi.mock("../components/ButlerMemory", () => ({ ButlerMemory: () => null }));
vi.mock("../components/ButlerNightToggle", () => ({ ButlerNightToggle: () => null }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));
vi.mock("../components/structured-result/ProjectSnapshotPanel", () => ({ ProjectSnapshotPanel: ({ projectId, projectName, sessionId, layerClassName, minimized, onClose }: { projectId: string; projectName?: string; sessionId?: string; layerClassName?: string; minimized: boolean; onClose: () => void }) => <div role="dialog" aria-label="Project Snapshot" data-layer={layerClassName}>
  {`${projectName} ${projectId} ${sessionId} ${minimized ? "minimized" : "open"}`}<button type="button" onClick={onClose}>Close Project Snapshot</button>
</div> }));
vi.mock("./ButlerPhoneFiles", () => ({ ButlerPhoneFiles: ({ projectId, openPath }: { projectId: string; openPath?: string }) => <p>{`Phone files ${projectId} ${openPath ?? ""}`}</p> }));
vi.mock("./ButlerProjectsList", () => ({ ButlerProjectsList: ({ onOpenSnapshot }: { onOpenSnapshot: (project: { id: string; name: string }) => void }) => <button type="button" onClick={() => onOpenSnapshot({ id: "p1", name: "Research" })}>Research: open Project Snapshot</button> }));
vi.mock("./ButlerChatBrief", () => ({ ButlerChatBrief: ({ onAsk, asking, onBack, onOpenSnapshot, sessionId, butlerCase }: { onAsk: (value: unknown) => void; asking?: boolean; onBack: () => void; onOpenSnapshot?: (project: { id: string; name: string }) => void; sessionId: string; butlerCase?: { stage: { label: string }; onOpen?: () => void } }) => <>
  <button type="button" onClick={() => onAsk(undefined)}>{asking ? "Added to question" : "Ask Butler about this"}</button>
  <button type="button" onClick={onBack}>Back to board</button>
  {onOpenSnapshot && <button type="button" onClick={() => onOpenSnapshot({ id: "p1", name: "Research" })}>Project Snapshot</button>}
  {butlerCase && <p>{`Brief ${sessionId} · Butler · ${butlerCase.stage.label}${butlerCase.onOpen ? " · opens check" : ""}`}</p>}
</> }));

const research = { id: "p1", name: "Research" };

function wire(title: string, over: Record<string, unknown> = {}) {
  return {
    session_id: title, title, project: research, section: "active", state: "working", backend: "provider", provider_profile_id: "router", model: "flash",
    is_subagent: false, updated_at: "2026-12-06T10:00:00Z", now: "Working", turn_id: "turn-1",
    goal: { objective: "Goal", status: "running", current_step: 0, plan_length: 2, revision: 1 }, ...over,
  };
}

const poll = {
  counts: { active: 3, idle: 0, completed: 0 },
  states: { waiting: 0, working: 3, failed: 0 },
  projects: [{ ...research, counts: { active: 3, idle: 0, completed: 0 } }],
  items: [
    wire("Fuzz parser"),
    wire("Map services", { backend: "harness", provider_profile_id: undefined, harness_profile_id: "claude", model: "opus", turn_id: null, state: "idle", now: "Idle" }),
    wire("Rank binaries", { turn_id: null, state: "idle", now: "Idle" }),
  ],
  next_offset: null,
  truncated: false,
};

beforeEach(() => {
  vi.clearAllMocks();
  layout.compact = false;
  localStorage.clear();
  sessionStorage.clear();
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items: [] }, etag: '"t"' }
    : { value: poll, etag: '"b"' });
  getChatSession.mockImplementation(async (id: string) => id === "Map services"
    ? { id, revision: 2, backend: "harness", harnessProfileId: "claude", model: "opus", assistantConfig: { harnessReasoningEffort: "high" } }
    : { id, revision: 4, backend: "provider", providerId: "router", model: "flash" });
});

const mount = () => render(<MemoryRouter initialEntries={["/butler"]}><Routes><Route path="/butler" element={<ButlerModePage />} /></Routes></MemoryRouter>);

describe("bulk runtime change", () => {
  it("previews old → new per chat, switches each one, and keeps a refused chat selected for Retry", async () => {
    updateChatAssistantConfig.mockImplementation(async (id: string, revision: number) => {
      if (id === "Rank binaries") throw new Error("this provider model is not verified for command tools");
      return { sessionId: id, revision: revision + 1, settings: {}, session: id === "Fuzz parser" ? { pendingRuntimeSwitch: { status: "waiting_for_idle" } } : {} };
    });
    mount();
    const board = await screen.findByRole("region", { name: "Status board" });
    await within(board).findByRole("article", { name: /^Fuzz parser/ });
    await userEvent.click(within(board).getByRole("checkbox", { name: "Select all active goal chats in Research" }));
    await userEvent.click(within(board).getByRole("button", { name: "Runtime" }));
    const panel = screen.getByRole("dialog", { name: "Change runtime" });
    expect(within(panel).getByText("3 chats · 1 harness · 2 provider")).toBeVisible();
    expect(within(panel).getByRole("button", { name: "Switch" })).toBeDisabled();

    await userEvent.click(within(panel).getByRole("radio", { name: "Harness" }));
    expect(within(panel).getByRole("combobox", { name: "Agent" })).toHaveValue("claude");
    expect(within(panel).getByRole("combobox", { name: "Model" })).toHaveValue("opus");
    await userEvent.click(within(panel).getByRole("radio", { name: "Low" }));
    const preview = within(panel).getByRole("list", { name: "Chats that switch" });
    expect(within(preview).getAllByRole("listitem").map((row) => row.textContent)).toEqual([
      "Fuzz parserAfter turnOpenRouter · flash  →  Claude Code · opus · low",
      "Map servicesNowClaude Code · opus  →  Claude Code · opus · low",
      "Rank binariesNowOpenRouter · flash  →  Claude Code · opus · low",
    ]);
    expect(within(panel).getByText(/2 chats move between a provider and a harness/)).toBeVisible();

    await userEvent.click(within(panel).getByRole("button", { name: "Switch 3 chats" }));
    await waitFor(() => expect(screen.getByText(/1 switched · 1 after its turn · 1 failed/)).toBeVisible());
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Fuzz parser", 4, { backend: "harness", profileId: "claude", model: "opus", harnessReasoningEffort: "low" });
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Map services", 2, { harnessReasoningEffort: "low" });
    expect(within(board).getByText("Switches to Claude Code · opus · low when this turn ends")).toBeVisible();
    expect(within(board).getByText("Not switched: this provider model is not verified for command tools")).toHaveAttribute("data-failed", "true");
    // Only the refused chat stays selected, so Retry acts on it alone.
    expect(within(board).getByRole("checkbox", { name: "Select Rank binaries" })).toBeChecked();
    expect(within(board).getByRole("checkbox", { name: "Select Fuzz parser" })).not.toBeChecked();

    updateChatAssistantConfig.mockClear();
    updateChatAssistantConfig.mockImplementation(async (id: string, revision: number) => ({ sessionId: id, revision: revision + 1, settings: {}, session: {} }));
    await userEvent.click(screen.getByRole("button", { name: "Retry 1" }));
    await waitFor(() => expect(updateChatAssistantConfig).toHaveBeenCalledTimes(1));
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Rank binaries", 4, { backend: "harness", profileId: "claude", model: "opus", harnessReasoningEffort: "low" });
  });

  it("says the runtime lists failed to load, not that none is set up, and Retry reads them again", async () => {
    const saved = { providers: runtimes.providers, harnesses: runtimes.harnesses };
    runtimes.providers = [];
    runtimes.harnesses = [];
    runtimes.status = { providers: { state: "failed" }, harnesses: { state: "failed" } };
    const retried: string[] = [];
    runtimes.retryResource = (resource) => { retried.push(resource); };
    try {
      mount();
      const board = await screen.findByRole("region", { name: "Status board" });
      await userEvent.click(await within(board).findByRole("checkbox", { name: "Select Map services" }));
      await userEvent.click(within(board).getByRole("button", { name: "Runtime" }));
      const panel = screen.getByRole("dialog", { name: "Change runtime" });
      expect(within(panel).getByRole("alert")).toHaveTextContent("Couldn't load providers and harnesses.");
      expect(within(panel).queryByText(/set up yet/)).toBeNull();
      await userEvent.click(within(panel).getByRole("button", { name: "Retry loading providers and harnesses" }));
      expect(retried).toEqual(["providers", "harnesses"]);
    } finally {
      Object.assign(runtimes, saved, { status: { providers: { state: "ready" }, harnesses: { state: "ready" } }, retryResource: () => undefined });
    }
  });

  it("Undo puts every switched chat back on its previous runtime", async () => {
    updateChatAssistantConfig.mockImplementation(async (id: string, revision: number) => ({ sessionId: id, revision: revision + 1, settings: {}, session: {} }));
    mount();
    const board = await screen.findByRole("region", { name: "Status board" });
    await userEvent.click(await within(board).findByRole("checkbox", { name: "Select Map services" }));
    await userEvent.click(within(board).getByRole("button", { name: "Runtime" }));
    const panel = screen.getByRole("dialog", { name: "Change runtime" });
    await userEvent.click(within(panel).getByRole("radio", { name: "Provider" }));
    await userEvent.click(within(panel).getByRole("button", { name: "Switch 1 chat" }));
    await waitFor(() => expect(screen.getByText(/^1 switched\./)).toBeVisible());
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Map services", 2, { backend: "provider", profileId: "router", model: "flash" });
    updateChatAssistantConfig.mockClear();
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.getByText(/^1 put back\./)).toBeVisible());
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Map services", 2, { harnessReasoningEffort: "high" });
  });

  it("switches the selected chats' subagent runtime and effort", async () => {
    updateChatAssistantConfig.mockImplementation(async (id: string, revision: number) => ({ sessionId: id, revision: revision + 1, settings: {}, session: {} }));
    mount();
    const board = await screen.findByRole("region", { name: "Status board" });
    await userEvent.click(await within(board).findByRole("checkbox", { name: "Select Map services" }));
    await userEvent.click(within(board).getByRole("button", { name: "Runtime" }));
    const panel = screen.getByRole("dialog", { name: "Change runtime" });
    await userEvent.selectOptions(within(panel).getByRole("combobox", { name: "Subagents" }), "OpenRouter");
    await userEvent.selectOptions(within(panel).getByRole("combobox", { name: "Subagent model" }), "pro");
    await userEvent.selectOptions(within(panel).getByRole("combobox", { name: "Subagent effort" }), "High");
    expect(within(panel).getByText(/Subagents on OpenRouter · pro · high effort/)).toBeVisible();
    await userEvent.click(within(panel).getByRole("button", { name: "Switch 1 chat" }));
    await waitFor(() => expect(screen.getByText(/^1 switched\./)).toBeVisible());
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("Map services", 2, { allowSubagents: true, subagentProviderId: "router", subagentModel: "pro", subagentReasoningEffort: "high" });
  });

  it("opens as a bottom sheet with a collapsed preview on a phone", async () => {
    layout.compact = true;
    mount();
    const card = await screen.findByRole("checkbox", { name: "Select Fuzz parser" });
    await userEvent.click(card);
    // The phone's selection bar keeps one row; the rest open from More actions.
    expect(screen.queryByRole("button", { name: "Runtime" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(screen.getByRole("button", { name: "Runtime" }));
    const panel = screen.getByRole("dialog", { name: "Change runtime" });
    expect(panel).toHaveAttribute("data-compact", "true");
    expect(within(panel).getByRole("button", { name: /Preview/ })).toHaveAttribute("aria-expanded", "false");
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Change runtime" })).toBeNull();
  });
});
