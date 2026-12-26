import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ButlerModePage } from "./ButlerModePage";
import { ApiError } from "../api/client";
import butlerModeCss from "./ButlerModePage.module.css?raw";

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
const getChatSession = vi.fn();
const renameChatSession = vi.fn();
const request = vi.fn();
const api = { getChatSession, renameChatSession, request, requestIfChanged, writeChatGoal, getChatGoal, listChatMessages, getPendingChatTurn, setChatSessionPriority, setChatSessionArchived, projectHolds: { holdChats, releaseChats } };
vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => ({ api, coreState: "online", engagement: undefined, engagements: [], providers: [], harnesses: [], resourceStatus: { providers: { state: "ready" }, harnesses: { state: "empty" } }, retryResource: vi.fn(), selectEngagement: vi.fn() }),
}));
vi.mock("../state/ButlerPanelBridge", () => ({ useButlerPanelBridge: () => null }));
vi.mock("../components/DialogSystem", () => ({ useConfirmation: () => confirm }));
const layout = vi.hoisted(() => ({ compact: false, shell: false }));
vi.mock("../hooks/useCompactLayout", () => ({ useCompactLayout: () => layout.compact, isNebulaShell: () => layout.shell }));
vi.mock("../components/NebulaVoice", () => ({ MicrophoneIcon: () => null }));
vi.mock("../components/ButlerOversight", () => ({ ButlerOversight: () => null }));
vi.mock("../components/ButlerMemory", () => ({ ButlerMemory: () => null }));
vi.mock("../components/ButlerNightToggle", () => ({ ButlerNightToggle: ({ onError }: { onError: (message?: string) => void }) => <button type="button" onClick={() => onError("Going to sleep was not saved. Try again. Core refused")}>Night toggle</button> }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));
vi.mock("../components/structured-result/ProjectSnapshotPanel", () => ({ ProjectSnapshotPanel: ({ projectId, projectName, sessionId, layerClassName, minimized, onClose }: { projectId: string; projectName?: string; sessionId?: string; layerClassName?: string; minimized: boolean; onClose: () => void }) => <div role="dialog" aria-label="Project Snapshot" data-layer={layerClassName}>
  {`${projectName} ${projectId} ${sessionId} ${minimized ? "minimized" : "open"}`}<button type="button" onClick={onClose}>Close Project Snapshot</button>
</div> }));
vi.mock("./ButlerPhoneFiles", () => ({ ButlerPhoneFiles: ({ projectId, openPath }: { projectId: string; openPath?: string }) => <p>{`Phone files ${projectId} ${openPath ?? ""}`}</p> }));
vi.mock("./ButlerProjectsList", () => ({ ButlerProjectsList: ({ onOpenSnapshot }: { onOpenSnapshot: (project: { id: string; name: string }) => void }) => <button type="button" onClick={() => onOpenSnapshot({ id: "p1", name: "Research" })}>Research: open Project Snapshot</button> }));
vi.mock("./ButlerChatBrief", () => ({ ButlerChatBrief: ({ onAsk, asking, onBack, onOpenSnapshot, sessionId, butlerCase, proposalActions }: { onAsk: (value: unknown) => void; asking?: boolean; onBack: () => void; onOpenSnapshot?: (project: { id: string; name: string }) => void; sessionId: string; proposalActions?: React.ReactNode; butlerCase?: { stage: { label: string }; onOpen?: () => void } }) => <>
  <button type="button" onClick={() => onAsk(undefined)}>{asking ? "Added to question" : "Ask Butler about this"}</button>
  <button type="button" onClick={onBack}>Back to board</button>
  {onOpenSnapshot && <button type="button" onClick={() => onOpenSnapshot({ id: "p1", name: "Research" })}>Project Snapshot</button>}
  {butlerCase && <p>{`Brief ${sessionId} · Butler · ${butlerCase.stage.label}${butlerCase.onOpen ? " · opens check" : ""}`}</p>}
  {proposalActions}
</> }));

const research = { id: "p1", name: "Research" };
const bounty = { id: "p2", name: "Bounty" };

function wire(title: string, project: { id: string; name: string }, section: string, state: string, goalStatus: string, now?: string) {
  return {
    session_id: title, title, project, section, state, backend: "provider", model: "model", is_subagent: false,
    updated_at: "2026-11-20T10:00:00Z", now: now ?? null,
    goal: { objective: "Goal", status: goalStatus, current_step: 0, plan_length: 2, revision: 1 },
  };
}

const poll = {
  counts: { active: 2, idle: 1, completed: 2 },
  states: { waiting: 1, working: 1, failed: 0 },
  projects: [
    { ...bounty, counts: { active: 1, idle: 0, completed: 0 } },
    { ...research, counts: { active: 1, idle: 1, completed: 2 } },
  ],
  items: [
    wire("Install driver", bounty, "active", "waiting", "running", "Approve run_command: make install"),
    wire("Fuzz parser", research, "active", "working", "running", "Working"),
    wire("Paused triage", research, "idle", "idle", "paused", "Paused"),
  ],
  next_offset: null,
  truncated: false,
};
const completedPage = {
  ...poll,
  states: null,
  items: [
    wire("Old sweep", research, "completed", "idle", "completed", "Completed"),
    wire("Dropped idea", research, "completed", "idle", "cancelled", "Cancelled"),
  ],
};

beforeEach(() => {
  vi.clearAllMocks();
  layout.compact = false;
  layout.shell = false;
  localStorage.clear();
  sessionStorage.clear();
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    if (path.includes("section=completed")) return { value: completedPage, etag: '"c"' };
    return { value: poll, etag: '"b"' };
  });
});

const mount = () => render(<MemoryRouter initialEntries={["/butler"]}><ButlerModePage /></MemoryRouter>);

it("selects every available thread from the rail and clears them together", async () => {
  const items = [
    { session_id: "one", title: "First answer", project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" },
    { session_id: "two", title: "Second answer", project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" },
    { session_id: "running", title: "Still answering", project: bounty, state: "working", updated_at: "2026-11-20T10:00:00Z" },
  ];
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items }, etag: '"threads"' }
    : { value: poll, etag: '"board"' });
  mount();
  const rail = await screen.findByRole("navigation", { name: "Butler threads" });
  const all = within(rail).getByRole("checkbox", { name: "Select all available threads" });
  const first = within(rail).getByRole("checkbox", { name: "Select First answer" });
  const second = within(rail).getByRole("checkbox", { name: "Select Second answer" });
  const running = within(rail).getByRole("checkbox", { name: "Select Still answering" });
  expect(all).not.toBeChecked();
  expect(running).toBeDisabled();
  await userEvent.click(first);
  expect((all as HTMLInputElement).indeterminate).toBe(true);
  await userEvent.click(all);
  expect(first).toBeChecked();
  expect(second).toBeChecked();
  expect(running).not.toBeChecked();
  expect(all).toBeChecked();
  expect(within(rail).getByRole("group", { name: "Selected threads" })).toHaveTextContent("2 selected");
  await userEvent.click(all);
  expect(first).not.toBeChecked();
  expect(second).not.toBeChecked();
  expect(within(rail).queryByRole("group", { name: "Selected threads" })).toBeNull();
});

it("renames the open thread, keeps Butler's later name out, and keeps the old name when Core refuses", async () => {
  const items = [{ session_id: "t1", title: "Summarize the board", project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" }];
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items }, etag: `"${items[0].title}"` }
    : { value: poll, etag: '"board"' });
  getChatSession.mockResolvedValue({ id: "t1", title: "Summarize the board", revision: 4 });
  // Butler named the thread between the read and the write; the retry carries the new revision.
  renameChatSession
    .mockRejectedValueOnce(Object.assign(Object.create(ApiError.prototype) as ApiError, { message: "revision changed", status: 409 }))
    .mockImplementationOnce(async (_id: string, body: { title: string }) => { items[0] = { ...items[0], title: body.title }; return { id: "t1", title: body.title, revision: 6 }; })
    .mockRejectedValueOnce(new Error("Core is busy."));
  render(<MemoryRouter initialEntries={["/butler?thread=t1"]}><ButlerModePage /></MemoryRouter>);
  const thread = await screen.findByRole("region", { name: "Thread: Summarize the board" });
  await userEvent.click(within(thread).getByRole("button", { name: "Rename thread" }));
  const field = within(thread).getByRole("textbox", { name: "Thread name" });
  expect(field).toHaveValue("Summarize the board");
  await userEvent.clear(field);
  await userEvent.type(field, "  Board   summary {Enter}");
  await within(thread).findByRole("heading", { name: "Board summary" });
  expect(renameChatSession).toHaveBeenCalledTimes(2);
  expect(renameChatSession).toHaveBeenLastCalledWith("t1", { title: "Board summary", expectedRevision: 4 });
  expect(within(screen.getByRole("navigation", { name: "Butler threads" })).getByText("Board summary")).toBeVisible();

  // Escape leaves the name as it was.
  await userEvent.click(within(thread).getByRole("button", { name: "Rename thread" }));
  await userEvent.type(within(thread).getByRole("textbox", { name: "Thread name" }), " draft{Escape}");
  expect(within(thread).getByRole("heading", { name: "Board summary" })).toBeVisible();
  expect(renameChatSession).toHaveBeenCalledTimes(2);

  // A refusal keeps the field open with Core's reason.
  await userEvent.click(within(thread).getByRole("button", { name: "Rename thread" }));
  await userEvent.type(within(thread).getByRole("textbox", { name: "Thread name" }), " v2");
  await userEvent.click(within(thread).getByRole("button", { name: "Save name" }));
  expect(await within(thread).findByText("Core is busy. The name is unchanged.")).toHaveAttribute("role", "alert");
  expect(within(thread).getByRole("textbox", { name: "Thread name" })).toHaveValue("Board summary v2");
});

