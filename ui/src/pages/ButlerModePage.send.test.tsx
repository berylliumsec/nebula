import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { ButlerModePage } from "./ButlerModePage";

/*
 * Sending in Butler mode shows the operator's message at once. Core still
 * reads Butler's settings and reserves the thread before the response starts,
 * but the composer must not sit on the typed text while it does.
 */

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

const project = { id: "p1", name: "Research" };
const provider = { id: "prov", name: "Local model", local: true, permitsSensitiveData: false, capabilities: [] };
const config = { backend: "provider", profileId: "prov", model: "m", toolsEnabled: false };

const requestIfChanged = vi.fn();
const getControlAssistantSession = vi.fn();
const getChatAssistantConfig = vi.fn();
const getOrCreateControlAssistantSession = vi.fn();
const streamChat = vi.fn();
const listChatMessages = vi.fn();
const cancelChatTurn = vi.fn();
const getPendingChatTurn = vi.fn();
const request = vi.fn();
const startButlerSideChat = vi.fn();
const setChatSessionArchived = vi.fn();
const api = { requestIfChanged, request, startButlerSideChat, setChatSessionArchived, getControlAssistantSession, getChatAssistantConfig, getOrCreateControlAssistantSession, streamChat, listChatMessages, cancelChatTurn, getPendingChatTurn };

// Core's follow-up queue for the open thread, as the page reads and writes it.
let threadQueue: { revision: number; paused: boolean; items: Array<Record<string, unknown>> };
const queueWrites: Array<Record<string, unknown>> = [];
function queueAnswer(path: string) {
  return path.includes("/queue") ? { value: threadQueue, etag: `"q${threadQueue.revision}"` } : undefined;
}

vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => ({ api, coreState, engagement: project, engagements: [project], providers: [provider], harnesses: [], resourceStatus: { providers: { state: "ready" }, harnesses: { state: "empty" } }, retryResource: vi.fn(), selectEngagement: vi.fn() }),
}));
let coreState = "online";
let bridge: { unsavedSettings?: { projectId: string; savedModel?: string } } | null = null;
vi.mock("../state/ButlerPanelBridge", () => ({ useButlerPanelBridge: () => bridge }));
vi.mock("../components/DialogSystem", () => ({ useConfirmation: () => vi.fn() }));
vi.mock("../hooks/useCompactLayout", () => ({ useCompactLayout: () => false, isNebulaShell: () => false }));
vi.mock("../components/NebulaVoice", () => ({ MicrophoneIcon: () => null }));
vi.mock("../components/ButlerOversight", () => ({ ButlerOversight: () => null }));
vi.mock("../components/ButlerMemory", () => ({ ButlerMemory: () => null }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  bridge = null;
  coreState = "online";
  threadQueue = { revision: 0, paused: false, items: [] };
  queueWrites.length = 0;
  request.mockImplementation(async (path: string, init?: { method?: string; body?: string }) => {
    if (!path.includes("/queue")) throw new Error(`unexpected request ${path}`);
    if (init?.method === "POST") {
      const body = JSON.parse(init.body ?? "{}") as Record<string, unknown>;
      queueWrites.push(body);
      const request = body.request as { messages: unknown[] };
      const item = { id: `item-${queueWrites.length}`, key: body.idempotency_key, status: "queued", request };
      threadQueue = { revision: threadQueue.revision + 1, paused: false, items: body.interrupt ? [item, ...threadQueue.items] : [...threadQueue.items, item] };
    }
    return threadQueue;
  });
  requestIfChanged.mockImplementation(async (path: string) => {
    const queued = queueAnswer(path);
    if (queued) return queued;
    if (path.startsWith("butler/threads")) return { value: { items: [] }, etag: '"t"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  getChatAssistantConfig.mockResolvedValue({ settings: config });
  listChatMessages.mockResolvedValue([]);
  streamChat.mockResolvedValue(undefined);
});

const mount = () => render(<MemoryRouter initialEntries={["/butler?project=p1"]}><ButlerModePage /></MemoryRouter>);
const log = () => screen.getByRole("log", { name: "Butler thread messages" });

it("shows the message and clears the composer before Core reserves the thread", async () => {
  const current = deferred<{ id: string }>();
  getControlAssistantSession.mockReturnValue(current.promise);
  const reserved = deferred<{ id: string }>();
  getOrCreateControlAssistantSession.mockReturnValue(reserved.promise);
  // The response keeps streaming while the hand-off is checked.
  streamChat.mockReturnValue(new Promise(() => undefined));
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "What needs me today?{Enter}");

  // Nothing from Core has answered yet, and the message is already shown.
  expect(composer).toHaveValue("");
  expect(within(log()).getByText("What needs me today?")).toBeVisible();
  expect(within(log()).getByText(/Starting Butler/)).toBeVisible();
  expect(streamChat).not.toHaveBeenCalled();

  current.resolve({ id: "butler" });
  reserved.resolve({ id: "thread-1" });
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  expect(streamChat.mock.calls[0][0]).toMatchObject({ sessionId: "thread-1", messages: [{ role: "user", content: "What needs me today?" }] });
  // The reserved thread's log re-renders after the send starts; the message shows once there.
  await waitFor(() => expect(within(log()).getAllByText("What needs me today?")).toHaveLength(1));
  expect(within(log()).queryByText(/Starting Butler/)).not.toBeInTheDocument();
});

it("asks about goals in two projects with one thread in each, after a reload keeps the goals", async () => {
  const bounty = { id: "p2", name: "Bounty" };
  const goal = (sessionId: string, title: string, where: { id: string; name: string }) => ({ sessionId, title, project: where, section: "active", state: "working", backend: "provider", isSubagent: false, updatedAt: "", now: "Working" });
  // Collected before the reload; the tab keeps them.
  sessionStorage.setItem("nebula.butler.askAbout.v1", JSON.stringify([goal("g1", "Fuzz parser", project), goal("g2", "Install driver", bounty), goal("g3", "Release notes", project)]));
  getControlAssistantSession.mockImplementation(async (projectId: string) => ({ id: `butler-${projectId}` }));
  const firstReservation = deferred<{ id: string }>();
  getOrCreateControlAssistantSession.mockImplementation(async (body: { engagementId: string }) => (
    body.engagementId === project.id ? firstReservation.promise : { id: "thread-p2" }
  ));
  const sent: Record<string, string> = {};
  streamChat.mockImplementation(async (body: { sessionId: string; messages: Array<{ content: string }> }) => { sent[body.sessionId] = body.messages[0].content; });
  let canReadBounty = false;
  listChatMessages.mockImplementation(async (sessionId: string) => {
    if (!sent[sessionId]) return [];
    const homeProject = sessionId === "thread-p1";
    if (!homeProject && !canReadBounty) throw new Error("Synthetic reply read interruption");
    const saved = { engagementId: homeProject ? project.id : bounty.id, createdAt: "2026-12-05T10:00:00Z" };
    return [
      { ...saved, id: `m-${sessionId}`, role: "user", content: sent[sessionId] },
      { ...saved, id: `a-${sessionId}`, role: "assistant", content: homeProject ? "Release notes are ready." : "The driver review is pending." },
      { ...saved, id: `follow-${sessionId}`, role: "user", content: "Separate follow-up" },
      { ...saved, id: `reply-${sessionId}`, role: "assistant", content: "Follow-up answer" },
    ];
  });
  mount();

  const tray = screen.getByRole("group", { name: "Goals in your question" });
  expect(within(tray).getByText("About 3 goals")).toBeVisible();
  expect(screen.getByText(/Starts 2 threads — Research \(2 goals\), Bounty \(1 goal\)/)).toBeVisible();
  await userEvent.type(screen.getByRole("textbox", { name: "Message Butler" }), "Which is closer to done?");
  await userEvent.click(screen.getByRole("button", { name: "Start threads" }));

  // The second reservation can finish while the first is pending. Both IDs
  // must be available before the messages can link to one another.
  await waitFor(() => expect(getOrCreateControlAssistantSession.mock.calls.map(([body]) => body.engagementId)).toEqual(["p1", "p2"]));
  expect(streamChat).not.toHaveBeenCalled();
  firstReservation.resolve({ id: "thread-p1" });
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2));
  expect(streamChat.mock.calls.map(([body]) => body.sessionId)).toEqual(["thread-p1", "thread-p2"]);
  expect(sent["thread-p1"]).toBe('About these chats in this project:\n- "Fuzz parser" (conversation g1). Current status: Working.\n- "Release notes" (conversation g3). Current status: Working.\nAnswer with one section per chat, headed by its title.\nAsked together with Butler threads in other projects: Bounty (thread thread-p2).\n\nWhich is closer to done?');
  expect(sent["thread-p2"]).toContain('- "Install driver" (conversation g2).');
  expect(sent["thread-p2"]).toContain("Asked together with Butler threads in other projects: Research (thread thread-p1).");
  expect(screen.queryByRole("group", { name: "Goals in your question" })).toBeNull();
  expect(sessionStorage.getItem("nebula.butler.askAbout.v1")).toBeNull();

  const combined = await within(log()).findByRole("region", { name: "Combined answer" });
  const research = within(combined).getByRole("region", { name: "Research" });
  const asked = await within(research).findByRole("group", { name: "Asked about" });
  expect(within(asked).getAllByRole("button").map((item) => item.textContent)).toEqual(["Fuzz parser", "Release notes"]);
  const other = within(combined).getByRole("region", { name: "Bounty" });
  expect(await within(other).findByRole("alert")).toHaveTextContent("Could not load this reply");
  expect(within(research).getByText("Release notes are ready.")).toBeVisible();
  canReadBounty = true;
  await userEvent.click(within(other).getByRole("button", { name: "Retry" }));
  expect(await within(other).findByRole("button", { name: "Install driver" })).toBeVisible();
  expect(await within(other).findByText("The driver review is pending.")).toBeVisible();
  expect(within(combined).queryByText("Follow-up answer")).toBeNull();
  await userEvent.click(within(other).getByRole("button", { name: "Open Bounty thread" }));
  await waitFor(() => expect(within(within(log()).getByRole("group", { name: "Asked about" })).getByRole("button", { name: "Install driver" })).toBeVisible());
});

