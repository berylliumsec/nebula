import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";
import { App } from "../App";
import { DialogProvider } from "../components/DialogSystem";
import { ThemeProvider } from "../state/ThemeContext";
import { WorkspaceProvider } from "../state/WorkspaceContext";
import { mockChatViewport } from "../test/chatViewport";

vi.mock("../components/ExecutionHistory", () => ({
  ExecutionHistory: ({ onChatAttached }: { onChatAttached: (id: string) => void }) => <button type="button" onClick={() => onChatAttached("s3")}>Attach to chat</button>,
}));

// Work started in one chat (Alpha, s1) and finished after the operator opened
// another (Beta, s2) must never land in the chat that is open by then.

const entity = { created_at: "2026-07-12T10:00:00Z", updated_at: "2026-07-12T11:00:00Z", revision: 1 };
const goalOf = (session: string, objective: string, status = "running") => ({
  ...entity, id: `goal-${session}`, engagement_id: "e1", session_id: session, objective, completion_criteria: ["done"],
  plan: [], status, current_step: 1, usage: {}, metadata: {}, skill_snapshots: [],
});
type Reply = (body: any, init?: RequestInit) => unknown;
let replies: Record<string, Reply>;
let goals: Record<string, ReturnType<typeof goalOf> | undefined>;
let requests: { at: string; body: any }[];
let secretRef: string | null;
let backend: "provider" | "harness";
let streams: Record<string, { signal: AbortSignal; send(event: unknown): void; fail(error: Error): void }>;

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const sent = (at: string) => requests.filter((item) => item.at === at);
const chat = (id: string, title: string) => ({
  ...entity, id, engagement_id: "e1", title, model: "m", backend,
  ...(backend === "harness" ? { harness_profile_id: "h1", harness_session_id: `hs-${id}` } : { provider_profile_id: "p1" }),
  metadata: { message_count: 1 },
});
const saved = (session: string, role = "user", content = `Saved in ${session}`, extra = {}) => ({
  ...entity, id: `m-${session}`, engagement_id: "e1", session_id: session, sequence: 1, role, content, citations: [], usage: {}, ...extra,
});

/** Hold one route's answer until the test opens it. */
function hold(at: string, reply: Reply) {
  let open!: () => void;
  const gate = new Promise<void>((resolve) => { open = resolve; });
  replies[at] = async (body, init) => { await gate; return reply(body, init); };
  return async () => {
    expect(sent(at)).not.toHaveLength(0);
    await act(async () => { open(); await new Promise((resolve) => setTimeout(resolve, 150)); });
  };
}