it("a slow rename does not close the name field opened since on another thread", async () => {
  const items = ["t1", "t2"].map((id) => ({ session_id: id, title: `Thread ${id}`, project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" }));
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items }, etag: '"threads"' }
    : { value: poll, etag: '"board"' });
  getChatSession.mockImplementation(async (id: string) => ({ id, title: `Thread ${id}`, revision: 1 }));
  let finish!: (value: unknown) => void;
  renameChatSession.mockReset().mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  render(<MemoryRouter initialEntries={["/butler?thread=t1"]}><ButlerModePage /></MemoryRouter>);
  const first = await screen.findByRole("region", { name: "Thread: Thread t1" });
  await userEvent.click(within(first).getByRole("button", { name: "Rename thread" }));
  await userEvent.type(within(first).getByRole("textbox", { name: "Thread name" }), " renamed{Enter}");
  await waitFor(() => expect(renameChatSession).toHaveBeenCalledTimes(1));
  await userEvent.click(within(screen.getByRole("navigation", { name: "Butler threads" })).getByRole("button", { name: /^Thread t2/ }));
  const second = await screen.findByRole("region", { name: "Thread: Thread t2" });
  await userEvent.click(within(second).getByRole("button", { name: "Rename thread" }));
  await userEvent.type(within(second).getByRole("textbox", { name: "Thread name" }), " typed");
  await act(async () => { finish({ id: "t1", title: "Thread t1 renamed", revision: 2 }); await new Promise((resolve) => setTimeout(resolve, 50)); });
  expect(within(second).getByRole("textbox", { name: "Thread name" })).toHaveValue("Thread t2 typed");
});

it("marks a thread Butler never answered as not answered, and says so when opened", async () => {
  const items = [
    { session_id: "refused", title: "what is the status of this goal?", project: bounty, state: "idle", answered: false, updated_at: "2026-11-20T10:00:00Z" },
    { session_id: "done", title: "Which chats need me?", project: bounty, state: "idle", answered: true, updated_at: "2026-11-20T10:00:00Z" },
  ];
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items }, etag: '"threads"' }
    : { value: poll, etag: '"board"' });
  mount();
  const rail = await screen.findByRole("navigation", { name: "Butler threads" });
  const refused = await within(rail).findByRole("button", { name: /what is the status of this goal\?/ });
  expect(refused).toHaveTextContent("Not answered");
  expect(within(rail).getByRole("button", { name: /Which chats need me\?/ })).toHaveTextContent("Answered");
  await userEvent.click(refused);
  expect(await screen.findByText("Butler never received this question. Ask it again below.")).toHaveAttribute("role", "status");
});

it("shows a goal a model refusal paused with its own badge and count", async () => {
  const refused = wire("Refused triage", research, "idle", "idle", "paused", "Model refusal (2): needs operator review");
  const reason = "Model refusal (category-a) on Model X in turn t1: needs operator review";
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [...poll.items, { ...refused, goal: { ...refused.goal, model_refusal: { paused: true, count: 2, reason } } }] }, etag: '"r"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const card = await within(board).findByRole("article", { name: "Refused triage: Model refusal, Idle" });
  const badge = within(card).getByText("Model refusal · 2");
  expect(badge).toHaveAttribute("data-paused", "true");
  expect(badge).toHaveAttribute("title", reason);
  expect(within(card).getByText("Model refusal (2): needs operator review")).toBeVisible();
  // Other paused goals carry no refusal badge.
  const paused = within(board).getByRole("article", { name: "Paused triage: Paused, Idle" });
  expect(within(paused).queryByText(/Model refusal/)).toBeNull();
});

it("shows the plan step being worked on, not the number of turns", async () => {
  const planned = wire("Planned", research, "active", "working", "running");
  const unplanned = wire("Unplanned", research, "active", "working", "running");
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [
      { ...planned, goal: { ...planned.goal, current_step: 12, plan_length: 5, active_plan_index: 1 } },
      { ...unplanned, goal: { ...unplanned.goal, current_step: 12, plan_length: 0, active_plan_index: null } },
    ] }, etag: '"s"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  expect(await within(board).findByText(/^Goal 2\/5 · running/)).toBeVisible();
  expect(within(board).getByText(/^Goal · running/)).toBeVisible();
});

it("groups goal chats by project into Active, Idle and a collapsed Completed", async () => {
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const working = await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  expect(working.querySelector("[data-section]")).toHaveAttribute("data-section", "active");
  const paused = within(board).getByRole("article", { name: "Paused triage: Paused, Idle" });
  expect(paused.querySelector("[data-section]")).toHaveAttribute("data-section", "idle");
  expect(within(paused).getByText("Paused")).toBeVisible();
  // "Needs you" stands out within Active.
  const waiting = within(board).getByRole("article", { name: "Install driver: Needs you, Active" });
  expect(within(waiting).getByText("Approve run_command: make install")).toHaveAttribute("data-state", "waiting");

  // Projects needing the operator lead; each header counts goals by section.
  const heads = within(board).getAllByRole("button", { name: /goals?/ });
  expect(heads.map((head) => head.textContent)).toEqual(["Bounty1 goal1 active", "Research4 goals1 active1 idle2 completed"]);

  const projectGroup = board.querySelector('[data-project="p1"]') as HTMLElement;
  const completed = within(projectGroup).getByRole("button", { name: /^Completed/ });
  expect(completed).toHaveAttribute("aria-expanded", "false");
  expect(within(projectGroup).getByRole("button", { name: /^Active/ })).toHaveAttribute("aria-expanded", "true");
  expect(within(board).queryByRole("article", { name: /Old sweep/ })).not.toBeInTheDocument();
  expect(requestIfChanged.mock.calls.some(([path]) => String(path).includes("section=completed"))).toBe(false);

  // Opening Completed reads that project's page and this device remembers it.
  await userEvent.click(completed);
  const done = await within(board).findByRole("article", { name: "Old sweep: Completed, Completed" });
  expect(requestIfChanged).toHaveBeenCalledWith("butler/board?section=completed&project_id=p1&limit=50", undefined, { signal: undefined });
  const dropped = within(board).getByRole("article", { name: "Dropped idea: Cancelled, Completed" });
  expect(done.querySelector("[data-section]")).toHaveAttribute("data-goal", "completed");
  expect(dropped.querySelector("[data-section]")).toHaveAttribute("data-goal", "cancelled");
  expect(JSON.parse(localStorage.getItem("nebula.butler-mode.sections") ?? "{}")).toEqual({ "p1:completed": true });

  // Collapsing Active hides its cards, and the choice is remembered too.
  await userEvent.click(within(projectGroup).getByRole("button", { name: /^Active/ }));
  await waitFor(() => expect(within(board).queryByRole("article", { name: /Fuzz parser/ })).not.toBeInTheDocument());
  expect(JSON.parse(localStorage.getItem("nebula.butler-mode.sections") ?? "{}")).toEqual({ "p1:completed": true, "p1:active": false });
});

it("groups by status into the three sections across projects", async () => {
  localStorage.setItem("nebula.butler-mode.grouping", "attention");
  localStorage.setItem("nebula.butler-mode.sections", "{broken");
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  expect(within(board).getByRole("button", { name: /Group: Status/ })).toBeVisible();
  const sections = [...board.querySelectorAll<HTMLElement>("div[data-section] > div > button")].map((head) => [head.parentElement?.parentElement?.dataset.section, head.getAttribute("aria-expanded")]);
  expect(sections).toEqual([["active", "true"], ["idle", "true"], ["completed", "false"]]);
  // Cards name their project when the board is not grouped by project.
  expect(within(within(board).getByRole("article", { name: "Install driver: Needs you, Active" })).getByText(/Bounty/)).toBeVisible();
});