it("puts the message back in the composer when Core cannot start the thread", async () => {
  const current = deferred<{ id: string }>();
  getControlAssistantSession.mockReturnValue(current.promise);
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "Pause the fuzzers{Enter}");
  expect(composer).toHaveValue("");

  current.reject(new Error("Core is restarting."));
  await waitFor(() => expect(composer).toHaveValue("Pause the fuzzers"));
  expect(screen.getByRole("alert")).toHaveTextContent("Core is restarting.");
  expect(within(log()).queryByText("Pause the fuzzers")).not.toBeInTheDocument();
  expect(streamChat).not.toHaveBeenCalled();
});

it("retries only the failed project's goals after a parallel Butler reservation fails", async () => {
  const bounty = { id: "p2", name: "Bounty" };
  sessionStorage.setItem("nebula.butler.askAbout.v1", JSON.stringify([
    { sessionId: "g1", title: "Release notes", project },
    { sessionId: "g2", title: "Driver review", project: bounty },
  ]));
  getControlAssistantSession.mockImplementation(async (id: string) => ({ id: `butler-${id}` }));
  getOrCreateControlAssistantSession
    .mockResolvedValueOnce({ id: "thread-p1" })
    .mockRejectedValueOnce(new Error("Synthetic reservation failure"))
    .mockResolvedValueOnce({ id: "thread-p2" });
  streamChat.mockResolvedValue(undefined);
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "What is blocked?");
  await userEvent.click(screen.getByRole("button", { name: "Start threads" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Butler started threads in Research but not in Bounty");
  expect(composer).toHaveValue("What is blocked?");
  expect(streamChat).toHaveBeenCalledTimes(1);
  const tray = screen.getByRole("group", { name: "Goals in your question" });
  expect(within(tray).getByRole("button", { name: "Remove Driver review from the question" })).toBeVisible();
  expect(tray).not.toHaveTextContent("Release notes");

  await userEvent.click(screen.getByRole("button", { name: /^Start thread$/ }));
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2));
  expect(getOrCreateControlAssistantSession.mock.calls.map(([body]) => body.engagementId)).toEqual(["p1", "p2", "p2"]);
  expect(streamChat.mock.calls[1][0]).toMatchObject({
    sessionId: "thread-p2",
    messages: [{ role: "user", content: expect.stringContaining('"Driver review" (conversation g2 in this project)') }],
  });
});

