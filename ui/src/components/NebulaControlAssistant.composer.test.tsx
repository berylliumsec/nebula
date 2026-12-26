import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import type { ChatStreamEvent } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { ThemeProvider } from "../state/ThemeContext";
import { DialogProvider } from "./DialogSystem";
import { NebulaControlAssistant } from "./NebulaControlAssistant";

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: vi.fn() }));
const voice = vi.hoisted(() => ({ delegate: undefined as ((prompt: string) => Promise<unknown>) | undefined, exit: undefined as (() => void) | undefined }));
vi.mock("./NebulaVoice", () => ({
  MicrophoneIcon: () => null,
  NebulaVoice: ({ onDelegate, onExit }: { onDelegate: typeof voice.delegate; onExit: () => void }) => { voice.delegate = onDelegate; voice.exit = onExit; return null; },
}));

const saved = { id: "control", engagementId: "project", backend: "harness" as const, harnessProfileId: "local", model: "model", isControlAssistant: true };
const answer = { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model", message: { id: "answer", role: "assistant", content: "Done." } };
const pending = () => new Promise<never>(() => undefined);
const settle = (ms = 80) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
type Stream = (request: { messages: { content: string; contentBlocks?: { artifactId?: string }[] }[] }, onEvent: (event: ChatStreamEvent) => void, signal: AbortSignal) => Promise<unknown>;

let queued: string[];
beforeEach(() => {
  localStorage.clear();
  queued = [];
  URL.createObjectURL = () => "blob:preview";
  URL.revokeObjectURL = () => undefined;
});

async function mount(stream: Stream, overrides: Record<string, unknown> = {}) {
  const queue = { revision: 0, paused: false, items: [] };
  const streamChat = vi.fn(stream);
  let uploads = 0;
  const api = {
    credentialVaultStatus: vi.fn().mockResolvedValue({ available: true }),
    getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(saved),
    getControlAssistantSession: vi.fn().mockResolvedValue(saved),
    listChatMessages: vi.fn().mockResolvedValue([]),
    getPendingChatTurn: vi.fn().mockResolvedValue(null),
    request: vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method && init.method !== "GET") queued.push(String(init.body));
      return path.includes("queue") ? queue : {};
    }),
    requestIfChanged: vi.fn(async () => ({ value: queue, etag: "q" })),
    uploadChatImage: vi.fn(async () => ({ artifactId: `image-${++uploads}`, previewArtifactId: "preview", mediaType: "image/png", width: 1, height: 1 })),
    fetchChatImagePreview: vi.fn().mockResolvedValue(new Blob(["x"])),
    streamChat, ...overrides,
  };
  vi.mocked(useWorkspace).mockReturnValue({
    api, coreState: "online", engagement: { id: "project", name: "Project", status: "active" }, providers: [],
    harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true, permitsSensitiveData: true, models: ["model"],
      modelOptions: [{ model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: [] }], defaultModel: "model" }],
  } as unknown as ReturnType<typeof useWorkspace>);
  render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
  await userEvent.click(screen.getByRole("button", { name: "Open Butler" }));
  const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Ask Butler a question" });
  await waitFor(() => expect(box).toBeEnabled());
  await settle();
  return { box, streamChat };
}
const type = (box: Element, value: string) => fireEvent.change(box, { target: { value } });
const enter = (box: Element) => fireEvent.keyDown(box, { key: "Enter" });
const attach = async (name: string) => {
  await userEvent.upload(screen.getByLabelText("Choose images for Butler"), new File(["x"], name, { type: "image/png" }));
  await screen.findByRole("button", { name: `Remove ${name}` });
};

it("says when an attached image is too tall to read in full", async () => {
  await mount(pending, { uploadChatImage: vi.fn(async () => ({ artifactId: "tall", previewArtifactId: "preview", mediaType: "image/png", width: 900, height: 30_000,
    notice: "This image is too tall to read in full. Crop it or attach it in parts." })) });
  await attach("page.png");
  expect(await screen.findByRole("alert")).toHaveTextContent("page.png: This image is too tall to read in full. Crop it or attach it in parts.");
});

it("gives a failed message back above the one being typed", async () => {
  let fail!: (error: Error) => void;
  const { box, streamChat } = await mount(() => new Promise((_resolve, reject) => { fail = reject; }));
  type(box, "message A"); enter(box);
  await waitFor(() => expect(streamChat).toHaveBeenCalled());
  type(box, "long message B");
  await act(async () => fail(new Error("connection lost")));
  await waitFor(() => expect(box).toHaveValue("message A\n\nlong message B"));
});