const idlePage = {
  ...poll,
  states: null,
  items: [
    wire("Paused triage", research, "idle", "idle", "paused", "Paused"),
    wire("Blocked build", bounty, "idle", "idle", "blocked", "Blocked"),
    wire("Proposed sweep", research, "idle", "idle", "draft", "Proposed"),
  ],
};

it("resumes the idle goals the operator ticks and keeps Core's refusal on the card", async () => {
  writeChatGoal.mockResolvedValue({});
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const paused = await within(board).findByRole("article", { name: "Paused triage: Paused, Idle" });
  // Active cards are ticked to hold them; paused and blocked ones to resume (or hold).
  expect(within(within(board).getByRole("article", { name: "Fuzz parser: Working, Active" })).getByRole("checkbox", { name: "Select Fuzz parser" })).toBeVisible();
  await userEvent.click(within(paused).getByRole("checkbox", { name: "Select Paused triage" }));
  const bar = within(board).getByRole("region", { name: "Selected goal chats" });
  expect(within(bar).getByText("1 selected")).toBeVisible();
  expect(paused).toHaveAttribute("data-selected", "true");

  await userEvent.click(within(bar).getByRole("button", { name: "Resume 1" }));
  await within(board).findByText("Resumed 1 goal.");
  expect(writeChatGoal).toHaveBeenCalledWith("Paused triage", { expectedRevision: 1, action: "resume" });
  expect(within(board).queryByRole("region", { name: "Selected goal chats" })).not.toBeInTheDocument();

  writeChatGoal.mockRejectedValueOnce(Object.assign(new Error("goal budget is spent"), { status: 409 }));
  await userEvent.click(within(paused).getByRole("checkbox", { name: "Select Paused triage" }));
  await userEvent.click(within(board).getByRole("button", { name: "Resume 1" }));
  await within(board).findByText(/Resumed 0 of 1\. 1 stayed idle; its card says why\./);
  expect(within(paused).getByText("Not resumed: goal budget is spent")).toHaveAttribute("data-failed", "true");
  // A refused goal stays ticked so the operator can retry it.
  expect(paused).toHaveAttribute("data-selected", "true");
  await userEvent.keyboard("{Escape}");
  expect(within(board).queryByRole("region", { name: "Selected goal chats" })).not.toBeInTheDocument();
});

it("Resume all idle reads Core's full idle list, confirms, and skips proposed goals", async () => {
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    if (path.includes("section=idle")) return { value: idlePage, etag: '"i"' };
    return { value: poll, etag: '"b"' };
  });
  writeChatGoal.mockResolvedValue({});
  confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  await within(board).findByRole("article", { name: "Paused triage: Paused, Idle" });

  await userEvent.click(within(board).getByRole("button", { name: "Resume all idle" }));
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
  expect(requestIfChanged).toHaveBeenCalledWith("butler/board?section=idle&limit=200", undefined, { signal: undefined });
  expect(confirm.mock.calls[0][0]).toMatchObject({ title: "Resume 2 idle goals?", confirmLabel: "Resume 2" });
  expect(confirm.mock.calls[0][0].message).toContain("in 2 projects");
  expect(writeChatGoal).not.toHaveBeenCalled();

  await userEvent.click(within(board).getByRole("button", { name: "Resume all idle" }));
  await within(board).findByText("Resumed 2 goals.");
  expect(writeChatGoal.mock.calls.map(([id]) => id).sort()).toEqual(["Blocked build", "Paused triage"]);
});