function streamReply(body: any, init?: RequestInit) {
  const session = body.session_id ?? "s3";
  return new Response(new ReadableStream({
    start(controller) {
      let sequence = 0;
      const send = (event: any) => controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({ epoch: "e", sequence: ++sequence, turn_id: `turn-${session}`, ...event })}\n\n`));
      const fail = (error: Error) => { try { controller.error(error); } catch { /* already closed */ } };
      streams[session] = { signal: init!.signal!, send, fail };
      init!.signal!.addEventListener("abort", () => fail(new DOMException("aborted", "AbortError")));
      send({ type: "started", session_id: session, model: "m", ...(backend === "harness" ? { harness_turn_id: `ht-${session}`, harness_session_id: `hs-${session}` } : {}) });
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

beforeAll(async () => { await import("./SessionsPage"); }, 60_000);

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  mockChatViewport();
  replies = { "POST chat/completions": streamReply };
  goals = {};
  requests = [];
  streams = {};
  secretRef = null;
  backend = "provider";
  URL.createObjectURL = () => "blob:preview";
  URL.revokeObjectURL = () => undefined;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    const path = url.pathname.replace(/^.*\/api\/v1\//, "");
    const at = `${init?.method ?? "GET"} ${path}`;
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    requests.push({ at, body });
    if (replies[at]) {
      const answer = await replies[at](body, init);
      return answer instanceof Response ? answer : json(answer);
    }
    if (Number(url.searchParams.get("offset")) > 0) return json([]);
    const chats = [chat("s1", "Chat Alpha"), chat("s2", "Chat Beta")];
    if (path.endsWith("health")) return json({ status: "ok", version: "3.0.0", mode: "local", runner: "unavailable", human_pty: "unavailable" });
    if (path === "engagements") return json([{ ...entity, id: "e1", name: "Project", description: "", status: "active", tags: [], metadata: {} }]);
    if (path === "providers") return json([{ ...entity, id: "p1", name: "Local", provider_type: "vllm", endpoint: null, enabled: true, is_local: true, secret_ref: secretRef, model_allowlist: ["m"], capabilities: { streaming: true, vision: true, image_input: true }, privacy: { local_only: true, residency: [], permits_sensitive_data: false }, metadata: { default_model: "m" } }]);
    if (path === "harnesses") return json(backend === "harness" ? [{ ...entity, id: "h1", name: "Harness", kind: "codex_app_server", connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session", enabled: true, default_model: "m", privacy: { local_only: true, permits_sensitive_data: true }, capabilities: { models: ["m"], checked_at: entity.updated_at, authentication_state: "verified", steering: true, interruption: true, subagent_control: true, checkpoint_rewind: true } }] : []);
    if (path === "chat-sessions") return json(chats);
    const listed = chats.find((item) => path === `chat-sessions/${item.id}`);
    if (listed) return json(listed);
    const messages = /^chat\/sessions\/(s\d)\/messages$/.exec(path);
    if (messages) return json([saved(messages[1])]);
    const goal = /^chat\/sessions\/(s\d)\/goal$/.exec(path);
    if (goal) return goals[goal[1]] ? json(goals[goal[1]]) : json({ detail: "Goal not found" }, 404);
    if (/^harness-sessions\/.*\/activity$/.test(path)) return json({ session_id: path.split("/")[1], session_status: "idle", busy: false, live: false, detail: "Ready", observed_at: entity.updated_at });
    if (path.endsWith("/queue")) return json({ revision: 1, paused: false, items: [] });
    if (path.endsWith("/pending-turn")) return json(null);
    if (path.endsWith("/task-plans")) return json({ plans: [], directives: [] });
    return json([]);
  }));
});

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const openSession = () => new URLSearchParams(location.search).get("session");
const settle = (ms = 150) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
const composer = () => screen.getByRole("textbox", { name: "Message the analyst assistant" });
const type = (text: string) => fireEvent.change(composer(), { target: { value: text } });
const transcript = () => document.querySelector(".chat-scroll")?.textContent ?? "";

async function open(ready = true) {
  window.history.replaceState({}, "", "/projects/e1/workbench?view=chat&session=s1");
  render(<BrowserRouter><ThemeProvider><WorkspaceProvider><DialogProvider><App /></DialogProvider></WorkspaceProvider></ThemeProvider></BrowserRouter>);
  await screen.findByText("Saved in s1", {}, { timeout: 8_000 });
  if (ready) await waitFor(() => expect(composer()).toBeEnabled());
  const show = screen.queryByRole("button", { name: "Show conversations" });
  if (show) fireEvent.click(show);
  await settle();
}

async function pick(name: "Alpha" | "Beta") {
  const id = name === "Alpha" ? "s1" : "s2";
  const list = await screen.findByLabelText("Conversations");
  fireEvent.click((await within(list).findByTitle(`Chat ${name}`)).closest("button")!);
  await waitFor(() => expect(openSession()).toBe(id));
  await screen.findByText(`Saved in ${id}`);
  await settle();
}

async function say(text: string, session: string) {
  type(text);
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(streams[session]).toBeDefined());
  await settle();
}

const imageReply = () => ({ artifact_id: "img-1", preview_artifact_id: "img-1p", media_type: "image/png", width: 1, height: 1 });
const attach = () => fireEvent.change(screen.getByLabelText("Choose image attachments"), { target: { files: [new File(["x"], "alpha.png", { type: "image/png" })] } });

it("keeps an unsent image with the chat it was attached in", async () => {
  replies["POST chat/images"] = imageReply;
  await open();
  attach();
  await screen.findByAltText("alpha.png");
  await pick("Beta");
  expect(screen.queryByAltText("alpha.png")).toBeNull();
  await say("Hello Beta", "s2");
  expect(JSON.stringify(sent("POST chat/completions")[0].body)).not.toContain("img-1");
  await pick("Alpha");
  expect(screen.getByAltText("alpha.png")).toBeInTheDocument();
  await say("Hello Alpha", "s1");
  expect(JSON.stringify(sent("POST chat/completions")[1].body)).toContain("img-1");
  expect(screen.queryByRole("list", { name: "Image attachments" })).toBeNull();
}, 30_000);

it("says when an attached image is too tall to read in full", async () => {
  replies["POST chat/images"] = () => ({ ...imageReply(), notice: "This image is too tall to read in full. Crop it or attach it in parts." });
  await open();
  attach();
  await screen.findByAltText("alpha.png");
  expect(screen.getByText(/alpha\.png: This image is too tall to read in full\. Crop it or attach it in parts\./)).toBeVisible();
}, 30_000);

it("attaches an image that finishes uploading after a switch to its own chat, without holding the open one", async () => {
  const finish = hold("POST chat/images", imageReply);
  await open();
  attach();
  await waitFor(() => expect(sent("POST chat/images")).toHaveLength(1));
  expect(screen.getByText("Adding image…")).toBeVisible();
  await pick("Beta");
  type("Hello Beta");
  expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
  await finish();
  expect(screen.queryByAltText("alpha.png")).toBeNull();
  await pick("Alpha");
  expect(screen.getByAltText("alpha.png")).toBeInTheDocument();
}, 30_000);

it("a slow Stop leaves the chat opened meanwhile streaming", async () => {
  await open();
  await say("Question for Alpha", "s1");
  const finish = hold("POST chat/turns/turn-s1/cancel", () => ({ ...entity, id: "turn-s1", session_id: "s1", engagement_id: "e1", status: "cancelled" }));
  fireEvent.click(screen.getByRole("button", { name: "Stop response" }));
  await pick("Beta");
  await say("Question for Beta", "s2");
  await finish();
  expect(sent("POST chat/turns/turn-s1/cancel")).toHaveLength(1);
  expect(streams.s2.signal.aborted).toBe(false);
  expect(screen.getByRole("button", { name: "Stop response" })).toBeInTheDocument();
}, 30_000);

it("a slow harness Stop neither ends the open chat's response nor reopens its own chat", async () => {
  backend = "harness";
  await open();
  await say("Question for Alpha", "s1");
  const finish = hold("POST harness-turns/ht-s1/stop", () => ({}));
  fireEvent.click(screen.getByRole("button", { name: "Stop response" }));
  await waitFor(() => expect(sent("POST harness-turns/ht-s1/stop")).toHaveLength(1));
  await pick("Beta");
  await say("Question for Beta", "s2");
  const reads = sent("GET chat/sessions/s1/messages").length;
  await finish();
  expect(streams.s2.signal.aborted).toBe(false);
  expect(sent("GET chat/sessions/s1/messages")).toHaveLength(reads);
  expect(openSession()).toBe("s2");
}, 30_000);

it("a slow goal Pause does not show its goal in the chat opened meanwhile", async () => {
  goals.s1 = goalOf("s1", "Alpha objective");
  await open();
  const finish = hold("POST chat/sessions/s1/goal/actions", () => ({ ...goals.s1, status: "paused", revision: 2 }));
  fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
  await pick("Beta");
  await finish();
  expect(screen.queryAllByText("Alpha objective")).toHaveLength(0);
}, 30_000);

it("a slow goal Resume does not reopen its chat", async () => {
  goals.s1 = goalOf("s1", "Alpha objective", "paused");
  await open();
  const finish = hold("POST chat/sessions/s1/goal/actions", () => ({ ...goals.s1, status: "running", revision: 2 }));
  fireEvent.click(await screen.findByRole("button", { name: "Resume" }));
  await pick("Beta");
  const reads = sent("GET chat/sessions/s1/messages").length;
  await finish();
  expect(openSession()).toBe("s2");
  expect(sent("GET chat/sessions/s1/messages")).toHaveLength(reads);
}, 30_000);

it("leaving a goal's streaming turn does not carry its goal into the next chat", async () => {
  goals.s1 = goalOf("s1", "Alpha objective");
  await open();
  await screen.findAllByText("Alpha objective");
  await say("Work on it", "s1");
  // Any read of Alpha's goal from here on answers after Beta's own.
  replies["GET chat/sessions/s1/goal"] = async () => { await new Promise((resolve) => setTimeout(resolve, 400)); return goals.s1; };
  await pick("Beta");
  await settle(600);
  expect(screen.queryAllByText("Alpha objective")).toHaveLength(0);
}, 30_000);

it("a slow goal clone does not leave the chat opened meanwhile", async () => {
  goals.s1 = goalOf("s1", "Alpha objective");
  await open();
  const finish = hold("POST chat/goal-conversations", () => ({ session: chat("s3", "Clone"), goal: goalOf("s3", "Cloned objective", "draft") }));
  replies["POST chat/sessions/s3/goal/actions"] = () => goalOf("s3", "Cloned objective");
  fireEvent.click(await screen.findByRole("button", { name: "Clone goal" }));
  fireEvent.click(screen.getByRole("button", { name: "Start in new chat" }));
  await waitFor(() => expect(sent("POST chat/goal-conversations")).toHaveLength(1));
  await pick("Beta");
  await finish();
  await waitFor(() => expect(sent("POST chat/sessions/s3/goal/actions")).toHaveLength(1));
  await settle(300);
  expect(openSession()).toBe("s2");
  expect(screen.queryAllByText("Cloned objective")).toHaveLength(0);
}, 30_000);

it("a message still being checked when another chat opens is kept unsent in its own chat", async () => {
  secretRef = "vault:key";
  const status = { available: true, state: "available", persistence: "vault" };
  await open();
  const finish = hold("GET credentials/vault%3Akey/status", () => status);
  type("Meant for Alpha");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(sent("GET credentials/vault%3Akey/status")).toHaveLength(1));
  await pick("Beta");
  type("Beta draft");
  await finish();
  expect(transcript()).not.toContain("Meant for Alpha");
  expect(composer()).toHaveValue("Beta draft");
  expect(sent("POST chat/completions")).toHaveLength(0);
  expect(screen.getByText(/Not sent: another chat was opened first/)).toBeInTheDocument();
  await pick("Alpha");
  expect(composer()).toHaveValue("Meant for Alpha");
}, 30_000);

it("a failed response's history read does not replace the chat opened meanwhile", async () => {
  await open();
  await say("Question for Alpha", "s1");
  const finish = hold("GET chat/sessions/s1/messages", () => [saved("s1")]);
  const reads = sent("GET chat/sessions/s1/messages").length;
  streams.s1.send({ type: "error", detail: "Provider failed", code: "provider_failed" });
  await waitFor(() => expect(sent("GET chat/sessions/s1/messages").length).toBeGreaterThan(reads));
  await pick("Beta");
  await finish();
  expect(openSession()).toBe("s2");
  expect(transcript()).toContain("Saved in s2");
}, 30_000);

it("slow harness guidance does not clear the draft of the chat opened meanwhile", async () => {
  backend = "harness";
  await open();
  await say("Question for Alpha", "s1");
  const finish = hold("POST harness-turns/ht-s1/steer", () => ({}));
  type("Guidance");
  fireEvent.submit(composer().closest("form")!);
  await waitFor(() => expect(sent("POST harness-turns/ht-s1/steer")).toHaveLength(1));
  await pick("Beta");
  type("Beta draft");
  await finish();
  expect(composer()).toHaveValue("Beta draft");
}, 30_000);

it("a slow message edit does not replace the transcript of the chat opened meanwhile", async () => {
  await open();
  const finish = hold("POST chat/sessions/s1/rewind", () => ({ session: chat("s1", "Chat Alpha"), messages: [], replaced: [saved("s1")] }));
  fireEvent.click(screen.getByRole("button", { name: "Edit message" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Edit message" }), { target: { value: "Reworded for Alpha" } });
  fireEvent.submit(screen.getByRole("textbox", { name: "Edit message" }).closest("form")!);
  await waitFor(() => expect(sent("POST chat/sessions/s1/rewind")).toHaveLength(1));
  await pick("Beta");
  await finish();
  expect(transcript()).toContain("Saved in s2");
  expect(transcript()).not.toContain("Reworded for Alpha");
  expect(sent("POST chat/completions")).toHaveLength(0);
  await pick("Alpha");
  expect(composer()).toHaveValue("Reworded for Alpha");
}, 30_000);

it("a slow fork does not leave the chat opened meanwhile", async () => {
  await open();
  const finish = hold("POST chat/sessions/s1/fork", () => ({ ...chat("s3", "Fork of Alpha"), parent_session_id: "s1" }));
  fireEvent.click(screen.getByRole("button", { name: /fork|branch/i }));
  await waitFor(() => expect(sent("POST chat/sessions/s1/fork")).toHaveLength(1));
  await pick("Beta");
  await finish();
  expect(openSession()).toBe("s2");
}, 30_000);

it("a slow harness retry does not reopen its chat", async () => {
  backend = "harness";
  await open();
  await say("Question for Alpha", "s1");
  // The failed turn stays on screen while its saved history cannot be read.
  replies["GET chat/sessions/s1/messages"] = () => json({ detail: "Unavailable" }, 500);
  streams.s1.send({ type: "error", detail: "Harness failed", code: "harness_failed" });
  const retry = await screen.findByRole("button", { name: "Retry as linked turn" });
  const finish = hold("POST harness-turns/ht-s1/retry", () => ({}));
  fireEvent.click(retry);
  fireEvent.click(await screen.findByRole("button", { name: "Start retry" }));
  await waitFor(() => expect(sent("POST harness-turns/ht-s1/retry")).toHaveLength(1));
  await pick("Beta");
  await finish();
  expect(openSession()).toBe("s2");
}, 30_000);

it("a slow Always allow on this host still approves the command but does not take over the open chat", async () => {
  const approval = { ...entity, id: "a1", engagement_id: "e1", status: "pending", exact_request: { tool_name: "ssh.lab.run_command", arguments: { command: "id" } }, expected_effects: [] };
  replies["GET chat/sessions/s1/pending-turn"] = () => ({ ...entity, id: "turn-s1", session_id: "s1", status: "waiting_approval", approval_id: "a1", tool_call_ids: ["c1"] });
  replies["GET chat/sessions/s1/state"] = () => ({ schema: "nebula.session-state/v1", session_id: "s1", revision: 1, turn_id: "turn-s1", harness_turn_id: null, execution: "waiting_approval", busy: true, detail: "", connection: "connected", actions: [], decisions: [], pending: [{ id: "a1", kind: "approval", status: "pending", turn_id: "turn-s1" }] });
  replies["GET approvals/a1"] = () => approval;
  replies["POST approvals/a1/decision"] = () => ({ ...approval, status: "approved" });
  replies["POST chat/turns/turn-s1/resume"] = (_body, init) => streamReply({ session_id: "s1" }, init);
  await open();
  const finish = hold(`PUT ssh-environments/lab`, () => ({ ...entity, alias: "lab" }));
  fireEvent.click(await screen.findByRole("button", { name: "Always allow on this host" }));
  await waitFor(() => expect(sent("PUT ssh-environments/lab")).toHaveLength(1));
  await pick("Beta");
  await finish();
  await waitFor(() => expect(sent("POST approvals/a1/decision")).toHaveLength(1));
  await settle(300);
  type("Hello Beta");
  expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
}, 30_000);

const failure = () => json({ detail: "Alpha's action failed" }, 500);
const activity = (session: string, extra: object) => ({
  schema_version: "nebula.harness-activity/v2", id: `event-${session}`, type: "item_upsert", vendor: "claude_agent_sdk",
  harness_turn_id: `ht-${session}`, harness_session_id: `hs-${session}`, item_status: "in_progress", payload: {}, ...extra,
});
const conversationAction = async (title: string, action: string | RegExp) => {
  fireEvent.click(screen.getByRole("button", { name: `More actions for ${title}` }));
  fireEvent.click(await screen.findByRole("menuitem", { name: action }));
};

it("a linked chat that opens slowly does not replace the chat chosen meanwhile", async () => {
  await open();
  const visit = async (query: string) => {
    await act(async () => { window.history.pushState({}, "", `/projects/e1/workbench?${query}`); window.dispatchEvent(new PopStateEvent("popstate")); });
  };
  await visit("view=activity&session=s1");
  const finish = hold("GET chat-sessions/s3", () => chat("s3", "Attached"));
  fireEvent.click(await screen.findByRole("button", { name: "Attach to chat" }));
  await waitFor(() => expect(sent("GET chat-sessions/s3")).toHaveLength(1));
  await visit("view=chat&session=s2");
  await screen.findByText("Saved in s2");
  await finish();
  expect(openSession()).toBe("s2");
  expect(transcript()).toContain("Saved in s2");
}, 30_000);

it.each([
  ["Stop subagent", "POST harness-turns/ht-s1/tasks/task-1/stop", { item_id: "task-1", item_kind: "subagent", item_status: "running", title: "Look around", payload: { task_id: "task-1", task_type: "local_agent", stoppable: true } }],
  ["Rewind", "POST harness-sessions/hs-other/checkpoints/rewind", { type: "checkpoint", item_id: "cp-1", harness_session_id: "hs-other", item_status: "completed" }],
] as const)("a failed %s is not reported in the chat opened meanwhile", async (name, route, event) => {
  backend = "harness";
  await open();
  await say("Question for Alpha", "s1");
  await act(async () => { streams.s1.send(activity("s1", event)); });
  await settle();
  document.querySelectorAll<HTMLButtonElement>(".chat-scroll button[aria-expanded='false']").forEach(button => fireEvent.click(button));
  await settle();
  document.querySelectorAll<HTMLButtonElement>(".chat-scroll button[aria-expanded='false']").forEach(button => fireEvent.click(button));
  const finish = hold(route, failure);
  fireEvent.click((await screen.findAllByRole("button", { name: new RegExp(name) }))[0]);
  if (name === "Rewind") fireEvent.click(await screen.findByRole("button", { name: "Rewind files" }));
  await waitFor(() => expect(sent(route)).toHaveLength(1));
  await pick("Beta");
  await finish();
  expect(screen.queryByText(/Alpha's action failed/)).toBeNull();
}, 30_000);

it.each(["saved", "refused"])("a slow Continue as mission that is %s leaves the chat opened meanwhile alone", async (outcome) => {
  backend = "harness";
  await open();
  const finish = hold("POST missions", () => outcome === "saved" ? { ...entity, id: "run-1", engagement_id: "e1", name: "Continue", objective: "x", status: "queued", metadata: {} } : failure());
  await conversationAction("Chat Alpha", "Continue as mission");
  await waitFor(() => expect(sent("POST missions")).toHaveLength(1));
  await pick("Beta");
  await finish();
  expect(new URLSearchParams(location.search).get("view")).toBe("chat");
  expect(screen.queryByText(/Alpha's action failed/)).toBeNull();
}, 30_000);

it("a slow side chat neither blocks nor reports in the chat opened meanwhile", async () => {
  await open();
  const finish = hold("POST chat/sessions/s1/fork", failure);
  const openTools = () => fireEvent.click(screen.getByRole("button", { name: "Chat tools" }));
  openTools();
  fireEvent.click(screen.getByRole("button", { name: /^New side chat/ }));
  await waitFor(() => expect(sent("POST chat/sessions/s1/fork")).toHaveLength(1));
  await pick("Beta");
  openTools();
  expect(screen.getByRole("button", { name: /^New side chat/ })).toBeEnabled();
  await finish();
  expect(screen.queryByText(/Alpha's action failed/)).toBeNull();
}, 30_000);

it("a slow harness answer neither blocks nor reports in the chat opened meanwhile", async () => {
  backend = "harness";
  replies["GET harness-turns/ht-s1/interactions"] = () => [{ ...entity, id: "i1", harness_turn_id: "ht-s1", status: "pending", kind: "user_input", prompt: "Which host?", questions: [{ id: "host", question: "Host" }] }];
  await open();
  await say("Question for Alpha", "s1");
  await act(async () => { streams.s1.send(activity("s1", { type: "interaction", item_id: "i1", item_status: "waiting_input" })); });
  const finish = hold("POST harness-interactions/i1/decision", failure);
  fireEvent.click(await screen.findByRole("button", { name: "Decline" }));
  await waitFor(() => expect(sent("POST harness-interactions/i1/decision")).toHaveLength(1));
  await pick("Beta");
  await say("Question for Beta", "s2");
  replies["POST harness-turns/ht-s2/steer"] = () => ({});
  type("Guidance for Beta");
  fireEvent.submit(composer().closest("form")!);
  await waitFor(() => expect(sent("POST harness-turns/ht-s2/steer")).toHaveLength(1));
  await finish();
  expect(screen.queryByText(/Alpha's action failed/)).toBeNull();
}, 30_000);

it("Stop cancels the open chat's turn, not one remembered from the chat left", async () => {
  const waiting = (session: string, approval: string) => ({ ...entity, id: `turn-${session}`, session_id: session, status: "waiting_approval", approval_id: approval, tool_call_ids: [] });
  const approval = (id: string, status: string) => ({ ...entity, id, engagement_id: "e1", status, exact_request: { tool_name: "terminal.run", arguments: {} }, expected_effects: [] });
  for (const session of ["s1", "s2"]) {
    replies[`GET chat/sessions/${session}/pending-turn`] = () => waiting(session, `a-${session}`);
    replies[`GET chat/sessions/${session}/state`] = () => ({ schema: "nebula.session-state/v1", session_id: session, revision: 1, turn_id: `turn-${session}`, harness_turn_id: null, execution: "waiting_approval", busy: true, detail: "", connection: "connected", actions: [], decisions: [], pending: [] });
    replies[`POST chat/turns/turn-${session}/cancel`] = () => ({ ...waiting(session, `a-${session}`), engagement_id: "e1", status: "cancelled" });
  }
  // Alpha's decision is recorded, so its turn is known without a stream.
  replies["GET approvals/a-s1"] = () => approval("a-s1", "approved");
  replies["GET approvals/a-s2"] = () => approval("a-s2", "pending");
  await open();
  await pick("Beta");
  fireEvent.click((await screen.findAllByRole("button", { name: /^Stop/ }))[0]);
  await waitFor(() => expect(requests.filter(item => item.at.endsWith("/cancel")).map(item => item.at)).toEqual(["POST chat/turns/turn-s2/cancel"]));
}, 30_000);

it("a slow delete does not close the chat opened meanwhile or lose its draft", async () => {
  await open();
  const finish = hold("DELETE chat-sessions/s1", () => null);
  await conversationAction("Chat Alpha", /^Delete(?! all)/);
  fireEvent.click(await screen.findByRole("button", { name: "Delete conversation" }));
  await waitFor(() => expect(sent("DELETE chat-sessions/s1")).toHaveLength(1));
  await pick("Beta");
  type("Beta draft");
  await finish();
  expect(openSession()).toBe("s2");
  expect(composer()).toHaveValue("Beta draft");
}, 30_000);

it("a slow rename does not close the name field opened since on another chat", async () => {
  await open();
  const finish = hold("PATCH chat-sessions/s1", () => ({ ...chat("s1", "Alpha renamed"), revision: 2 }));
  await conversationAction("Chat Alpha", /Rename/);
  const field = () => screen.getByRole("textbox", { name: /^Rename conversation/ });
  fireEvent.change(field(), { target: { value: "Alpha renamed" } });
  fireEvent.submit(field().closest("form")!);
  await waitFor(() => expect(sent("PATCH chat-sessions/s1")).toHaveLength(1));
  await conversationAction("Chat Beta", /Rename/);
  fireEvent.change(field(), { target: { value: "Beta typed" } });
  await finish();
  expect(field()).toHaveValue("Beta typed");
}, 30_000);

it("the artifact panel ignores a read that finishes after another command's artifacts were opened", async () => {
  const artifact = (id: string) => ({ id, sha256: "a".repeat(64), size: 4, filename: `${id}.txt`, media_type: "text/plain", metadata: { kind: "stdout", searchable: true } });
  const read = (id: string) => ({ artifact_id: id, filename: `${id}.txt`, searchable: true, starting_line: 1, lines: [{ line: 1, text: `text of ${id}` }] });
  for (const n of ["1", "2"]) replies[`GET tool-calls/c${n}/artifacts`] = () => [artifact(`out${n}`)];
  replies["POST artifacts/out2/output/read"] = () => read("out2");
  await open();
  await say("Question for Alpha", "s1");
  for (const n of ["1", "2"]) {
    streams.s1.send({ type: "tool_started", tool_call_id: `c${n}`, capability: `tool${n}`, arguments: {} });
    streams.s1.send({ type: "tool_completed", tool_call_id: `c${n}`, capability: `tool${n}`, status: "succeeded", summary: "ok", evidence_ids: [], artifacts: [] });
  }
  await settle();
  fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
  await settle();
  const [first, second] = screen.getAllByRole("button", { name: "Artifacts" });
  const finish = hold("POST artifacts/out1/output/read", () => read("out1"));
  fireEvent.click(first);
  await waitFor(() => expect(screen.getByRole("button", { name: "Read excerpt" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Read excerpt" }));
  await waitFor(() => expect(sent("POST artifacts/out1/output/read")).toHaveLength(1));
  fireEvent.click(screen.getByRole("button", { name: "Close artifact inspector" }));
  fireEvent.click(second);
  const panel = await screen.findByRole("dialog", { name: "tool2 artifacts" });
  await waitFor(() => expect(within(panel).getByRole("button", { name: "Read excerpt" })).toBeEnabled());
  fireEvent.click(within(panel).getByRole("button", { name: "Read excerpt" }));
  await within(panel).findByText("1: text of out2");
  await finish();
  expect(within(panel).getByText("1: text of out2")).toBeInTheDocument();
  expect(within(panel).queryByText("1: text of out1")).toBeNull();
}, 30_000);

it("names the conversation when an action on one that is not open fails", async () => {
  replies["PATCH chat-sessions/s2"] = () => json({ detail: "The chat is still working." }, 409);
  await open();
  fireEvent.click(screen.getByRole("button", { name: "More actions for Chat Beta" }));
  fireEvent.click(within(await screen.findByRole("menu", { name: "Actions for Chat Beta" })).getByRole("menuitem", { name: "Archive" }));
  const notice = () => document.querySelector(".chat-recovery-notice [role=alert]");
  await waitFor(() => expect(notice()).toHaveTextContent("Chat Beta: The chat is still working."));
  // The open conversation's own failure needs no name.
  replies["PATCH chat-sessions/s1"] = () => json({ detail: "The chat is still working." }, 409);
  fireEvent.click(screen.getByRole("button", { name: "More actions for Chat Alpha" }));
  fireEvent.click(within(await screen.findByRole("menu", { name: "Actions for Chat Alpha" })).getByRole("menuitem", { name: "Archive" }));
  await waitFor(() => expect(notice()).toHaveTextContent("The chat is still working."));
  expect(notice()).not.toHaveTextContent(/Chat (Alpha|Beta)/);
}, 30_000);

// A send that never reached Core's history gives the operator's message back.
const history = (...extra: string[]) => () => [saved("s1"), ...extra.map((content, index) => saved("s1", "user", content, { id: `m-new-${index}`, sequence: index + 2 }))];
const press = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));
const lost = () => { throw new TypeError("Failed to fetch"); };
const editAlpha = (text: string) => {
  replies["POST chat/sessions/s1/rewind"] = () => ({ session: chat("s1", "Chat Alpha"), messages: [], replaced: [{ ...saved("s1"), metadata: { replaced_at: entity.updated_at, replaced_group_id: "g" } }] });
  press("Edit message");
  fireEvent.change(screen.getByRole("textbox", { name: "Edit message" }), { target: { value: text } });
  press("Resend");
};

it.each([
  ["refused with 422", () => json({ detail: "Core refused this request" }, 422), /Not sent; your message is kept\. Core refused this request/],
  ["refused with 409", () => json({ detail: "Project is held" }, 409), /Not sent; your message is kept\. Project is held/],
  ["lost on the network", lost, /Not confirmed as sent; your message is kept/],
] as const)("a send %s returns its text, image and excerpt beside newer typing", async (_name, reply, notice) => {
  replies["POST chat/images"] = imageReply;
  const finish = hold("POST chat/completions", reply);
  await open();
  attach();
  await screen.findByAltText("alpha.png");
  const source = screen.getByText("Saved in s1");
  const range = document.createRange();
  range.selectNodeContents(source);
  document.getSelection()!.removeAllRanges();
  document.getSelection()!.addRange(range);
  fireEvent.pointerUp(source);
  fireEvent.click(await screen.findByRole("button", { name: "Add context to chat" }));
  await screen.findByLabelText("Selected context pack");
  type("A long prompt");
  press("Send message");
  await waitFor(() => expect(sent("POST chat/completions")).toHaveLength(1));
  expect(composer()).toHaveValue("");
  type("Next thought");
  await finish();
  await waitFor(() => expect(composer()).toHaveValue("A long prompt\n\nNext thought"));
  expect(screen.getByAltText("alpha.png")).toBeInTheDocument();
  expect(screen.getByLabelText("Selected context pack")).toHaveTextContent("1 selection");
  expect(screen.getByText(notice)).toBeInTheDocument();
  await settle(500);
  expect(sent("POST chat/completions")).toHaveLength(1);
}, 30_000);

it("a lost send that Core did save is shown as saved and not offered again", async () => {
  replies["POST chat/completions"] = lost;
  await open();
  replies["GET chat/sessions/s1/messages"] = history("A long prompt");
  type("A long prompt");
  press("Send message");
  await screen.findByText(/Core saved this message/);
  expect(transcript()).toContain("A long prompt");
  expect(composer()).toHaveValue("");
}, 30_000);

it("an unconfirmed message leaves the composer once Core's history shows it", async () => {
  replies["POST chat/completions"] = lost;
  await open();
  type("A long prompt");
  press("Send message");
  await waitFor(() => expect(composer()).toHaveValue("A long prompt"));
  type("A long prompt\n\nNext thought");
  replies["GET chat/sessions/s1/messages"] = history("A long prompt");
  press("Reload conversation");
  await waitFor(() => expect(composer()).toHaveValue("Next thought"));
  expect(screen.getByText(/Core did save your earlier message/)).toBeInTheDocument();
}, 30_000);

it("a message left behind before Core answered waits in its own chat", async () => {
  replies["POST chat/completions"] = (_body, init) => new Promise((_resolve, reject) => { init!.signal!.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))); });
  await open();
  type("Meant for Alpha");
  press("Send message");
  await waitFor(() => expect(sent("POST chat/completions")).toHaveLength(1));
  await pick("Beta");
  expect(composer()).toHaveValue("");
  await pick("Alpha");
  await waitFor(() => expect(composer()).toHaveValue("Meant for Alpha"));
  expect(screen.getByText(/Not confirmed as sent/)).toBeInTheDocument();
  expect(sent("POST chat/completions")).toHaveLength(1);
}, 30_000);

it("an edit that cannot be sent leaves the conversation and the wording alone", async () => {
  replies["GET providers"] = () => [{ ...entity, id: "p1", name: "Local", provider_type: "vllm", endpoint: null, enabled: false, is_local: true, secret_ref: null, model_allowlist: ["m"], capabilities: { streaming: true }, privacy: { local_only: true, residency: [], permits_sensitive_data: false }, metadata: { default_model: "m" } }];
  await open(false);
  editAlpha("My corrected wording");
  await screen.findByText(/the conversation is unchanged\. This chat's assistant is not available/);
  expect(screen.getByRole("textbox", { name: "Edit message" })).toHaveValue("My corrected wording");
  expect(sent("POST chat/sessions/s1/rewind")).toHaveLength(0);
}, 30_000);

it("an edit refused after its rewind returns above the composer's draft", async () => {
  replies["POST chat/completions"] = () => json({ detail: "Core refused this request" }, 422);
  replies["GET chat/sessions/s1/messages"] = () => [saved("s1", "user", "Saved in s1", { content_blocks: [{ type: "text", text: "Saved in s1" }, { type: "image", artifact_id: "img-1", media_type: "image/png", alt: "alpha.png" }] })];
  await open();
  type("Unrelated draft");
  replies["GET chat/sessions/s1/messages"] = () => [];
  editAlpha("My corrected wording");
  await waitFor(() => expect(composer()).toHaveValue("My corrected wording\n\nUnrelated draft"));
  expect(screen.getByRole("button", { name: "Remove alpha.png" })).toBeInTheDocument();
  expect(sent("POST chat/completions")).toHaveLength(1);
}, 30_000);

const vaultReady = () => ({ available: true, state: "available", persistence: "vault" });

it("a second Send while the credential is checked does not send the message twice", async () => {
  secretRef = "vault:key";
  await open();
  const finish = hold("GET credentials/vault%3Akey/status", vaultReady);
  type("Only once");
  const send = screen.getByRole("button", { name: "Send message" });
  fireEvent.click(send);
  await settle(50);
  expect(send).toBeDisabled();
  fireEvent.submit(composer().closest("form")!);
  await finish();
  expect(sent("POST chat/completions")).toHaveLength(1);
}, 30_000);

it("a refused credential check lets the message be sent again", async () => {
  secretRef = "vault:key";
  await open();
  replies["GET credentials/vault%3Akey/status"] = () => ({ available: false, state: "missing", persistence: "vault" });
  type("Try again");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await settle();
  expect(sent("POST chat/completions")).toHaveLength(0);
  replies["GET credentials/vault%3Akey/status"] = vaultReady;
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await settle();
  expect(sent("POST chat/completions")).toHaveLength(1);
}, 30_000);

it("text and an image added while the credential is checked stay in the composer", async () => {
  secretRef = "vault:key";
  replies["POST chat/images"] = () => ({ artifact_id: "img-1", preview_artifact_id: "img-1p", media_type: "image/png", width: 1, height: 1 });
  await open();
  const finish = hold("GET credentials/vault%3Akey/status", vaultReady);
  type("First");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await settle(50);
  type("The next message");
  fireEvent.change(screen.getByLabelText("Choose image attachments"), { target: { files: [new File(["x"], "next.png", { type: "image/png" })] } });
  await screen.findByAltText("next.png");
  await finish();
  expect(sent("POST chat/completions")[0].body.messages).toEqual([expect.objectContaining({ content: "First" })]);
  expect(composer()).toHaveValue("The next message");
  expect(screen.getByAltText("next.png")).toBeInTheDocument();
}, 30_000);

it("text typed while harness guidance is sent stays in the composer", async () => {
  backend = "harness";
  await open();
  await say("Question", "s1");
  const finish = hold("POST harness-turns/ht-s1/steer", () => ({}));
  type("Guidance");
  fireEvent.submit(composer().closest("form")!);
  await waitFor(() => expect(sent("POST harness-turns/ht-s1/steer")).toHaveLength(1));
  type("The next message");
  await finish();
  expect(composer()).toHaveValue("The next message");
}, 30_000);

it("earlier messages can be loaded in a chat opened while another chat's were loading", async () => {
  const page = (session: string) => Array.from({ length: 61 }, (_, index) => saved(session, "user", index === 60 ? `Saved in ${session}` : `Row ${index}`, {
    id: `m-${session}-${index}`, sequence: index + 1,
    ...(index < 58 ? { metadata: { retraction_id: "r1", retracted_at: entity.updated_at } } : {}),
  }));
  const older = { s1: 0, s2: 0 };
  const base = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    const session = /chat\/sessions\/(s[12])\/messages$/.exec(url.pathname)?.[1] as "s1" | "s2" | undefined;
    if (!session) return base(input, init);
    if (![...url.searchParams.keys()].some((key) => key.startsWith("before"))) return json(page(session));
    older[session] += 1;
    return new Promise<Response>(() => undefined);
  }));
  await open();
  fireEvent.click(await screen.findByRole("button", { name: "Load earlier messages" }));
  expect(await screen.findByRole("button", { name: "Loading earlier messages…" })).toBeDisabled();
  await pick("Beta");
  fireEvent.click(await screen.findByRole("button", { name: "Load earlier messages" }));
  await settle();
  expect(older).toEqual({ s1: 1, s2: 1 });
}, 30_000);

it("a side chat neither shows nor uses up the main chat's context pack", async () => {
  const side = { ...chat("s4", "Side chat #1 · Chat Alpha"), parent_session_id: "s1", metadata: { side_chat: true, message_count: 1 } };
  replies["GET chat/sessions/s1/side-chats"] = () => [side];
  replies["GET chat-sessions/s4"] = () => side;
  await open(false);
  const text = screen.getAllByText("Saved in s1")[0];
  const range = document.createRange();
  range.selectNodeContents(text);
  document.getSelection()!.removeAllRanges();
  document.getSelection()!.addRange(range);
  fireEvent.pointerUp(text);
  fireEvent.click(await screen.findByRole("button", { name: "Add context to chat" }));
  await waitFor(() => expect(document.querySelectorAll(".chat-context-pack")).toHaveLength(1));
  fireEvent.click(screen.getByRole("button", { name: "Chat tools" }));
  fireEvent.click(screen.getAllByRole("button", { name: /side chat/i })[0]);
  const box = await waitFor(() => {
    const found = document.querySelector<HTMLTextAreaElement>("#workbench-side-chat form.chat-composer textarea");
    expect(found).toBeEnabled();
    return found!;
  });
  await settle(300);
  expect(document.querySelectorAll("#workbench-side-chat .chat-context-pack")).toHaveLength(0);
  fireEvent.change(box, { target: { value: "Side question" } });
  fireEvent.submit(box.closest("form")!);
  await waitFor(() => expect(sent("POST chat/completions")).toHaveLength(1));
  await settle();
  expect(sent("POST chat/completions")[0].body).toMatchObject({ session_id: "s4" });
  expect(document.querySelectorAll(".chat-context-pack")).toHaveLength(1);
}, 30_000);

it("shows an answer saved between the history read and an empty pending turn", async () => {
  let reads = 0;
  replies["GET chat/sessions/s2/messages"] = () => ++reads === 1 ? [saved("s2")]
    : [saved("s2"), { ...saved("s2", "assistant", "Answer saved in between"), id: "a-s2", sequence: 2 }];
  await open();
  await pick("Beta");
  expect(await screen.findByText("Answer saved in between")).toBeVisible();
  expect(transcript().match(/Saved in s2/g)).toHaveLength(1);
  await settle(300);
  expect(reads).toBe(2);
});

it("reads the history once when it already ends with an answer", async () => {
  replies["GET chat/sessions/s2/messages"] = () => [saved("s2"), { ...saved("s2", "assistant", "Answer already saved"), id: "a-s2", sequence: 2 }];
  await open();
  await pick("Beta");
  await settle(300);
  expect(transcript()).toContain("Answer already saved");
  expect(sent("GET chat/sessions/s2/messages")).toHaveLength(1);
});