it("leaves the composer alone when the response fails after Core has the message", async () => {
  let fail!: (error: Error) => void;
  const { box, streamChat } = await mount((_request, onEvent) => {
    onEvent({ type: "started", turnId: "turn", sessionId: "control", model: "model" } as ChatStreamEvent);
    return new Promise((_resolve, reject) => { fail = reject; });
  });
  type(box, "message A"); enter(box);
  await waitFor(() => expect(streamChat).toHaveBeenCalled());
  type(box, "message B");
  await act(async () => fail(new Error("connection lost")));
  expect(await screen.findByRole("alert")).toHaveTextContent("connection lost");
  expect(box).toHaveValue("message B");
});

it("sends once and keeps what is typed while Butler prepares", async () => {
  let ready!: () => void;
  const { box, streamChat } = await mount(pending, {
    getOrCreateControlAssistantSession: vi.fn().mockReturnValueOnce(new Promise((resolve) => { ready = () => resolve(saved); })).mockResolvedValue(saved),
  });
  type(box, "message A"); enter(box); await settle();
  enter(box);
  type(box, "message B"); enter(box);
  type(box, "message C"); await settle();
  // B waits for A, so Core cannot answer them out of order.
  expect(queued).toEqual([]);
  await act(async () => ready());
  await waitFor(() => expect(queued.join()).toContain("message B"));
  expect(streamChat).toHaveBeenCalledTimes(1);
  expect(streamChat.mock.calls[0][0].messages[0].content).toBe("message A");
  expect(queued.join()).not.toContain("message A");
  expect(box).toHaveValue("message C");
});

it("returns a message stopped while Butler prepares, without ending the next response", async () => {
  let ready!: () => void;
  const { box, streamChat } = await mount(pending, {
    getOrCreateControlAssistantSession: vi.fn().mockReturnValueOnce(new Promise((resolve) => { ready = () => resolve(saved); })).mockResolvedValue(saved),
  });
  type(box, "message A"); enter(box);
  await userEvent.click(await screen.findByRole("button", { name: "Stop assistant response" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Send to Butler" })).toBeInTheDocument());
  type(box, "message B"); enter(box);
  await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
  await act(async () => ready()); await settle();
  expect(box).toHaveValue("message A");
  expect(streamChat).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "Stop assistant response" })).toBeVisible();
});

it("sends each image with its own message only", async () => {
  const { box, streamChat } = await mount(pending);
  await attach("first.png");
  type(box, "look at this"); enter(box);
  await waitFor(() => expect(streamChat).toHaveBeenCalled());
  expect(streamChat.mock.calls[0][0].messages[0].contentBlocks?.[1].artifactId).toBe("image-1");
  expect(screen.queryByRole("list", { name: "Butler image attachments" })).not.toBeInTheDocument();
  type(box, "unrelated follow-up"); enter(box);
  await waitFor(() => expect(queued.join()).toContain("unrelated follow-up"));
  expect(queued.join()).not.toContain("image-1");
});

it("keeps an image added since when a failed message gives its own back", async () => {
  let fail!: (error: Error) => void;
  const { box, streamChat } = await mount(() => new Promise((_resolve, reject) => { fail = reject; }));
  await attach("first.png");
  type(box, "look at this"); enter(box);
  await waitFor(() => expect(streamChat).toHaveBeenCalled());
  await attach("second.png");
  await act(async () => fail(new Error("connection lost")));
  expect(await screen.findByRole("button", { name: "Remove first.png" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Remove second.png" })).toBeEnabled();
  expect(box).toHaveValue("look at this");
});

it("opens the credential form for a voice request", async () => {
  await mount(async (_request, onEvent) => {
    onEvent({ type: "tool_completed", toolCallId: "t1", capability: "nebula.capabilities.change", status: "complete",
      receipt: { butler_operation: "nebula.credentials.create", butler_project_id: "project", state: "pending_browser_apply",
        client_action: { kind: "credential_create", project_id: "project" } } } as unknown as ChatStreamEvent);
    return answer;
  });
  await userEvent.click(screen.getByRole("button", { name: "Start Butler Voice" }));
  await waitFor(() => expect(voice.delegate).toBeDefined());
  await act(async () => { await voice.delegate!("add a credential"); });
  await act(async () => voice.exit!());
  expect(await screen.findByRole("region", { name: "Write-only credential handoff" })).toBeInTheDocument();
});