it("Select all in a project ticks every resumable idle goal Core lists there", async () => {
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    if (path.includes("section=idle")) return { value: { ...idlePage, items: idlePage.items.filter((item) => item.project.id === "p1") }, etag: '"i"' };
    return { value: poll, etag: '"b"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  await within(board).findByRole("article", { name: "Paused triage: Paused, Idle" });
  const selectAll = within(board).getByRole("checkbox", { name: "Select all paused or blocked goals in Research" });
  await userEvent.click(selectAll);
  await waitFor(() => expect(selectAll).toBeChecked());
  expect(requestIfChanged).toHaveBeenCalledWith("butler/board?section=idle&project_id=p1&limit=200", undefined, { signal: undefined });
  expect(within(within(board).getByRole("region", { name: "Selected goal chats" })).getByText("1 selected")).toBeVisible();
  await userEvent.click(selectAll);
  expect(within(board).queryByRole("region", { name: "Selected goal chats" })).not.toBeInTheDocument();
});

describe("asking about a chat while the open thread is answering", () => {
  const thread = (state: string) => ({ session_id: "t1", title: "Earlier question", project: bounty, state, updated_at: "2026-11-20T10:00:00Z" });
  const serveThreads = (states: string[]) => {
    let reads = 0;
    requestIfChanged.mockImplementation(async (path: string) => {
      if (path.startsWith("butler/threads")) { const state = states[Math.min(reads, states.length - 1)]; reads += 1; return { value: { items: [thread(state)] }, etag: `"t${reads}"` }; }
      return { value: poll, etag: '"b"' };
    });
  };
  const mountOnThread = () => render(<MemoryRouter initialEntries={["/butler?thread=t1&chat=Install%20driver"]}><ButlerModePage /></MemoryRouter>);

  it("quotes into the open thread and queues behind Butler's answer", async () => {
    serveThreads(["working"]);
    mountOnThread();
    await userEvent.click(await screen.findByRole("button", { name: "Ask Butler about this" }));
    expect(screen.getByText("Install driver", { selector: "span" })).toBeVisible();
    expect(screen.queryByText("Starts a new thread in")).toBeNull();
    expect(screen.queryByRole("button", { name: "New thread" })).toBeNull();
    expect(screen.getByRole("textbox", { name: "Message Butler" })).toHaveAttribute("placeholder", expect.stringContaining("Queue a reply"));
  }, 15_000);
});

it("collects goals from several projects into one question, removes one, and clears all with Undo", async () => {
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/butler?chat=Install%20driver"]}><ButlerModePage /></MemoryRouter>);
  await user.click(await screen.findByRole("button", { name: "Ask Butler about this" }));
  expect(screen.getByRole("button", { name: "Added to question" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Back to board" }));
  const board = await screen.findByRole("region", { name: "Status board" });
  expect(await within(board).findByRole("article", { name: "Install driver: Needs you, Active, in your question to Butler" })).toBeVisible();
  const fuzz = within(board).getByRole("article", { name: "Fuzz parser: Working, Active" });
  await user.click(within(fuzz).getAllByRole("button")[0]);
  await user.click(await screen.findByRole("button", { name: "Ask Butler about this" }));

  const tray = screen.getByRole("group", { name: "Goals in your question" });
  expect(within(tray).getByText("About 2 goals")).toBeVisible();
  expect(within(tray).getByText("in 2 projects")).toBeVisible();
  expect(screen.getByText(/Starts 2 threads — Bounty \(1 goal\), Research \(1 goal\)/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Reply in this thread" })).toBeNull();
  expect(JSON.parse(sessionStorage.getItem("nebula.butler.askAbout.v1") ?? "[]").map((item: { sessionId: string }) => item.sessionId)).toEqual(["Install driver", "Fuzz parser"]);

  await user.click(within(tray).getByRole("button", { name: "Remove Install driver from the question" }));
  expect(screen.queryByText(/Starts 2 threads/)).toBeNull();
  expect(within(screen.getByRole("group", { name: "Goals in your question" })).getByText("About")).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Added to question" }));
  expect(screen.queryByRole("group", { name: "Goals in your question" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Ask Butler about this" }));
  const textbox = screen.getByRole("textbox", { name: "Message Butler" });
  await user.type(textbox, "Status?");
  await user.click(screen.getByRole("button", { name: "Back to board" }));
  await user.click(within(await screen.findByRole("region", { name: "Status board" })).getAllByRole("article")[0].querySelector("button") as HTMLElement);
  await user.click(await screen.findByRole("button", { name: "Ask Butler about this" }));
  await user.click(screen.getByRole("button", { name: "Clear all" }));
  expect(screen.queryByRole("group", { name: "Goals in your question" })).toBeNull();
  expect(screen.getByRole("textbox", { name: "Message Butler" })).toHaveValue("Status?");
  await user.click(screen.getByRole("button", { name: "Undo" }));
  expect(within(screen.getByRole("group", { name: "Goals in your question" })).getByText("About 2 goals")).toBeVisible();
});

describe("the All projects link", () => {
  const mountWithProjects = () => render(<MemoryRouter initialEntries={["/butler"]}><Routes>
    <Route path="/butler" element={<ButlerModePage />} />
    <Route path="/projects" element={<h1>Projects page</h1>} />
  </Routes></MemoryRouter>);

  it("shows a refused Sleep or Wake under the header until dismissed", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(await screen.findByRole("button", { name: "Night toggle" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Going to sleep was not saved. Try again. Core refused");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("opens All projects from the top bar", async () => {
    mountWithProjects();
    const link = await screen.findByRole("link", { name: "All projects" });
    expect(link).toHaveAttribute("href", "/projects");
    await userEvent.click(link);
    expect(await screen.findByRole("heading", { name: "Projects page" })).toBeVisible();
  });

  it("opens All projects from More on a phone", async () => {
    layout.compact = true;
    mountWithProjects();
    expect(screen.queryByRole("link", { name: "All projects" })).toBeNull();
    await userEvent.click(await screen.findByRole("tab", { name: /More/ }));
    const sheet = screen.getByRole("dialog", { name: "More in Butler" });
    await userEvent.click(within(sheet).getByRole("link", { name: "All projects" }));
    expect(await screen.findByRole("heading", { name: "Projects page" })).toBeVisible();
  });

  it("in the iPhone app, reads Code & files on the phone, even from a code link", async () => {
    layout.shell = true;
    try {
      render(<MemoryRouter initialEntries={["/butler?section=code&project=p1&file=build/repro.sh"]}><ButlerModePage /></MemoryRouter>);
      expect(await screen.findByRole("navigation", { name: "Butler sections" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Code & files" })).toHaveAttribute("aria-current", "page");
      // The phone's read-only file view, not the desktop editor, opens the linked file.
      expect(await screen.findByText("Phone files p1 build/repro.sh")).toBeVisible();
    } finally {
      layout.shell = false;
    }
  });

  it("in the iPhone app, has nothing to exit to and lists All projects inside Butler mode", async () => {
    layout.compact = true;
    layout.shell = true;
    try {
      mountWithProjects();
      await screen.findByRole("tab", { name: /More/ });
      expect(screen.queryByRole("button", { name: "Exit Butler mode" })).toBeNull();
      await userEvent.keyboard("{Escape}");
      expect(screen.getByRole("heading", { name: "Butler", level: 1 })).toBeVisible();
      // The desktop top bar's pulse sits under the title.
      expect(await screen.findByLabelText("Goal chat status across projects")).toHaveTextContent("1 need you");
      await userEvent.click(screen.getByRole("tab", { name: /More/ }));
      const sheet = screen.getByRole("dialog", { name: "More in Butler" });
      expect(within(sheet).getAllByRole("button").map((button) => button.textContent)).toEqual(["Code & files", "Oversight", "Memory", "Reports", "Settings", "All projects"]);
      expect(within(sheet).queryByRole("button", { name: "Open full Nebula" })).toBeNull();
      expect(screen.queryByRole("link", { name: "All projects" })).toBeNull();
      await userEvent.click(within(sheet).getByRole("button", { name: "All projects" }));
      await userEvent.click(await screen.findByRole("button", { name: "Research: open Project Snapshot" }));
      // A project's Snapshot, opened from no chat.
      expect(await screen.findByRole("dialog", { name: "Project Snapshot" })).toHaveTextContent("Research p1 undefined open");
      expect(screen.queryByRole("heading", { name: "Projects page" })).toBeNull();
    } finally {
      layout.shell = false;
    }
  });
});


it("holds ticked chats at once, with no confirmation, and Undo releases the batch", async () => {
  holdChats.mockResolvedValue({ batchId: "batch-1", sessionIds: ["Fuzz parser"] });
  releaseChats.mockResolvedValue({});
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const fuzz = await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  await userEvent.click(within(fuzz).getByRole("checkbox", { name: "Select Fuzz parser" }));
  const bar = within(board).getByRole("region", { name: "Selected goal chats" });
  // Only a resumable idle selection offers Resume; this one offers Hold.
  expect(within(bar).queryByRole("button", { name: /^Resume/ })).not.toBeInTheDocument();

  await userEvent.click(within(bar).getByRole("button", { name: "Hold 1" }));
  expect(confirm).not.toHaveBeenCalled();
  expect(holdChats).toHaveBeenCalledWith("p1", { sessionIds: ["Fuzz parser"], allActive: undefined });
  const toast = await within(board).findByRole("status", { name: "Held chats" });
  expect(within(toast).getByText("Held 1 chat")).toBeVisible();

  await userEvent.click(within(toast).getByRole("button", { name: "Undo" }));
  await within(board).findByText(/Released 1 chat/);
  expect(releaseChats).toHaveBeenCalledWith("p1", expect.objectContaining({ batchId: "batch-1" }));
  // Undo puts things back as they were: it resumes only what the hold paused.
  expect(releaseChats.mock.calls.at(-1)?.[1]).not.toHaveProperty("resumePaused");
  expect(within(board).queryByRole("status", { name: "Held chats" })).not.toBeInTheDocument();
});

it("Hold all active holds every busy project's running chats without asking", async () => {
  holdChats.mockImplementation(async (projectId: string) => ({ batchId: `b-${projectId}`, sessionIds: [projectId === "p1" ? "Fuzz parser" : "Install driver"] }));
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  await userEvent.click(within(board).getByRole("button", { name: "Hold all active" }));
  await within(board).findByText("Held 2 chats");
  expect(confirm).not.toHaveBeenCalled();
  expect(holdChats.mock.calls.map(([id, choice]) => [id, choice.allActive]).sort()).toEqual([["p1", true], ["p2", true]]);
});

it("shows held chats under Held with their reason, and releases one or all", async () => {
  releaseChats.mockResolvedValue({});
  const hold = { id: "h1", batch_id: "batch-9", reason: "Priorities changed", created_at: "2026-11-20T09:00:00Z" };
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [
      ...poll.items.slice(0, 2),
      { ...wire("Old research", research, "idle", "idle", "paused", "Paused"), hold },
    ] }, etag: '"h"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const held = await within(board).findByRole("article", { name: "Old research: Held, Held" });
  expect(held).toHaveAttribute("data-section", "held");
  expect(within(held).getByText("On hold · Priorities changed")).toBeVisible();
  const projectGroup = board.querySelector('[data-project="p1"]') as HTMLElement;
  expect(within(projectGroup).getByRole("button", { name: /^Held.*Priorities changed/ })).toHaveAttribute("aria-expanded", "true");
  // Core counted it as idle; the board shows it under Held instead.
  expect(within(projectGroup).queryByRole("button", { name: /^Idle/ })).not.toBeInTheDocument();

  releaseChats.mockResolvedValueOnce({ restoredGoals: [{ goalId: "g1", outcome: "resumed" }] });
  await userEvent.click(within(held).getByRole("button", { name: "Release Old research" }));
  await within(board).findByText("Released 1 chat; 1 goal resumed.");
  expect(releaseChats).toHaveBeenLastCalledWith("p1", { projectId: "p1", sessionIds: ["Old research"], resumePaused: true });
  await userEvent.click(within(projectGroup).getByRole("button", { name: "Release all" }));
  await waitFor(() => expect(releaseChats).toHaveBeenCalledTimes(2));

  // Held chats are ticked like Active and Idle ones; the bar offers Release N.
  await userEvent.click(within(held).getByRole("checkbox", { name: "Select Old research" }));
  expect(within(projectGroup).getByRole("button", { name: /^Held.*1 selected/ })).toBeVisible();
  const bar = within(board).getByRole("region", { name: "Selected goal chats" });
  expect(within(bar).queryByRole("button", { name: /^Hold/ })).not.toBeInTheDocument();
  await userEvent.click(within(bar).getByRole("button", { name: "Release 1" }));
  await waitFor(() => expect(releaseChats).toHaveBeenCalledTimes(3));
});

it("releases only the clicked chat when several were held together", async () => {
  // Core resumed nothing here: the goal could not restart.
  releaseChats.mockResolvedValue({ restoredGoals: [{ goalId: "g1", outcome: "left paused: the goal's budget is spent" }] });
  const hold = { id: "h1", batch_id: "batch-7", reason: "Priorities changed", created_at: "2026-11-20T09:00:00Z" };
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [
      { ...wire("Old research", research, "idle", "idle", "paused", "Paused"), hold },
      { ...wire("Fuzz parser", research, "idle", "idle", "paused", "Paused"), hold: { ...hold, id: "h2" } },
    ] }, etag: '"h"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const held = await within(board).findByRole("article", { name: "Old research: Held, Held" });
  await userEvent.click(within(held).getByRole("button", { name: "Release Old research" }));
  await within(board).findByText(/Released 1 chat/);
  // The message is Core's outcome, not a promise that the goal resumes.
  expect(within(board).getByText("Released 1 chat; 1 goal stayed paused: the goal's budget is spent.")).toBeVisible();
  // Both share batch-7; only the clicked chat goes to Core.
  expect(releaseChats).toHaveBeenCalledTimes(1);
  expect(releaseChats).toHaveBeenCalledWith("p1", { projectId: "p1", sessionIds: ["Old research"], resumePaused: true });
});

it("archives and deletes ticked goal chats after confirming, and keeps Core's refusal on the card", async () => {
  // Core leaves archived and deleted chats off the board.
  const gone = new Set<string>();
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: poll.items.filter((item) => !gone.has(item.session_id)) }, etag: `"g${gone.size}"` };
  });
  setChatSessionArchived.mockImplementation(async (id: string) => { gone.add(id); return {}; });
  request.mockImplementation(async (path: string, init?: RequestInit) => {
    if (init?.method === "DELETE" && path === "chat-sessions/Fuzz%20parser") throw Object.assign(new Error("conversation cannot be changed while a response is active"), { status: 409 });
    if (init?.method === "DELETE") gone.add(decodeURIComponent(path.slice("chat-sessions/".length)));
    return undefined;
  });
  confirm.mockResolvedValue(true);
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const paused = await within(board).findByRole("article", { name: "Paused triage: Paused, Idle" });
  const install = within(board).getByRole("article", { name: "Install driver: Needs you, Active" });

  await userEvent.click(within(paused).getByRole("checkbox", { name: "Select Paused triage" }));
  await userEvent.click(within(board).getByRole("button", { name: "Archive 1" }));
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: 'Archive "Paused triage"?' }));
  await waitFor(() => expect(setChatSessionArchived).toHaveBeenCalledWith("Paused triage", true, undefined));
  await waitFor(() => expect(within(board).queryByRole("article", { name: "Paused triage: Paused, Idle" })).not.toBeInTheDocument());

  const fuzz = within(board).getByRole("article", { name: "Fuzz parser: Working, Active" });
  await userEvent.click(within(install).getByRole("checkbox", { name: "Select Install driver" }));
  await userEvent.click(within(fuzz).getByRole("checkbox", { name: "Select Fuzz parser" }));
  await userEvent.click(within(board).getByRole("button", { name: "Delete 2" }));
  expect(confirm).toHaveBeenLastCalledWith(expect.objectContaining({ title: "Delete 2 goal chats?", tone: "danger" }));
  await within(board).findByText("Deleted 1 of 2. 1 stayed; its card says why.");
  expect(request).toHaveBeenCalledWith("chat-sessions/Install%20driver", expect.objectContaining({ method: "DELETE" }));
  expect(within(board).queryByRole("article", { name: /^Install driver/ })).not.toBeInTheDocument();
  expect(within(fuzz).getByText("Not deleted: conversation cannot be changed while a response is active")).toBeVisible();
  expect(fuzz).toHaveAttribute("data-selected", "true");
});

it("shows a priority change on the card at once and reverts it when Core refuses", async () => {
  let refuse: (reason: Error) => void = () => undefined;
  setChatSessionPriority.mockImplementation(() => new Promise((_resolve, reject) => { refuse = reject; }));
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [wire("Fuzz parser", research, "active", "working", "running", "Working")] }, etag: '"p"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const fuzz = await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  const toggle = within(fuzz).getByRole("button", { name: "High priority: Fuzz parser" });
  await userEvent.click(toggle);
  // Core has not answered yet; the card already reads High.
  expect(toggle).toHaveAttribute("aria-pressed", "true");
  expect(fuzz).toHaveAttribute("data-priority", "high");
  expect(toggle.querySelector('[data-icon="high"]')).not.toBeNull();
  refuse(new Error("Core is busy."));
  await waitFor(() => expect(toggle).toHaveAttribute("aria-pressed", "false"));
  expect(fuzz).not.toHaveAttribute("data-priority");
  expect(within(fuzz).getByText("Core is busy. Retry.")).toBeVisible();
});

it("lists high-priority chats first with a chevron and toggles priority from the card", async () => {
  setChatSessionPriority.mockResolvedValue({});
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [
      wire("Fuzz parser", research, "active", "working", "running", "Working"),
      { ...wire("New direction", research, "active", "working", "running", "Working"), priority: "high", session_revision: 4 },
    ] }, etag: '"p"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const urgent = await within(board).findByRole("article", { name: "New direction: Working, Active, high priority" });
  const cards = within(board.querySelector('[data-project="p1"]') as HTMLElement).getAllByRole("article");
  expect(cards[0]).toBe(urgent);
  expect(urgent).toHaveAttribute("data-priority", "high");
  // The toggle is on the collapsed card; no need to expand it first.
  expect(within(urgent).getByRole("button", { name: "High priority: New direction" })).toHaveAttribute("aria-pressed", "true");
  const fuzz = within(board).getByRole("article", { name: /^Fuzz parser/ });
  // Only High uses the chevron; a normal card's toggle shows a different glyph.
  expect(within(urgent).getByRole("button", { name: "High priority: New direction" }).querySelector('[data-icon="high"]')).not.toBeNull();
  const raise = within(fuzz).getByRole("button", { name: "High priority: Fuzz parser" });
  expect(raise).toHaveAttribute("aria-pressed", "false");
  expect(raise.querySelector('[data-icon="raise"]')).not.toBeNull();
  expect(raise.querySelector('[data-icon="high"]')).toBeNull();
  await userEvent.click(within(fuzz).getByRole("button", { name: "High priority: Fuzz parser" }));
  await waitFor(() => expect(setChatSessionPriority).toHaveBeenCalledWith("Fuzz parser", { priority: "high" }, undefined));
  // Selected cards: only the normal ones are raised.
  await userEvent.click(within(fuzz).getByRole("checkbox", { name: "Select Fuzz parser" }));
  await userEvent.click(within(urgent).getByRole("checkbox", { name: "Select New direction" }));
  const bar = await screen.findByRole("region", { name: "Selected goal chats" });
  setChatSessionPriority.mockClear();
  await userEvent.click(within(bar).getByRole("button", { name: "High priority 1" }));
  await waitFor(() => expect(setChatSessionPriority).toHaveBeenCalledTimes(1));
  expect(setChatSessionPriority).toHaveBeenCalledWith("Fuzz parser", { priority: "high" }, undefined);
});

it("shows Butler's case stage on a goal card and offers its Butler check", async () => {
  const withCase = {
    ...poll,
    items: [
      { ...wire("Fuzz parser", research, "active", "working", "running", "Working"), butler_case: { id: "case-1", status: "needs_attention", session_id: "case-chat", updated_at: "2026-11-20T10:02:00Z" },
        work_stage: { key: "simulation", label: "Simulation", item_id: "item-1", item_title: "Fuzz parser", item_status: "in_progress" } },
      wire("Paused triage", research, "idle", "idle", "paused", "Paused"),
    ],
  };
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: withCase, etag: '"b"' };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const card = await within(board).findByRole("article", { name: "Fuzz parser: Working, Active, Work stage Simulation, in progress, Butler needs you" });
  // The project Work stage leads; Butler's status follows as its own quieter line.
  const workStage = card.querySelector(".chat-work-stage");
  expect(workStage).toHaveAttribute("data-state", "active");
  expect(workStage).toHaveTextContent("Simulation");
  expect(workStage?.compareDocumentPosition(card.querySelector(".butler-stage")!)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  const stage = within(card).getByText("Butler · Needs you").closest(".butler-stage");
  expect(stage).toHaveAttribute("data-stage", "needs-you");
  expect(stage).toHaveAttribute("title", expect.stringMatching(/operator request that needs you/));
  // A card without a case shows no Butler stage.
  const quiet = within(board).getByRole("article", { name: "Paused triage: Paused, Idle" });
  expect(quiet.querySelector(".butler-stage")).toBeNull();
  expect(quiet.querySelector(".chat-work-stage")).toBeNull();
  // Opening the card's brief passes the case so the brief can open the Butler check.
  await userEvent.click(within(card).getByRole("button", { expanded: false }));
  expect(await screen.findByText("Brief Fuzz parser · Butler · Needs you · opens check")).toBeInTheDocument();
});

it("opens the brief's Project Snapshot as a popup over Butler mode and closes it", async () => {
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads") ? { value: { items: [] }, etag: '"t"' } : { value: poll, etag: '"b"' });
  mount();
  const card = await within(screen.getByRole("region", { name: "Status board" })).findByRole("article", { name: /^Fuzz parser/ });
  await userEvent.click(within(card).getByRole("button", { expanded: false }));
  await userEvent.click(await screen.findByRole("button", { name: "Project Snapshot" }));
  const snapshot = await screen.findByRole("dialog", { name: "Project Snapshot" });
  expect(snapshot).toHaveTextContent("Research p1 Fuzz parser open");
  // The panel portals to <body>; without Butler's layer it opened behind Butler mode.
  expect(snapshot.dataset.layer).toBeTruthy();
  const zIndex = (rule: string) => Number(new RegExp(`\\.${rule}\\s*\\{[^}]*z-index:\\s*(\\d+)`).exec(butlerModeCss)?.[1]);
  expect(zIndex("snapshotLayer")).toBeGreaterThan(zIndex("mode"));
  expect(zIndex("snapshotLayer")).toBeGreaterThanOrEqual(zIndex("sheetLayer"));
  await userEvent.click(screen.getByRole("button", { name: "Close Project Snapshot" }));
  expect(screen.queryByRole("dialog", { name: "Project Snapshot" })).toBeNull();
});

describe("stage filter", () => {
  const stagedPoll = {
    ...poll,
    stages: [{ label: "Recon", counts: { active: 1, idle: 0, completed: 0 } }, { label: "Validation", counts: { active: 1, idle: 1, completed: 0 } }],
    no_stage: { active: 0, idle: 0, completed: 2 },
  };
  const reconPoll = {
    ...stagedPoll,
    counts: { active: 1, idle: 0, completed: 0 },
    projects: [{ ...research, counts: { active: 1, idle: 0, completed: 0 } }],
    items: [{ ...wire("Fuzz parser", research, "active", "working", "running", "Working"), work_stage: { key: "recon", label: "Recon", item_id: "w1", item_title: "Recon", item_status: "in_progress" } }],
  };
  const serve = (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    if (path.includes("stage=Recon") && path.includes("section=idle")) return { value: { ...reconPoll, items: [] }, etag: '"ri"' };
    if (path.includes("stage=Recon")) return { value: reconPoll, etag: '"r"' };
    return { value: stagedPoll, etag: '"b"' };
  };

  it("narrows the board to a chosen stage with counts, remembers it, and clears it", async () => {
    requestIfChanged.mockImplementation(async (path: string) => serve(path));
    const view = mount();
    const board = screen.getByRole("region", { name: "Status board" });
    await within(board).findByRole("article", { name: "Install driver: Needs you, Active" });

    await userEvent.click(within(board).getByRole("button", { name: "Filter by stage: All" }));
    const picker = within(board).getByRole("dialog", { name: "Filter by stage" });
    const options = within(picker).getAllByRole("checkbox");
    expect(options.map((option) => option.closest("label")?.textContent)).toEqual(["Recon1", "Validation2", "No stage2"]);
    await userEvent.click(within(picker).getByRole("checkbox", { name: /Recon/ }));

    await waitFor(() => expect(requestIfChanged).toHaveBeenCalledWith("butler/board?stage=Recon", undefined, expect.anything()));
    await within(board).findByText(/Showing stage Recon · 1 goal chat\. Hold and Resume act only on these\./);
    await waitFor(() => expect(within(board).queryByRole("article", { name: "Install driver: Needs you, Active" })).not.toBeInTheDocument());
    expect(within(board).getByRole("article", { name: /^Fuzz parser: Working, Active, / })).toBeInTheDocument();
    expect(within(board).getByRole("button", { name: "Hold active in Recon" })).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("nebula.butler-mode.stage-filter")!)).toEqual({ labels: ["Recon"], noStage: false });

    // A reload restores the remembered stage.
    view.unmount();
    requestIfChanged.mockClear();
    mount();
    const again = screen.getByRole("region", { name: "Status board" });
    await within(again).findByRole("button", { name: "Filter by stage: Recon" });
    await waitFor(() => expect(requestIfChanged).toHaveBeenCalledWith("butler/board?stage=Recon", undefined, expect.anything()));

    await userEvent.click(within(again).getByRole("button", { name: "Clear stage filter" }));
    await within(again).findByRole("button", { name: "Filter by stage: All" });
    await within(again).findByRole("article", { name: "Install driver: Needs you, Active" });
    expect(within(again).getByRole("button", { name: "Hold all active" })).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("nebula.butler-mode.stage-filter")!)).toEqual({ labels: [], noStage: false });
  });

  it("holds only the filtered running chats, by name", async () => {
    localStorage.setItem("nebula.butler-mode.stage-filter", JSON.stringify({ labels: ["Recon"], noStage: false }));
    requestIfChanged.mockImplementation(async (path: string) => serve(path));
    holdChats.mockResolvedValue({ batchId: "b1", sessionIds: ["Fuzz parser"] });
    mount();
    const board = screen.getByRole("region", { name: "Status board" });
    await within(board).findByRole("article", { name: /^Fuzz parser: Working, Active, / });

    await userEvent.click(within(board).getByRole("button", { name: "Hold active in Recon" }));
    await within(board).findByText("Held 1 chat");
    expect(holdChats).toHaveBeenCalledTimes(1);
    expect(holdChats).toHaveBeenCalledWith("p1", { sessionIds: ["Fuzz parser"], allActive: undefined });
  });

  it("Resume idle reads only the filtered stage's idle goals and says so", async () => {
    localStorage.setItem("nebula.butler-mode.stage-filter", JSON.stringify({ labels: ["Recon"], noStage: false }));
    const withIdle = { ...reconPoll, counts: { active: 1, idle: 1, completed: 0 } };
    const idleRecon = { ...withIdle, items: [{ ...wire("Paused recon", research, "idle", "idle", "paused", "Paused") }] };
    requestIfChanged.mockImplementation(async (path: string) => {
      if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
      if (path.includes("section=idle")) return { value: idleRecon, etag: '"i"' };
      return { value: withIdle, etag: '"r"' };
    });
    confirm.mockResolvedValue(false);
    mount();
    const board = screen.getByRole("region", { name: "Status board" });
    await userEvent.click(await within(board).findByRole("button", { name: "Resume idle in Recon" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    expect(requestIfChanged).toHaveBeenCalledWith("butler/board?section=idle&limit=200&stage=Recon", undefined, { signal: undefined });
    expect(confirm.mock.calls[0][0].message).toContain("in stage Recon");
    expect(confirm.mock.calls[0][0].message).toContain("Goals in other stages are not resumed.");
    expect(writeChatGoal).not.toHaveBeenCalled();
  });

  it("says when no goal chat is in the chosen stage and offers every stage again", async () => {
    localStorage.setItem("nebula.butler-mode.stage-filter", JSON.stringify({ labels: ["Shipping"], noStage: false }));
    const empty = { ...stagedPoll, counts: { active: 0, idle: 0, completed: 0 }, projects: [], items: [] };
    requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads") ? { value: { items: [] }, etag: '"t"' } : { value: empty, etag: '"e"' });
    mount();
    const board = screen.getByRole("region", { name: "Status board" });
    await within(board).findByText("No goal chats in stage Shipping.");
    await userEvent.click(within(board).getByRole("button", { name: "Filter by stage: Shipping" }));
    const picker = within(board).getByRole("dialog", { name: "Filter by stage" });
    expect(within(picker).getByRole("checkbox", { name: /Shipping/ })).toBeChecked();
    await userEvent.click(within(picker).getByRole("button", { name: "Show all stages" }));
    await within(board).findByRole("button", { name: "Filter by stage: All" });
  });
});

describe("operator action requests", () => {
  const needsYou = {
    id: "w1", project: research, title: "Needs you: Restart host on lab-host-1", typed: true,
    action: "restart_host", action_label: "Restart host", device_or_host: "lab-host-1", reason: "The host stopped answering after an update.",
    urgency: "blocking", status: "open", goal: { session_id: "Fuzz parser", title: "Fuzz parser", status: "blocked" }, evidence: [],
    check: { kind: "tcp_reachable", params: { port: 22 } }, last_check: { passed: false, detail: "connection refused", checked_at: "2026-11-20T10:05:00Z" },
    created_at: "2026-11-20T10:00:00Z",
  };
  const legacy = { ...needsYou, id: "w2", typed: false, title: "Needs you: plug the probe back in", action: "other", action_label: "Operator action", device_or_host: "", reason: "The bench probe is unplugged.", urgency: "low", goal: null, check: null, last_check: null };

  let open: Array<{ id: string } & Record<string, unknown>> = [];
  beforeEach(() => {
    open = [legacy, needsYou];
    requestIfChanged.mockImplementation(async (path: string) => {
      if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
      if (path.includes("section=completed")) return { value: completedPage, etag: '"c"' };
      return { value: { ...poll, operator_actions: open }, etag: `"b${open.length}"` };
    });
    // Core closes the Work item, so the next poll no longer lists it.
    request.mockImplementation(async (path: string) => { open = open.filter((item) => !path.includes(`/work/${item.id}/`)); return {}; });
  });

  it("shows open requests at the top of the board with urgency, device, reason, goal and check", async () => {
    mount();
    const board = screen.getByRole("region", { name: "Status board" });
    const panel = await within(board).findByRole("region", { name: "Needs you" });
    // Above every goal chat.
    const firstCard = within(board).getAllByRole("article")[0];
    expect(panel.compareDocumentPosition(firstCard) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const items = within(panel).getAllByRole("listitem");
    expect(items.map((item) => item.getAttribute("data-urgency"))).toEqual(["blocking", "low"]);
    expect(within(items[0]).getByText("Blocking")).toBeVisible();
    expect(within(items[0]).getByText("Restart host")).toBeVisible();
    expect(within(items[0]).getByText("lab-host-1")).toBeVisible();
    expect(within(items[0]).getByText("The host stopped answering after an update.")).toBeVisible();
    expect(within(items[0]).getByRole("link", { name: "Fuzz parser · blocked" })).toHaveAttribute("href", "/projects/p1/workbench?view=chat&session=Fuzz%20parser");
    expect(within(items[0]).getByText("Auto-check tcp_reachable: not yet (connection refused)")).toBeVisible();
    expect(within(items[1]).getByText("Needs you: plug the probe back in")).toBeVisible();
    expect(within(items[1]).getByText("No auto-check: mark it done when finished")).toBeVisible();
    // When it was asked, in Eastern unless the operator chose another zone.
    const asked = within(items[0]).getByText(/^Asked Nov 20(, 2026)?, 5:00\s?AM EST$/);
    expect(asked.tagName).toBe("TIME");
    expect(asked).toHaveAttribute("datetime", "2026-11-20T10:00:00Z");
  });

  it("marks a request done or cancels it with a Work check-in", async () => {
    mount();
    const panel = await screen.findByRole("region", { name: "Needs you" });
    await userEvent.click(within(panel).getByRole("button", { name: "Mark done: Needs you: Restart host on lab-host-1" }));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    expect(request.mock.calls[0][0]).toBe("engagements/p1/work/w1/updates");
    expect(JSON.parse(request.mock.calls[0][1].body)).toMatchObject({ status: "done", summary: "Operator marked this request done from the Butler board." });
    await waitFor(() => expect(within(panel).queryByText("lab-host-1")).not.toBeInTheDocument());

    await userEvent.click(within(panel).getByRole("button", { name: "Cancel request: Needs you: plug the probe back in" }));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({ status: "done", summary: "Operator cancelled this request from the Butler board." });
  });

  it("answers an approval request with Approve or Deny instead of Done", async () => {
    const approve = { ...needsYou, id: "w3", title: "Needs you: Approve change on rnd#476", action: "approve_change", action_label: "Approve change", device_or_host: "rnd#476", urgency: "high", check: null, last_check: null, approval: true };
    const deny = { ...approve, id: "w4", title: "Needs you: Approve change on rnd#477", device_or_host: "rnd#477" };
    open = [approve, deny];
    mount();
    const panel = await screen.findByRole("region", { name: "Needs you" });
    expect(within(panel).queryByRole("button", { name: /^Mark done/ })).not.toBeInTheDocument();
    expect(within(panel).getAllByText("Waiting for your decision")).toHaveLength(2);
    await userEvent.click(within(panel).getByRole("button", { name: "Approve: Needs you: Approve change on rnd#476" }));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    expect(request.mock.calls[0][0]).toBe("engagements/p1/work/w3/updates");
    expect(JSON.parse(request.mock.calls[0][1].body)).toMatchObject({ status: "done", summary: "Operator approved this request from the Butler board." });
    await userEvent.click(await within(panel).findByRole("button", { name: "Deny: Needs you: Approve change on rnd#477" }));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({ status: "done", summary: "Operator denied this request from the Butler board." });
  });

  it("answers another request while one is still being saved", async () => {
    let refuse!: (error: Error) => void;
    request.mockReturnValueOnce(new Promise((_resolve, reject) => { refuse = reject; }));
    mount();
    const panel = await screen.findByRole("region", { name: "Needs you" });
    const slow = within(panel).getByRole("button", { name: "Mark done: Needs you: Restart host on lab-host-1" });
    await userEvent.click(slow);
    expect(slow).toBeDisabled();
    await userEvent.click(within(panel).getByRole("button", { name: "Mark done: Needs you: plug the probe back in" }));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    expect(slow).toBeDisabled();
    refuse(new Error("Work item changed."));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Restart host on lab-host-1");
    expect(slow).toBeEnabled();
  });

  it("keeps a request and says so when Core refuses the check-in", async () => {
    request.mockRejectedValueOnce(new Error("Work item changed."));
    mount();
    const panel = await screen.findByRole("region", { name: "Needs you" });
    await userEvent.click(within(panel).getByRole("button", { name: "Mark done: Needs you: Restart host on lab-host-1" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Work item changed. The request is still open.");
    expect(within(panel).getByText("lab-host-1")).toBeVisible();
  });
});

it("shows Butler's check-ins in their own section with a needs-you badge, and asks Butler about one", async () => {
  const user = userEvent.setup();
  const checkIn = {
    id: "case-1", project: bounty, scope: "project", signal: "goal.blocked", trigger: "immediate", status: "needs_attention",
    title: 'goal "Install driver" blocked', result: "Waiting for an operator decision", summary: "Waiting for an operator decision.", outcome: "",
    finished_at: new Date().toISOString(), check_session_id: "check-chat", source_session: null,
  };
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    // The badge reads the last 24 hours; the list's 7-day counts hold an older backlog.
    if (path.startsWith("butler/check-ins") && path.includes("days=1&")) return { value: { items: [checkIn], counts: { all: 3, needs_attention: 2, uncertain: 0, resolved: 1, cancelled: 0 }, total: 1, days: 1 }, etag: '"k1"' };
    if (path.startsWith("butler/check-ins")) return { value: { items: [checkIn], counts: { all: 90, needs_attention: 80, uncertain: 0, resolved: 10, cancelled: 0 }, total: 1, days: 7 }, etag: '"k7"' };
    return { value: poll, etag: '"b"' };
  });
  mount();
  const sections = screen.getByRole("navigation", { name: "Butler sections" });
  const tab = await within(sections).findByRole("button", { name: /^Check-ins\s*2$/ });
  await user.click(tab);
  expect(tab).toHaveAttribute("aria-current", "page");
  const pane = await screen.findByRole("region", { name: "Check-ins" });
  const row = await within(pane).findByRole("button", { name: /Bounty · goal "Install driver" blocked/ });
  await user.click(row);
  await user.click(within(pane).getByRole("button", { name: "Ask Butler about this" }));
  await waitFor(() => expect(screen.getByRole("textbox", { name: "Message Butler" })).toHaveValue('About the check in Bounty "goal "Install driver" blocked" (needs attention): '));
});

it("pins a goal's runtime from the card at once and from the selection bar", async () => {
  const routes: Array<{ path: string; route: string }> = [];
  const pins: Record<string, string | null> = { "Map services": "butler" };
  request.mockImplementation(async (path: string, init?: { body?: string }) => {
    if (path.endsWith("/goal/runtime-route")) {
      const route = JSON.parse(init?.body ?? "{}").route;
      routes.push({ path, route });
      pins[decodeURIComponent(path.split("/")[2])] = route === "release" ? "operator" : null;
    }
    return {};
  });
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { ...poll, items: [
      { ...wire("Fuzz parser", research, "active", "working", "running", "Working"), runtime_pin: pins["Fuzz parser"] ?? null },
      { ...wire("Map services", research, "active", "working", "running", "Working"), runtime_pin: pins["Map services"] ?? null },
    ] }, etag: `"p${JSON.stringify(pins).length}${routes.length}"` };
  });
  mount();
  const board = screen.getByRole("region", { name: "Status board" });
  const fuzz = await within(board).findByRole("article", { name: "Fuzz parser: Working, Active" });
  const lock = within(fuzz).getByRole("button", { name: "Pin runtime: Fuzz parser" });
  expect(lock).toHaveAttribute("aria-pressed", "false");
  await userEvent.click(lock);
  expect(lock).toHaveAttribute("aria-pressed", "true");
  await waitFor(() => expect(routes).toContainEqual({ path: expect.stringContaining("/goal/runtime-route"), route: "release" }));
  const mapped = within(board).getByRole("article", { name: "Map services: Working, Active" });
  const butlerLock = within(mapped).getByRole("button", { name: "Pin runtime: Map services" });
  expect(butlerLock).toHaveAttribute("aria-pressed", "true");
  expect(butlerLock.getAttribute("title")).toContain("by Butler");
  await userEvent.click(within(mapped).getByRole("checkbox", { name: "Select Map services" }));
  await userEvent.click(screen.getByRole("button", { name: "Unpin 1" }));
  await waitFor(() => expect(routes.filter((item) => item.route === "auto")).toHaveLength(1));
});

it("shows Core's full goal beside a card on hover and hides it when the pointer leaves", async () => {
  const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({ matches: query.includes("hover: hover"), media: query, onchange: null, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn() }) as MediaQueryList);
  getChatGoal.mockResolvedValue({
    id: "g1", engagementId: "p1", sessionId: "Fuzz parser", objective: "Fuzz the parser until it stops crashing", status: "running",
    plan: ["Build the harness", "Run the corpus"], completionCriteria: ["No new crashes for an hour"], currentStep: 7, activePlanIndex: 1,
    tokenBudget: 1_000_000, usage: { inputTokens: 0, outputTokens: 0, totalTokens: 810_000 }, elapsedSeconds: 0, childrenStarted: 0,
    linkedTurnIds: [], completionEvidence: [], skillSnapshots: [], revision: 1,
    supervisorNotes: [{ id: "n1", text: "Use the second corpus first", author: "operator", createdAt: "2026-11-20T10:00:00Z" }],
  });
  const { fireEvent } = await import("@testing-library/react");
  mount();
  const card = await screen.findByRole("article", { name: /^Fuzz parser:/ });
  const summary = card.querySelector<HTMLButtonElement>("button[aria-expanded]")!;
  fireEvent.pointerEnter(summary, { pointerType: "mouse" });
  const panel = await screen.findByRole("tooltip");
  expect(summary).toHaveAttribute("aria-describedby", panel.id);
  await waitFor(() => expect(panel).toHaveTextContent("Fuzz the parser until it stops crashing"));
  expect(getChatGoal).toHaveBeenCalledWith("Fuzz parser");
  expect(within(panel).getByText("Plan · step 2 of 2")).toBeInTheDocument();
  expect(within(panel).getByText("Run the corpus").closest("li")).toHaveAttribute("aria-current", "step");
  expect(panel).toHaveTextContent("No new crashes for an hour");
  expect(panel).toHaveTextContent("810k / 1M");
  expect(panel).toHaveTextContent("Use the second corpus first");
  fireEvent.pointerLeave(summary);
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  matchMedia.mockRestore();
});