it("keeps what the operator typed meanwhile when the send fails", async () => {
  const current = deferred<{ id: string }>();
  getControlAssistantSession.mockReturnValue(current.promise);
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "First question{Enter}");
  await userEvent.type(composer, "Second thought");

  current.reject(new Error("Core is restarting."));
  await waitFor(() => expect(composer).toHaveValue("First question\n\nSecond thought"));
});

it("replies in the thread a question just started once Butler has answered it", async () => {
  let threadState = "working";
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) {
      return { value: { items: [{ session_id: "thread-1", title: "What needs me today?", project, state: threadState, updated_at: new Date().toISOString() }] }, etag: `"t-${threadState}"` };
    }
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  getOrCreateControlAssistantSession.mockResolvedValue({ id: "thread-1" });
  const answer = deferred<void>();
  streamChat.mockReturnValueOnce(answer.promise);
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "What needs me today?{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));

  // The composer replies to the thread it just started; New in the list starts another.
  expect(screen.queryByRole("button", { name: "New thread" })).toBeNull();

  threadState = "idle";
  answer.resolve();
  await waitFor(() => expect(composer).toHaveAttribute("placeholder", "Reply in this thread"), { timeout: 3000 });
  await userEvent.type(composer, "And tomorrow?{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2));
  expect(getOrCreateControlAssistantSession).toHaveBeenCalledTimes(1);
  expect(streamChat.mock.calls[1][0]).toMatchObject({ sessionId: "thread-1", messages: [{ role: "user", content: "And tomorrow?" }] });
});

it("replies in a thread opened from the address, such as after a reload", async () => {
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [{ session_id: "thread-1", title: "Earlier", project, state: "idle", updated_at: new Date().toISOString() }] }, etag: '"t"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  render(<MemoryRouter initialEntries={["/butler?project=p1&thread=thread-1"]}><ButlerModePage /></MemoryRouter>);
  await waitFor(() => expect(screen.getByRole("textbox", { name: "Message Butler" })).toHaveAttribute("placeholder", "Reply in this thread"));
  await userEvent.type(screen.getByRole("textbox", { name: "Message Butler" }), "Still there?{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  expect(getOrCreateControlAssistantSession).not.toHaveBeenCalled();
  expect(streamChat.mock.calls[0][0]).toMatchObject({ sessionId: "thread-1" });
});