it("keeps the phone keyboard on the composer from the first character to an empty box again", async () => {
  layout.compact = true;
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items: [{ session_id: "one", title: "First answer", project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" }] }, etag: '"t"' }
    : { value: poll, etag: '"b"' });
  render(<MemoryRouter initialEntries={["/butler?tab=threads"]}><ButlerModePage /></MemoryRouter>);
  await screen.findByRole("navigation", { name: "Butler threads" });
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.click(composer);
  await userEvent.keyboard("hi");
  expect(composer).toHaveValue("hi");
  expect(composer).toHaveFocus();
  expect(screen.queryByRole("navigation", { name: "Butler threads" })).toBeNull();
  await userEvent.keyboard("{Backspace}{Backspace}");
  expect(screen.getByRole("navigation", { name: "Butler threads" })).toBeVisible();
  expect(composer).toHaveFocus();
});

it("keeps the thread opened while Core archives another one", async () => {
  let items = ["Alpha", "Beta"].map((title) => ({ session_id: title, title, project: bounty, state: "idle", updated_at: "2026-11-20T10:00:00Z" }));
  let finish: () => void = () => undefined;
  setChatSessionArchived.mockImplementation(() => new Promise<void>((resolve) => { finish = () => { items = items.filter((item) => item.title !== "Alpha"); resolve(); }; }));
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items }, etag: `"t${items.length}"` }
    : { value: poll, etag: '"b"' });
  render(<MemoryRouter initialEntries={["/butler?thread=Alpha"]}><ButlerModePage /></MemoryRouter>);
  await userEvent.click(within(await screen.findByRole("region", { name: "Thread: Alpha" })).getByRole("button", { name: "Archive" }));
  await userEvent.click(within(screen.getByRole("navigation", { name: "Butler threads" })).getByRole("button", { name: /^Beta/ }));
  await screen.findByRole("region", { name: "Thread: Beta" });
  await act(async () => finish());
  await waitFor(() => expect(screen.queryByRole("button", { name: /^Alpha/ })).toBeNull());
  expect(screen.getByRole("region", { name: "Thread: Beta" })).toBeVisible();
});

it("adds a proposal's Edit request under the question already typed", async () => {
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
    ? { value: { items: [] }, etag: '"t"' }
    : { value: { ...poll, items: [{ ...wire("Fuzz parser", research, "idle", "idle", "paused"), attention: { kind: "proposal", summary: "Proposed" } }] }, etag: '"b"' });
  render(<MemoryRouter initialEntries={["/butler?chat=Fuzz%20parser"]}><ButlerModePage /></MemoryRouter>);
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "Unsent question");
  const edit = await screen.findByRole("button", { name: "Edit" });
  await userEvent.click(edit);
  await userEvent.click(edit);
  expect(composer).toHaveValue('Unsent question\n\nChange the proposed goal chat "Fuzz parser": ');
});

describe("reversing a bulk change with the same chats still ticked", () => {
  // Core's record of the ticked chat, and whether the board read lists it afterwards.
  const chat = { revision: 3, priority: null as string | null, pin: null as string | null, listed: true };
  beforeEach(() => {
    Object.assign(chat, { revision: 3, priority: null, pin: null, listed: true });
    let read = 0;
    requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads")
      ? { value: { items: [] }, etag: '"t"' }
      : { value: { ...poll, items: chat.listed ? [{ ...wire("Fuzz parser", research, "active", "working", "running", "Working"), session_revision: chat.revision, priority: chat.priority, runtime_pin: chat.pin }] : [] }, etag: `"b${read++}"` });
    setChatSessionPriority.mockImplementation(async (_id: string, change: { priority: string }) => {
      chat.priority = change.priority === "high" ? "high" : null;
      chat.revision += 1;
      return { revision: chat.revision };
    });
    request.mockImplementation(async (path: string, init?: { body?: string }) => {
      if (path.endsWith("/goal/runtime-route")) chat.pin = JSON.parse(init?.body ?? "{}").route === "release" ? "operator" : null;
      return {};
    });
  });
  const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });

  it.each([["lists", true], ["no longer lists", false]])("clears priority at Core's current revision when the board %s the chat", async (_name, listed) => {
    mount();
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select Fuzz parser" }));
    chat.listed = listed;
    await userEvent.click(screen.getByRole("button", { name: "High priority 1" }));
    await settle();
    await userEvent.click(await screen.findByRole("button", { name: "Clear priority 1" }));
    await waitFor(() => expect(setChatSessionPriority.mock.calls).toEqual([
      ["Fuzz parser", { priority: "high" }, 3],
      ["Fuzz parser", { priority: "normal" }, 4],
    ]));
  });

  it("unpins the runtime it just pinned", async () => {
    mount();
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select Fuzz parser" }));
    await userEvent.click(screen.getByRole("button", { name: "Pin runtime 1" }));
    await settle();
    await userEvent.click(await screen.findByRole("button", { name: "Unpin 1" }));
    await waitFor(() => expect(chat.pin).toBeNull());
  });
});

it("applies high priority to a chat whose revision moved since it was selected", async () => {
  // Selected from the full list, but not on the page the board polls.
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    const listed = { ...poll, counts: { active: 1, idle: 0, completed: 0 }, items: [{ ...wire("Fuzz parser", research, "active", "working", "running", "Working"), session_revision: 3 }] };
    return { value: path.includes("order=chat_id") ? listed : { ...listed, items: [] }, etag: '"b"' };
  });
  getChatSession.mockResolvedValue({ id: "Fuzz parser", revision: 4 });
  setChatSessionPriority.mockReset().mockImplementation(async (_id: string, _changes: unknown, revision: number) => {
    if (revision !== 4) throw Object.assign(Object.create(ApiError.prototype) as ApiError, { message: "The chat changed.", status: 409 });
    return { revision: 5 };
  });
  mount();
  await userEvent.click(await screen.findByRole("button", { name: "Select all active" }));
  await userEvent.click(within(await screen.findByRole("region", { name: "Selected goal chats" })).getByRole("button", { name: "High priority 1" }));
  expect(await screen.findByText("Marked high priority for 1 chat.")).toBeVisible();
  expect(setChatSessionPriority.mock.calls.map((call) => call[2])).toEqual([3, 4]);
});