it("stops a harness-backed thread by its chat turn after a tool step ran", async () => {
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  getOrCreateControlAssistantSession.mockResolvedValue({ id: "thread-1" });
  cancelChatTurn.mockResolvedValue({ id: "chat-turn", status: "cancelled" });
  const thread = { session_id: "thread-1", title: "Check the fuzzers", project, state: "working", turn_id: null, updated_at: "2026-11-26T00:00:00Z" };
  requestIfChanged.mockImplementation(async (path: string) => {
    const queued = queueAnswer(path);
    if (queued) return queued;
    if (path.startsWith("butler/threads")) return { value: { items: [thread] }, etag: '"t1"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  // A harness names its chat turn only on "started"; its tool frames carry the harness turn.
  streamChat.mockImplementation((_request: unknown, onEvent: (event: unknown) => void) => {
    onEvent({ type: "started", turnId: "chat-turn", harnessTurnId: "harness-turn", model: "claude" });
    onEvent({ type: "tool_started", turnId: "harness-turn", toolCallId: "call-1", capability: "Read", arguments: {}, step: 0 });
    return new Promise(() => undefined);
  });
  mount();
  await userEvent.type(screen.getByRole("textbox", { name: "Message Butler" }), "Check the fuzzers{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  await userEvent.click(await screen.findByRole("button", { name: "Stop response" }));

  await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("chat-turn"));
  expect(cancelChatTurn).not.toHaveBeenCalledWith("harness-turn");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("stops a just-started thread from the composer", async () => {
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  getOrCreateControlAssistantSession.mockResolvedValue({ id: "thread-1" });
  cancelChatTurn.mockResolvedValue({ id: "chat-turn", status: "cancelled" });
  const thread = { session_id: "thread-1", title: "Which kernel binary handles wifi?", project, state: "working", turn_id: "chat-turn", updated_at: "2026-12-05T00:00:00Z" };
  requestIfChanged.mockImplementation(async (path: string) => {
    const queued = queueAnswer(path);
    if (queued) return queued;
    if (path.startsWith("butler/threads")) return { value: { items: [thread] }, etag: '"t1"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  streamChat.mockImplementation((_request: unknown, onEvent: (event: unknown) => void) => {
    onEvent({ type: "started", turnId: "chat-turn", model: "m" });
    return new Promise(() => undefined);
  });
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "Which kernel binary handles wifi?{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  await userEvent.click(await screen.findByRole("button", { name: "Stop response" }));
  await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("chat-turn"));
});

let finishStream: () => void = () => undefined;
/** A thread Butler is still answering, opened and set to reply. */
async function answeringThread() {
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  getOrCreateControlAssistantSession.mockResolvedValue({ id: "thread-1" });
  cancelChatTurn.mockResolvedValue({ id: "chat-turn", status: "cancelled" });
  const thread = { session_id: "thread-1", title: "Check the fuzzers", project, state: "working", turn_id: "chat-turn", updated_at: "2026-11-26T00:00:00Z" };
  requestIfChanged.mockImplementation(async (path: string) => {
    const queued = queueAnswer(path);
    if (queued) return queued;
    if (path.startsWith("butler/threads")) return { value: { items: [thread] }, etag: '"t1"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  streamChat.mockImplementation((_request: unknown, onEvent: (event: unknown) => void) => {
    onEvent({ type: "started", turnId: "chat-turn", model: "m" });
    return new Promise((resolve) => { finishStream = () => resolve(undefined); });
  });
  mount();
  await userEvent.type(screen.getByRole("textbox", { name: "Message Butler" }), "Check the fuzzers{Enter}");
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  return screen.getByRole("textbox", { name: "Message Butler" });
}

it("queues a reply in Core while Butler is still answering the thread", async () => {
  const composer = await answeringThread();
  // Nothing typed: the only action is Stop.
  expect(await screen.findByRole("button", { name: "Stop response" })).toBeVisible();
  await userEvent.type(composer, "Also check the parser goal{Enter}");

  await waitFor(() => expect(queueWrites).toHaveLength(1));
  expect(queueWrites[0]).toMatchObject({ action: "enqueue", interrupt: false, request: { session_id: "thread-1", control_assistant: true, messages: [{ role: "user", content: "Also check the parser goal" }] } });
  expect(composer).toHaveValue("");
  const queue = await screen.findByRole("region", { name: "Thread queue" });
  expect(within(queue).getByText("Also check the parser goal")).toBeVisible();
  expect(within(queue).getByRole("status")).toHaveTextContent("1 queued · sent in order when Butler finishes this answer");
  // Queueing does not stop the running answer, and nothing else starts.
  expect(cancelChatTurn).not.toHaveBeenCalled();
  expect(streamChat).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("sends a reply now by putting it first in Core's queue and stopping the answer", async () => {
  const composer = await answeringThread();
  await userEvent.type(composer, "Stop, look at auth instead");
  expect(screen.getByRole("button", { name: "Queue reply" })).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Send now" }));

  await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("chat-turn"));
  expect(queueWrites[0]).toMatchObject({ action: "enqueue", interrupt: true });
  // The stop follows the enqueue, so Core already knows to send this next.
  expect(request.mock.invocationCallOrder.at(-1)!).toBeLessThan(cancelChatTurn.mock.invocationCallOrder[0]);
  expect(composer).toHaveValue("");
});

it("sends a reply now from the keyboard with the send-now shortcut", async () => {
  const composer = await answeringThread();
  await userEvent.type(composer, "Urgent change{Control>}{Enter}{/Control}");
  await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("chat-turn"));
  expect(queueWrites[0]).toMatchObject({ action: "enqueue", interrupt: true, request: { messages: [{ content: "Urgent change" }] } });
});

it("sends a queued reply now from the thread queue", async () => {
  const composer = await answeringThread();
  await userEvent.type(composer, "First follow-up{Enter}");
  const queue = await screen.findByRole("region", { name: "Thread queue" });
  await userEvent.click(within(queue).getByRole("button", { name: "Send queued message 1 now" }));
  await waitFor(() => expect(queueWrites.at(-1)).toMatchObject({ action: "interrupt", item_id: "item-1" }));
  await waitFor(() => expect(cancelChatTurn).toHaveBeenCalledWith("chat-turn"));
});

it("reads the thread again when Core sends a queued reply, even if the thread list never saw it working", async () => {
  const composer = await answeringThread();
  await userEvent.type(composer, "Queued follow-up{Enter}");
  await screen.findByRole("region", { name: "Thread queue" });
  // The answer this device streamed ends (it was stopped, say).
  await act(async () => { finishStream(); });
  const reads = listChatMessages.mock.calls.length;
  // Core sends and finishes the reply between two reads of the thread list.
  threadQueue = { revision: threadQueue.revision + 1, paused: false, items: [{ ...threadQueue.items[0], status: "complete", turn_id: "queued-turn" }] };
  listChatMessages.mockResolvedValue([
    { id: "u1", role: "user", content: "Check the fuzzers" },
    { id: "u2", role: "user", content: "Queued follow-up" },
    { id: "a2", role: "assistant", content: "Queued answer arrived.", createdAt: "2026-11-28T20:42:00Z" },
  ]);
  await waitFor(() => expect(listChatMessages.mock.calls.length).toBeGreaterThan(reads), { timeout: 15_000 });
  expect(await within(log()).findByText("Queued answer arrived.")).toBeVisible();
  // Saved messages, including posted Butler check summaries, show when Core saved them (Eastern by default).
  expect(within(log()).getByText(/^Nov 28(, 2026)?, 3:42\s?PM EST$/)).toHaveAttribute("datetime", "2026-11-28T20:42:00Z");
}, 30_000);

it("keeps the message and warns when Butler's picked model is not saved", async () => {
  bridge = { unsavedSettings: { projectId: "p1", savedModel: "gpt-6-sol" } };
  mount();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.type(composer, "Which model?{Enter}");
  expect(screen.getByRole("alert")).toHaveTextContent("Butler settings aren't saved, so Butler would still answer with gpt-6-sol.");
  expect(composer).toHaveValue("Which model?");
  expect(getOrCreateControlAssistantSession).not.toHaveBeenCalled();
  expect(streamChat).not.toHaveBeenCalled();
});

it("recalls the thread's earlier questions with the arrow keys and copies Butler's answer", async () => {
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [{ session_id: "thread-1", title: "Earlier", project, state: "idle", updated_at: new Date().toISOString() }] }, etag: '"t"' };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  listChatMessages.mockResolvedValue([
    { id: "q1", role: "user", content: "First question", sequence: 1 }, { id: "a1", role: "assistant", content: "First answer", sequence: 2 },
    { id: "q2", role: "user", content: "Second question", sequence: 3 }, { id: "a2", role: "assistant", content: "Second answer", sequence: 4 },
  ]);
  const writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  getControlAssistantSession.mockResolvedValue({ id: "butler" });
  render(<MemoryRouter initialEntries={["/butler?project=p1&thread=thread-1"]}><ButlerModePage /></MemoryRouter>);
  expect(await screen.findByText("Second answer")).toBeVisible();
  const composer = screen.getByRole("textbox", { name: "Message Butler" });
  await userEvent.click(composer);
  await userEvent.keyboard("{ArrowUp}");
  expect(composer).toHaveValue("Second question");
  await userEvent.keyboard("{ArrowUp}");
  expect(composer).toHaveValue("First question");
  await userEvent.keyboard("{ArrowDown}{ArrowDown}");
  expect(composer).toHaveValue("");
  const copyButtons = screen.getAllByRole("button", { name: "Copy message" });
  expect(copyButtons).toHaveLength(4);
  await userEvent.click(copyButtons[3]);
  expect(writeText).toHaveBeenCalledWith("Second answer");
});

it("branches a thread into a side chat and shows the thread and side chats as tabs", async () => {
  const thread = { session_id: "thread-1", title: "Why did the goal stall?", project, state: "working", updated_at: "2026-12-19T10:00:00Z", created_at: "2026-12-19T09:00:00Z" };
  const side = { session_id: "side-1", title: "Race theory", project, state: "idle", updated_at: "2026-12-19T10:01:00Z", created_at: "2026-12-19T10:01:00Z", side_of: "thread-1", forked_from_session_id: "thread-1", forked_from_message_id: "a1", inherited_message_count: 2 };
  let threads = [thread];
  requestIfChanged.mockImplementation(async (path: string) => {
    const queued = queueAnswer(path);
    if (queued) return queued;
    if (path.startsWith("butler/threads")) return { value: { items: threads }, etag: `"t${threads.length}"` };
    return { value: { counts: { active: 0, idle: 0, completed: 0 }, states: { waiting: 0, working: 0, failed: 0 }, projects: [], items: [], next_offset: null, truncated: false }, etag: '"b"' };
  });
  startButlerSideChat.mockImplementation(async () => { threads = [side, thread]; return { id: "side-1", title: "Side chat" }; });
  listChatMessages.mockImplementation(async (sessionId: string) => [
    { id: sessionId === "side-1" ? "c1" : "q1", role: "user", content: "Why did it stall?", createdAt: "2026-12-19T09:00:00Z" },
    { id: sessionId === "side-1" ? "c2" : "a1", role: "assistant", content: "The helper exits early.", createdAt: "2026-12-19T09:01:00Z" },
  ]);
  render(<MemoryRouter initialEntries={["/butler?project=p1&thread=thread-1"]}><ButlerModePage /></MemoryRouter>);

  // The thread is still answering; a side chat may start anyway.
  await userEvent.click(await screen.findByRole("button", { name: "Start a side chat" }));
  await waitFor(() => expect(startButlerSideChat).toHaveBeenCalledWith("thread-1", undefined));

  const tabs = await screen.findByRole("tablist", { name: "Thread and side chats" });
  await waitFor(() => expect(within(tabs).getByRole("tab", { name: "Race theory" })).toHaveAttribute("aria-selected", "true"));
  expect(within(tabs).getByRole("tab", { name: "Main thread" })).toHaveAttribute("aria-selected", "false");
  expect(await screen.findByText("2 earlier messages copied", { exact: false })).toBeVisible();
  // Both messages were copied from the thread; the side chat has none of its own yet.
  expect(within(log()).queryByText("This side chat")).toBeNull();
  expect(within(screen.getByRole("navigation", { name: "Butler threads" })).getByText("Side chat")).toBeVisible();

  // × on the open side chat archives it and returns to the main thread.
  setChatSessionArchived.mockImplementation(async () => { threads = [thread]; });
  await userEvent.click(within(tabs).getByRole("button", { name: "Archive side chat Race theory" }));
  await waitFor(() => expect(setChatSessionArchived).toHaveBeenCalledWith("side-1", true));
  expect(await screen.findByRole("region", { name: "Thread: Why did the goal stall?" })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("tablist", { name: "Thread and side chats" })).toBeNull());

  // Branch from here on a reply branches after that message.
  await waitFor(() => expect(within(log()).getAllByRole("button", { name: "Branch from here" }).length).toBe(1));
  await userEvent.click(within(log()).getByRole("button", { name: "Branch from here" }));
  await waitFor(() => expect(startButlerSideChat).toHaveBeenLastCalledWith("thread-1", "a1"));
});

it("does not report an accepted queued reply as not queued after switching thread", async () => {
  const composer = await answeringThread();
  const other = { session_id: "thread-2", title: "Other thread", project, state: "idle", updated_at: "2026-11-26T00:00:00Z" };
  const thread = { session_id: "thread-1", title: "Check the fuzzers", project, state: "working", turn_id: "chat-turn", updated_at: "2026-11-26T00:00:00Z" };
  const normal = requestIfChanged.getMockImplementation()!;
  requestIfChanged.mockImplementation(async (path: string) => path.startsWith("butler/threads") ? { value: { items: [thread, other] }, etag: '"t2"' } : normal(path));
  const row = await screen.findByRole("button", { name: /Other thread/ }, { timeout: 8000 });
  // Core takes a moment to answer the write it accepted.
  const gate = deferred<void>();
  const core = request.getMockImplementation()!;
  request.mockImplementation(async (path: string, init?: { method?: string; body?: string }) => {
    const answer = await core(path, init);
    if (init?.method === "POST") await gate.promise;
    return answer;
  });
  await userEvent.type(composer, "Also check the parser goal{Enter}");
  await waitFor(() => expect(queueWrites).toHaveLength(1));
  await userEvent.click(row);
  await act(async () => { gate.resolve(); await new Promise((done) => setTimeout(done, 200)); });
  expect(queueWrites).toHaveLength(1);
  // The reply is in its thread's queue, so Enter has nothing to send to the other thread.
  await userEvent.type(screen.getByRole("textbox", { name: /Butler/ }), "{Enter}");
  await act(async () => { await new Promise((done) => setTimeout(done, 200)); });
  expect(screen.queryByText(/not queued/)).not.toBeInTheDocument();
  expect(streamChat).toHaveBeenCalledTimes(1);
}, 20000);

it("reports Core unavailable only when it is offline, not while the page connects", () => {
  coreState = "checking";
  const page = mount();
  expect(screen.queryByText(/Core is unavailable/)).not.toBeInTheDocument();
  page.unmount();
  coreState = "offline";
  mount();
  expect(screen.getByRole("alert")).toHaveTextContent("Core is unavailable");
});

it("keeps an unsaved queue edit out of another thread", async () => {
  const thread = (id: string, title: string) => ({ session_id: id, title, project, state: "working", turn_id: `turn-${id}`, updated_at: "2026-12-25T10:00:00Z" });
  const alphaQueue = { revision: 1, paused: false, items: [{ id: "i1", key: "k1", status: "queued", request: { messages: [{ role: "user", content: "Check the parser" }] } }] };
  const normal = requestIfChanged.getMockImplementation()!;
  requestIfChanged.mockImplementation(async (path: string) => {
    if (path.startsWith("butler/threads")) return { value: { items: [thread("thread-a", "Alpha"), thread("thread-b", "Beta")] }, etag: '"t"' };
    if (path.includes("/queue")) return { value: path.includes("thread-a") ? alphaQueue : { revision: 0, paused: false, items: [] }, etag: `"q-${path}"` };
    return normal(path);
  });
  mount();
  await userEvent.click(await screen.findByRole("button", { name: /Alpha/ }));
  await userEvent.click(await screen.findByLabelText("Edit queued message 1"));
  await userEvent.type(screen.getByLabelText("Edit queued text"), " again");
  await userEvent.click(screen.getAllByRole("button", { name: /Beta/ })[0]);
  await waitFor(() => expect(requestIfChanged.mock.calls.some(([path]) => String(path).includes("thread-b") && String(path).includes("/queue"))).toBe(true));
  await act(async () => { await new Promise((done) => setTimeout(done, 200)); });
  // The message is still queued in Alpha, so Beta must not say that it left the queue.
  expect(screen.queryByText(/left the queue/)).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Edit queued text")).not.toBeInTheDocument();
}, 20000);
