import { useLayoutEffect } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { useWorkspace } from "../state/WorkspaceContext";
import type { ChatStreamEvent } from "../api/types";
import { ApiError } from "../api/client";
import { ThemeProvider } from "../state/ThemeContext";
import { WorkbenchDraftProvider } from "../state/WorkbenchDraftContext";
import { DialogProvider } from "./DialogSystem";
import { NebulaControlAssistant } from "./NebulaControlAssistant";
import { NebulaAssistantLauncherButton } from "./NebulaAssistantLauncher";
import { useButlerPanelBridge } from "../state/ButlerPanelBridge";
import { startingProject } from "../test/projectRuntimeStarting";

vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: vi.fn(),
}));

const savedButler = {
  id: "control", engagementId: "project", backend: "harness" as const,
  harnessProfileId: "local", model: "model", isControlAssistant: true,
};

describe("NebulaControlAssistant", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(useWorkspace).mockReturnValue({ api: undefined, engagement: undefined, providers: [], harnesses: [] } as unknown as ReturnType<typeof useWorkspace>);
  });

  it("makes Butler the active iPhone app view and restores focus on close", async () => {
    const originalAgent = Object.getOwnPropertyDescriptor(navigator, "userAgent");
    Object.defineProperty(navigator, "userAgent", { configurable: true, value: "Mozilla/5.0 (iPhone) NebulaShell/1.0" });
    try {
      const user = userEvent.setup();
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}>
        <div className="assistant-only-shell"><NebulaAssistantLauncherButton mobile /></div>
      </NebulaControlAssistant></ThemeProvider></DialogProvider>);
      const launcher = screen.getByRole("button", { name: "Open Butler" });
      await user.click(launcher);
      const dialog = screen.getByRole("dialog", { name: "Butler" });
      expect(dialog).toHaveAttribute("aria-modal", "true");
      expect(dialog).toHaveFocus();
      expect(document.querySelector<HTMLElement>(".assistant-only-shell")?.inert).toBe(true);
      expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveAttribute("placeholder", "Message Butler…");
      await user.click(screen.getByRole("button", { name: "Close Butler" }));
      expect(document.querySelector<HTMLElement>(".assistant-only-shell")?.inert).toBe(false);
      expect(launcher).toHaveFocus();
    } finally {
      if (originalAgent) Object.defineProperty(navigator, "userAgent", originalAgent);
      else Reflect.deleteProperty(navigator, "userAgent");
    }
  });

  it("opens Butler mode from the panel header and hides the panel", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const open = screen.getByRole("button", { name: "Open Butler mode" });
    expect(open).toHaveAttribute("title", expect.stringContaining("parallel threads"));
    await user.click(open);
    expect(onNavigate).toHaveBeenCalledWith(expect.stringMatching(/^\/butler(?:\?project=.+)?$/));
    expect(screen.getByRole("button", { name: "Show Butler" })).toBeVisible();
  });

  it("starts in Chat and keeps the draft while Work and More reveal secondary controls", async () => {
    const user = userEvent.setup();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    expect(screen.getByRole("button", { name: "Chat" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("log", { name: "Butler conversation" })).toBeVisible();
    const voice = screen.getByRole("button", { name: "Start Butler Voice" });
    const settings = screen.getByRole("button", { name: "Butler settings" });
    const hide = screen.getByRole("button", { name: "Hide Butler" });
    const close = screen.getByRole("button", { name: "Close Butler" });
    expect(voice.parentElement).toBe(settings.parentElement);
    const butlerMode = screen.getByRole("button", { name: "Open Butler mode" });
    expect(butlerMode.nextElementSibling).toBe(voice);
    expect(voice.nextElementSibling).toBe(settings);
    expect(settings.nextElementSibling).toBe(hide);
    expect(hide.nextElementSibling).toBe(close);
    expect(hide).toHaveAttribute("title", "Hide Butler");
    expect(hide).toHaveTextContent("");
    expect(voice).toHaveAttribute("title", "Start Butler Voice");
    expect(voice).toBeDisabled();
    expect(voice).toHaveTextContent("");
    expect(voice.querySelector("svg")).toBeInTheDocument();
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    fireEvent.change(composer, { target: { value: "Keep this draft" } });
    await user.click(screen.getByRole("button", { name: "More" }));
    expect(voice).toBeVisible();
    expect(screen.getByRole("region", { name: "More" })).not.toContainElement(voice);
    expect(screen.getByText("Settings I can help with")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Work" }));
    expect(screen.getByText("Choose a project to review Butler’s work.")).toBeVisible();
    expect(composer).toHaveValue("Keep this draft");
    await user.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByRole("log", { name: "Butler conversation" })).toBeVisible();
  });

  it("restores the saved conversation once the project's worker starts, holding the project's view only while open", async () => {
    const user = userEvent.setup();
    const { projectRuntime, unavailable } = startingProject();
    const overview = {
      project_id: "project", authority: "watch", watched_goals: [], incidents: [], decisions: [], resources: [],
      coverage_gaps: [], actions: [], recovery_cases: [],
      summary: { watched_goals: 0, open_incidents: 0, acknowledged_incidents: 0, resolved_incidents: 0, account_resources: 0, harness_quota_resources: 0, recovery_attention: 0 },
      capabilities: { authority_levels: ["watch"], incidents: true, decisions: false, agent_reports: true, machine_alerts: true, resource_alerts: true, live_events: false },
    };
    const getControlAssistantSession = vi.fn()
      .mockImplementationOnce(async () => { throw unavailable("chat/control-assistant/session?engagement_id=project"); })
      .mockResolvedValue(savedButler);
    const holdProjectView = vi.fn(async (projectId: string, leaseId: string) => ({ leaseId, projectId, expiresAt: "2026-11-15T00:00:00Z", renewAfterSeconds: 30, runtime: { state: "starting" as const } }));
    const releaseProjectView = vi.fn(async () => undefined);
    vi.mocked(useWorkspace).mockReturnValue({
      api: {
        request: vi.fn().mockResolvedValue(overview), projectRuntime, holdProjectView, releaseProjectView, getControlAssistantSession,
        listChatMessages: vi.fn().mockResolvedValue([{ id: "q", role: "user", content: "Earlier question" }, { id: "a", role: "assistant", content: "Earlier saved answer" }]),
      },
      coreState: "online", engagement: { id: "project", name: "Project", status: "active" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await waitFor(() => expect(getControlAssistantSession).toHaveBeenCalledTimes(1));
    // Closed, Butler neither holds the project nor waits for it.
    expect(holdProjectView).not.toHaveBeenCalled();
    expect(projectRuntime.state).toBe("available");
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const dialog = screen.getByRole("dialog", { name: "Butler" });
    await waitFor(() => expect(holdProjectView).toHaveBeenCalledWith("project", expect.any(String), expect.any(AbortSignal)));
    expect(within(dialog).getByText("Restoring your saved conversation…")).toBeVisible();
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    expect(await within(dialog).findByText("Earlier saved answer", {}, { timeout: 4_000 })).toBeVisible();
    expect(getControlAssistantSession).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByText("Restoring your saved conversation…")).not.toBeInTheDocument();
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close Butler" }));
    expect(releaseProjectView).toHaveBeenCalledWith("project", holdProjectView.mock.calls[0][1]);
  });

  it("recalls earlier questions with the arrow keys and copies a message", async () => {
    const user = userEvent.setup();
    const { projectRuntime } = startingProject();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {
        request: vi.fn().mockResolvedValue({}), projectRuntime,
        holdProjectView: vi.fn(async (projectId: string, leaseId: string) => ({ leaseId, projectId, expiresAt: "2026-11-15T00:00:00Z", renewAfterSeconds: 30, runtime: { state: "available" as const } })),
        releaseProjectView: vi.fn(async () => undefined),
        getControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        listChatMessages: vi.fn().mockResolvedValue([
          { id: "q1", role: "user", content: "First question" }, { id: "a1", role: "assistant", content: "First answer" },
          { id: "q2", role: "user", content: "Second question" }, { id: "a2", role: "assistant", content: "Second answer" },
        ]),
      },
      coreState: "online", engagement: { id: "project", name: "Project", status: "active" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const dialog = screen.getByRole("dialog", { name: "Butler" });
    expect(await within(dialog).findByText("Second answer", {}, { timeout: 4_000 })).toBeVisible();
    const composer = within(dialog).getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    expect(fireEvent.keyDown(composer, { key: "ArrowUp" })).toBe(false);
    expect(composer).toHaveValue("Second question");
    fireEvent.keyDown(composer, { key: "ArrowUp" });
    expect(composer).toHaveValue("First question");
    fireEvent.keyDown(composer, { key: "ArrowDown" });
    expect(composer).toHaveValue("Second question");
    fireEvent.keyDown(composer, { key: "ArrowDown" });
    expect(composer).toHaveValue("");
    const copyButtons = within(dialog).getAllByRole("button", { name: "Copy message" });
    expect(copyButtons).toHaveLength(4);
    await user.click(copyButtons[3]);
    expect(writeText).toHaveBeenCalledWith("Second answer");
    expect(copyButtons[3]).toHaveAttribute("title", "Copied");
  });

  it("takes attention from the conversation summary to Work", async () => {
    const user = userEvent.setup();
    const request = vi.fn().mockResolvedValue({
      project_id: "project", authority: "watch", watched_goals: [], incidents: [], decisions: [], resources: [],
      coverage_gaps: [], actions: [], recovery_cases: [],
      summary: { watched_goals: 0, open_incidents: 2, acknowledged_incidents: 0, resolved_incidents: 0,
        account_resources: 0, harness_quota_resources: 0, recovery_attention: 0 },
      capabilities: { authority_levels: ["watch"], incidents: true, decisions: false, agent_reports: true,
        machine_alerts: true, resource_alerts: true, live_events: false },
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { request, getControlAssistantSession: vi.fn().mockResolvedValue(null) }, coreState: "online",
      engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(await screen.findByRole("button", { name: "Open Butler; 2 open incidents need attention in the selected project" }));
    expect(screen.getByText("2 items need attention")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Review work" }));
    expect(screen.getByRole("button", { name: /Work 2 need attention/ })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("region", { name: "Butler oversight" })).toBeVisible();
  });

  it("uploads a Butler screenshot, shows its preview, and sends its saved image block", async () => {
    const user = userEvent.setup();
    const createObjectURL = vi.fn(() => "blob:butler-preview");
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    const uploadChatImage = vi.fn()
      .mockRejectedValueOnce(new Error("Upload interrupted. Choose the image again."))
      .mockResolvedValueOnce({artifactId: "original", previewArtifactId: "preview", mediaType: "image/png", width: 1, height: 1});
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: {id: "answer", role: "assistant", content: "I can see the Mac settings screen."},
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), uploadChatImage,
        fetchChatImagePreview: vi.fn().mockResolvedValue(new Blob(["png"], {type: "image/png"})), streamChat},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [{model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: []}], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const image = new File(["png"], "mac-settings.png", {type: "image/png"});
    const input = screen.getByLabelText("Choose images for Butler") as HTMLInputElement;
    await user.upload(input, image);
    expect(await screen.findByRole("alert")).toHaveTextContent("Upload interrupted");
    expect(screen.queryByRole("list", {name: "Butler image attachments"})).not.toBeInTheDocument();
    await user.upload(input, image);
    expect(await screen.findByRole("list", {name: "Butler image attachments"})).toBeVisible();
    await waitFor(() => expect(screen.getByAltText("mac-settings.png")).toBeVisible());
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "What is this setting?");
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    expect(streamChat.mock.calls[0][0].messages[0].contentBlocks).toEqual([
      {type: "text", text: "What is this setting?"},
      {type: "image", artifactId: "original", mediaType: "image/png", alt: "mac-settings.png",
        metadata: {preview_artifact_id: "preview", width: 1, height: 1}},
    ]);
    expect(await screen.findByText("I can see the Mac settings screen.")).toBeVisible();
    expect(screen.queryByRole("list", {name: "Butler image attachments"})).not.toBeInTheDocument();
  });

  it("explains when Butler's model cannot receive images and opens its conversation", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    const uploadChatImage = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), uploadChatImage},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [{model: "model", imageInput: false, reasoningEfforts: [], serviceTiers: []}], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.click(screen.getByRole("button", {name: "Attach image to Butler"}));
    expect(await screen.findByText(/This Butler model cannot receive images/)).toBeVisible();
    expect(uploadChatImage).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Open conversation to choose an image-capable model"}));
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith("/projects/project/workbench?view=chat&session=control"));
  });

  it("keeps an image ready when the saved Butler model loses image support", async () => {
    const user = userEvent.setup();
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: vi.fn(() => "blob:model-change-preview")});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    const streamChat = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue({...savedButler, model: "text-model"}),
        getControlAssistantSession: vi.fn().mockResolvedValue(null),
        getChatAssistantConfig: vi.fn().mockResolvedValue({settings: {backend: "harness", profileId: "local", model: "text-model"}}),
        uploadChatImage: vi.fn().mockResolvedValue({artifactId: "original", previewArtifactId: "preview", mediaType: "image/png", width: 1, height: 1}),
        fetchChatImagePreview: vi.fn().mockResolvedValue(new Blob(["png"], {type: "image/png"})), streamChat},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model", "text-model"], modelOptions: [
          {model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: []},
          {model: "text-model", imageInput: false, reasoningEfforts: [], serviceTiers: []}], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.upload(screen.getByLabelText("Choose images for Butler") as HTMLInputElement,
      new File(["png"], "settings.png", {type: "image/png"}));
    await screen.findByRole("list", {name: "Butler image attachments"});
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Explain this screenshot.");
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    expect(await screen.findByRole("alert")).toHaveTextContent("saved model changed");
    expect(streamChat).not.toHaveBeenCalled();
    expect(screen.getByRole("list", {name: "Butler image attachments"})).toBeVisible();
    expect(screen.getByRole("textbox", {name: "Ask Butler a question"})).toBeEnabled();
    expect(screen.queryByRole("button", {name: "Stop assistant response"})).not.toBeInTheDocument();
  });

  it("keeps an unsaved Butler image ready after a confirmed send failure", async () => {
    const user = userEvent.setup();
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: vi.fn(() => "blob:retry-preview")});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    const streamChat = vi.fn().mockRejectedValueOnce(new Error("Model unavailable"))
      .mockResolvedValueOnce({sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: "answer", role: "assistant", content: "I can inspect the screenshot now."}});
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null),
        uploadChatImage: vi.fn().mockResolvedValue({artifactId: "original", previewArtifactId: "preview", mediaType: "image/png", width: 1, height: 1}),
        fetchChatImagePreview: vi.fn().mockResolvedValue(new Blob(["png"], {type: "image/png"})),
        listChatMessages: vi.fn().mockResolvedValue([]), streamChat},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [{model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: []}], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.upload(screen.getByLabelText("Choose images for Butler") as HTMLInputElement,
      new File(["png"], "settings.png", {type: "image/png"}));
    await screen.findByRole("list", {name: "Butler image attachments"});
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Explain this screenshot.");
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    expect(await screen.findByRole("alert")).toHaveTextContent("Model unavailable");
    expect(screen.getByRole("alert")).toHaveTextContent("image remains attached");
    expect(composer).toHaveValue("Explain this screenshot.");
    expect(screen.getByRole("list", {name: "Butler image attachments"})).toBeVisible();
    expect(screen.getByRole("log", {name: "Butler conversation"})).not.toHaveTextContent("Explain this screenshot.");
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2));
    expect(streamChat.mock.calls[1][0].messages[0].contentBlocks[1].artifactId).toBe("original");
    expect(await screen.findByText("I can inspect the screenshot now.")).toBeVisible();
  });

  it("does not attach an old project's image after switching projects during upload", async () => {
    const user = userEvent.setup();
    const savedImage = {artifactId: "old-original", previewArtifactId: "old-preview", mediaType: "image/png", width: 1, height: 1};
    let completeUpload!: (value: {artifactId: string; previewArtifactId: string; mediaType: string; width: number; height: number}) => void;
    const uploadChatImage = vi.fn(() => new Promise<typeof savedImage>((resolve) => {completeUpload = resolve;}));
    const api = {getControlAssistantSession: vi.fn().mockResolvedValue(null), uploadChatImage};
    const harnesses = [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
      permitsSensitiveData: true, models: ["model"], modelOptions: [{model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: []}], defaultModel: "model"}];
    let projectId = "project-a";
    vi.mocked(useWorkspace).mockImplementation(() => ({api, engagement: {id: projectId, name: projectId}, providers: [], harnesses}) as unknown as ReturnType<typeof useWorkspace>);
    const view = render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.upload(screen.getByLabelText("Choose images for Butler") as HTMLInputElement,
      new File(["png"], "old-project.png", {type: "image/png"}));
    await waitFor(() => expect(uploadChatImage).toHaveBeenCalledWith(expect.objectContaining({engagementId: "project-a"})));
    projectId = "project-b";
    view.rerender(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await act(async () => {completeUpload(savedImage);});
    expect(screen.getByRole("dialog", {name: "Butler"})).toHaveTextContent("project-b");
    expect(screen.queryByRole("list", {name: "Butler image attachments"})).not.toBeInTheDocument();
    expect(screen.getByRole("button", {name: "Attach image to Butler"})).toBeEnabled();
  });

  it("discards an Evidence file handoff when the selected project changes", async () => {
    const user = userEvent.setup();
    let projectId = "project-a";
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "evidence-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.evidence.upload", butler_project_id: "project-a",
          state: "pending_browser_apply", client_action: {kind: "evidence_upload", project_id: "project-a"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: "evidence-reply", role: "assistant", content: "Choose an evidence file on this device."}};
    });
    const api = {getOrCreateControlAssistantSession: vi.fn().mockImplementation(async () => ({...savedButler, engagementId: projectId})),
      getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat};
    const harnesses = [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
      permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}];
    vi.mocked(useWorkspace).mockImplementation(() => ({
      api,
      coreState: "online", engagement: {id: projectId, name: projectId}, providers: [], assets: [], findings: [],
      harnesses,
    }) as unknown as ReturnType<typeof useWorkspace>);
    const renderAssistant = () => <DialogProvider><ThemeProvider>
      <NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} />
    </ThemeProvider></DialogProvider>;
    const view = render(renderAssistant());
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Add evidence{enter}");
    expect(await screen.findByRole("region", {name: "Add project evidence"})).toBeVisible();
    projectId = "project-b";
    view.rerender(renderAssistant());
    expect(screen.queryByRole("region", {name: "Add project evidence"})).not.toBeInTheDocument();
    projectId = "project-a";
    view.rerender(renderAssistant());
    expect(screen.queryByRole("region", {name: "Add project evidence"})).not.toBeInTheDocument();
    expect(streamChat).toHaveBeenCalledTimes(1);
  });

  it("sends selected Butler text to Butler and keeps it available after a failed turn", async () => {
    const user = userEvent.setup();
    const response = (content: string) => ({
      sessionId: "control", backend: "harness" as const, harnessProfileId: "local", model: "model",
      message: { id: content, role: "assistant" as const, content },
    });
    const streamChat = vi.fn()
      .mockResolvedValueOnce(response("The goal needs another turn."))
      .mockRejectedValueOnce(new Error("Core connection failed"))
      .mockResolvedValueOnce(response("The context reached Butler."));
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<MemoryRouter><WorkbenchDraftProvider><DialogProvider><ThemeProvider>
      <NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} />
    </ThemeProvider></DialogProvider></WorkbenchDraftProvider></MemoryRouter>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "What happened?{enter}");
    const answer = await screen.findByText("The goal needs another turn.");
    const range = document.createRange();
    range.selectNodeContents(answer);
    document.getSelection()?.removeAllRanges();
    document.getSelection()?.addRange(range);
    fireEvent.pointerUp(answer);
    await user.click(screen.getByRole("button", { name: "Add to Butler…" }));
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(screen.getByRole("region", { name: "Butler context pack" })).toHaveTextContent("1 selected context item for Butler");
    await user.type(composer, "Use that detail.{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2));
    expect(streamChat.mock.calls[1][0].contextAttachments).toEqual([expect.objectContaining({
      sourceKind: "conversation", sourceId: "control", sourceLabel: "Butler conversation",
      text: "The goal needs another turn.", sha256: expect.stringMatching(/^[a-f0-9]{64}$/),
    })]);
    expect(await screen.findByRole("alert")).toHaveTextContent("Core connection failed");
    expect(screen.getByRole("region", { name: "Butler context pack" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Send to Butler" }));
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(3));
    expect(streamChat.mock.calls[2][0].contextAttachments).toEqual(streamChat.mock.calls[1][0].contextAttachments);
    expect(await screen.findByText("The context reached Butler.")).toBeVisible();
    await waitFor(() => expect(screen.queryByRole("region", { name: "Butler context pack" })).not.toBeInTheDocument());
  });

  it("shows Core-backed steps while Butler works and clears them when the reply arrives", async () => {
    const user = userEvent.setup();
    let emit!: (event: ChatStreamEvent) => void;
    let finish!: (value: unknown) => void;
    const streamChat = vi.fn().mockImplementation((_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      emit = onEvent;
      return new Promise(resolve => { finish = resolve; });
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), getPendingChatTurn: vi.fn().mockResolvedValue(undefined),
        listChatMessages: vi.fn().mockResolvedValue([]), streamChat },
      coreState: "online", engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "Check agent reports{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    const activity = screen.getByRole("region", { name: "Butler activity" });
    expect(activity).toHaveTextContent("Starting Butler’s response");
    // While Butler works, the composer queues the next message instead of sending it.
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveAttribute("placeholder", expect.stringMatching(/^Queue a message/));
    expect(screen.queryByRole("button", { name: "Send to Butler" })).not.toBeInTheDocument();
    act(() => emit({ type: "started", model: "model", turnId: "turn", sessionId: "control" }));
    act(() => emit({ type: "tool_started", turnId: "turn", toolCallId: "call", capability: "nebula.work.overview",
      displayName: "Inspect agent reports", arguments: {}, step: 1 }));
    expect(activity).toHaveTextContent("Using Inspect agent reports");
    act(() => emit({ type: "tool_completed", turnId: "turn", toolCallId: "call", capability: "nebula.work.overview",
      displayName: "Inspect agent reports", status: "complete", summary: "Read saved reports", evidenceIds: [], artifacts: [], step: 1 }));
    expect(activity).toHaveTextContent("Finished Inspect agent reports; Butler is continuing");
    // The Work block above the composer lists the step in order.
    const work = screen.getByRole("region", { name: "Butler's work" });
    expect(work).toHaveTextContent("1 action");
    await user.click(within(work).getByRole("button", { name: /Show work/ }));
    expect(within(work).getByRole("list", { name: "Work, oldest first" })).toHaveTextContent("Inspect agent reports");
    act(() => emit({ type: "message_delta", harnessSessionId: "session", model: "model", delta: "I checked the reports." }));
    expect(activity).toHaveTextContent("Butler is writing a reply");
    await act(async () => finish({ sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { id: "answer", role: "assistant", content: "I checked the reports." } }));
    expect(await screen.findByText("I checked the reports.")).toBeVisible();
    expect(screen.queryByRole("region", { name: "Butler activity" })).not.toBeInTheDocument();
  });

  it("restores active Butler work after opening the saved pane and offers approval review", async () => {
    const user = userEvent.setup();
    const pending = { id: "turn", sessionId: "control", status: "routing", revision: 1,
      startedAt: new Date(Date.now() - 65_000).toISOString(), toolCalls: [{ toolCallId: "call", capability: "overview",
        displayName: "Inspect agent reports", status: "running", arguments: {} }] };
    const getPendingChatTurn = vi.fn().mockResolvedValueOnce(pending)
      .mockResolvedValueOnce({ ...pending, revision: 2, status: "waiting_approval" })
      .mockResolvedValueOnce({ ...pending, revision: 3, status: "failed", toolCalls: [] })
      .mockResolvedValue(undefined);
    const listChatMessages = vi.fn().mockResolvedValueOnce([{ id: "question", role: "user", content: "Check reports" }])
      .mockResolvedValue([{ id: "question", role: "user", content: "Check reports" },
        { id: "answer", role: "assistant", content: "The report is saved." }]);
    const onNavigate = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getControlAssistantSession: vi.fn().mockResolvedValue({ ...savedButler, backend: "provider", providerId: "provider" }),
        getPendingChatTurn, listChatMessages },
      coreState: "online", engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const activity = await screen.findByRole("region", { name: "Butler activity" });
    await waitFor(() => expect(activity).toHaveTextContent("Using Inspect agent reports"));
    expect(activity).toHaveTextContent("Working for 1m");
    fireEvent(window, new Event("online"));
    await waitFor(() => expect(activity).toHaveTextContent("Approval needed to continue"));
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveAttribute("placeholder", expect.stringMatching(/^Queue a message/));
    await user.click(screen.getByRole("button", { name: "Review" }));
    expect(onNavigate).toHaveBeenCalledWith("/projects/project/workbench?view=chat&session=control");
    await user.click(screen.getByRole("button", { name: "Show Butler" }));
    await waitFor(() => expect(activity).toHaveTextContent("Butler’s reply needs recovery"));
    expect(screen.queryByRole("button", { name: "Stop assistant response" })).not.toBeInTheDocument();
    fireEvent(window, new Event("online"));
    expect(await screen.findByText("The report is saved.")).toBeVisible();
    expect(screen.queryByRole("region", { name: "Butler activity" })).not.toBeInTheDocument();
  });

  it("blocks a new Butler turn while saved status is unknown and recovers with Retry status", async () => {
    const user = userEvent.setup();
    const getPendingChatTurn = vi.fn().mockRejectedValueOnce(new Error("Core timed out")).mockResolvedValue(undefined);
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getControlAssistantSession: vi.fn().mockResolvedValue({ ...savedButler, backend: "provider", providerId: "provider" }),
        getPendingChatTurn, listChatMessages: vi.fn().mockResolvedValue([]) },
      coreState: "online", engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    expect(await screen.findByText("Butler status unavailable")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Retry status" }));
    await waitFor(() => expect(getPendingChatTurn).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText("Butler status unavailable")).not.toBeInTheDocument());
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toBeEnabled();
  });

  it("opens the full-screen voice mode from its assistant button and keeps an HTTPS recovery action visible", async () => {
    const user = userEvent.setup();
    const secure = window.isSecureContext;
    Object.defineProperty(window, "isSecureContext", { configurable: true, value: false });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), getVoiceWorkRoster: vi.fn().mockResolvedValue({ project: { id: "project", name: "Project" }, chats: [], missions: [], more_chats: false, more_missions: false }) },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "Start Butler Voice" }));
    expect(await screen.findByRole("dialog", { name: "Butler Voice" })).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("trusted HTTPS address");
    await user.click(screen.getByRole("button", { name: "Exit voice mode" }));
    expect(screen.queryByRole("dialog", { name: "Butler Voice" })).not.toBeInTheDocument();
    Object.defineProperty(window, "isSecureContext", { configurable: true, value: secure });
  });

  it("saves the Core-wide Voice timeout independently and restores it after a failed change", async () => {
    const user = userEvent.setup();
    let saved = { autoPauseSeconds: 20 as 10 | 20 | 30 | 60, revision: 0 };
    const getButlerVoiceSettings = vi.fn().mockImplementation(async () => saved);
    const updateButlerVoiceSettings = vi.fn().mockImplementation(async (revision: number, seconds: 10 | 20 | 30 | 60) => {
      if (seconds === 60) throw new Error("Voice settings changed on another device.");
      expect(revision).toBe(saved.revision);
      saved = { autoPauseSeconds: seconds, revision: revision + 1 };
      return saved;
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getControlAssistantSession: vi.fn().mockResolvedValue(null), getButlerVoiceSettings, updateButlerVoiceSettings },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    const timeout = await screen.findByRole("combobox", { name: "Pause Voice after" });
    await waitFor(() => expect(timeout).toBeEnabled());
    expect(timeout).toHaveValue("20");
    await user.selectOptions(timeout, "30");
    expect(await screen.findByText("Saved for the next Voice session on this Core.")).toBeVisible();
    expect(updateButlerVoiceSettings).toHaveBeenCalledWith(0, 30);
    expect(timeout).toHaveValue("30");
    await user.selectOptions(timeout, "60");
    expect(await screen.findByRole("alert")).toHaveTextContent("Voice settings changed on another device.");
    expect(timeout).toHaveValue("30");
    saved = { autoPauseSeconds: 10, revision: 2 };
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Pause Voice after" })).toHaveValue("10"));
  });

  it("keeps Core-wide Voice settings open while the selected project first loads", async () => {
    const user = userEvent.setup();
    const api = {
      getControlAssistantSession: vi.fn().mockResolvedValue(null),
      getButlerVoiceSettings: vi.fn().mockResolvedValue({ autoPauseSeconds: 30, revision: 1 }),
    };
    let workspace = { api, engagement: undefined as { id: string; name: string } | undefined, providers: [], harnesses: [] };
    vi.mocked(useWorkspace).mockImplementation(() => workspace as unknown as ReturnType<typeof useWorkspace>);
    const assistant = () => <DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>;
    const view = render(assistant());
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Pause Voice after" })).toHaveValue("30"));
    workspace = { ...workspace, engagement: { id: "project", name: "Project" } };
    view.rerender(assistant());
    await waitFor(() => expect(screen.getByRole("dialog", { name: "Butler" })).toHaveTextContent("Project"));
    expect(screen.getByRole("combobox", { name: "Pause Voice after" })).toHaveValue("30");
  });

  describe("when the operator opens another project before a Butler request answers", () => {
    const sessionOf = (projectId: string) => ({ ...savedButler, id: `control-${projectId}`, engagementId: projectId });
    const imageHarness = { id: "local", name: "Local", enabled: true, healthy: true, localOnly: true, permitsSensitiveData: true,
      models: ["model"], modelOptions: [{ model: "model", imageInput: true, reasoningEfforts: [], serviceTiers: [] }], defaultModel: "model" };
    const setup = (overrides: Record<string, unknown>) => {
      const signals: Record<string, AbortSignal> = {};
      const api = {
        getControlAssistantSession: vi.fn(async (projectId: string) => sessionOf(projectId)),
        getOrCreateControlAssistantSession: vi.fn(async ({ engagementId }: { engagementId: string }) => sessionOf(engagementId)),
        listChatMessages: vi.fn().mockResolvedValue([]), getPendingChatTurn: vi.fn(async (_sessionId: string): Promise<unknown> => undefined),
        streamChat: vi.fn((request: { sessionId: string }, onEvent: (event: ChatStreamEvent) => void, signal: AbortSignal) => {
          signals[request.sessionId] = signal;
          onEvent({ type: "started", turnId: `turn-${request.sessionId}`, sessionId: request.sessionId, model: "model" } as ChatStreamEvent);
          return new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))));
        }),
        ...overrides,
      };
      let engagement = { id: "alpha", name: "Alpha" };
      vi.mocked(useWorkspace).mockImplementation(() => ({ api, coreState: "online", engagement, providers: [], harnesses: [imageHarness] }) as unknown as ReturnType<typeof useWorkspace>);
      const assistant = () => <DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>;
      const view = render(assistant());
      const openBeta = async () => {
        engagement = { id: "beta", name: "Beta" };
        view.rerender(assistant());
        await waitFor(() => expect(api.getPendingChatTurn).toHaveBeenLastCalledWith("control-beta", expect.anything()));
      };
      const say = async (text: string) => {
        fireEvent.change(screen.getByRole("textbox", { name: "Ask Butler a question" }), { target: { value: text } });
        await waitFor(() => expect(screen.getByRole("button", { name: /Send to Butler|Queue message for Butler/ })).toBeEnabled());
        fireEvent.click(screen.getByRole("button", { name: /Send to Butler|Queue message for Butler/ }));
      };
      return { api, signals, openBeta, say };
    };

    it("a slow Stop leaves the open project's response running", async () => {
      let stopped!: () => void;
      const cancelChatTurn = vi.fn(() => new Promise<void>((resolve) => { stopped = resolve; }));
      const { signals, openBeta, say } = setup({ cancelChatTurn });
      fireEvent.click(screen.getByRole("button", { name: "Open Butler" }));
      await say("Question for Alpha");
      await waitFor(() => expect(signals["control-alpha"]).toBeDefined());
      fireEvent.click(screen.getByRole("button", { name: "Stop assistant response" }));
      await openBeta();
      await say("Question for Beta");
      await waitFor(() => expect(signals["control-beta"]).toBeDefined());
      await act(async () => { stopped(); });
      expect(cancelChatTurn).toHaveBeenCalledWith("turn-control-alpha");
      expect(signals["control-beta"].aborted).toBe(false);
    });

    it("a slow send does not put its project's conversation in the open one", async () => {
      let answer!: () => void;
      const { api, openBeta, say } = setup({ getOrCreateControlAssistantSession: vi.fn(() => new Promise((resolve) => { answer = () => resolve(sessionOf("alpha")); })) });
      fireEvent.click(screen.getByRole("button", { name: "Open Butler" }));
      await say("Question for Alpha");
      await waitFor(() => expect(api.getOrCreateControlAssistantSession).toHaveBeenCalled());
      await openBeta();
      api.getPendingChatTurn.mockClear();
      await act(async () => { answer(); await new Promise((resolve) => setTimeout(resolve, 50)); });
      expect(api.getPendingChatTurn).not.toHaveBeenCalledWith("control-alpha", expect.anything());
      expect(api.streamChat).not.toHaveBeenCalled();
    });

    it("an image whose message could not be queued does not move to the open project", async () => {
      let refuse!: () => void;
      const { api, openBeta, say } = setup({
        getPendingChatTurn: vi.fn(async (sessionId: string) => sessionId === "control-alpha" ? { id: "turn", sessionId, revision: 1, status: "routing", content: "", toolCallIds: [], toolCalls: [] } : undefined),
        getOrCreateControlAssistantSession: vi.fn(() => new Promise((_resolve, reject) => { refuse = () => reject(new Error("Core is restarting.")); })),
        uploadChatImage: vi.fn().mockResolvedValue({ artifactId: "img-1", previewArtifactId: "img-1p", mediaType: "image/png", width: 1, height: 1 }),
        fetchChatImagePreview: vi.fn().mockResolvedValue(new Blob()),
        requestIfChanged: vi.fn().mockResolvedValue(undefined),
      });
      fireEvent.click(screen.getByRole("button", { name: "Open Butler" }));
      await screen.findByRole("button", { name: "Stop assistant response" });
      fireEvent.paste(screen.getByRole("textbox", { name: "Ask Butler a question" }), { clipboardData: { files: [new File(["x"], "alpha.png", { type: "image/png" })] } });
      await screen.findByRole("list", { name: "Butler image attachments" });
      await say("Look at this");
      await waitFor(() => expect(api.getOrCreateControlAssistantSession).toHaveBeenCalled());
      await openBeta();
      await act(async () => { refuse(); await new Promise((resolve) => setTimeout(resolve, 50)); });
      expect(screen.queryByRole("list", { name: "Butler image attachments" })).toBeNull();
      expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveValue("Look at this");
    });
  });

  it("offers project work prompts and sends a status request through the control conversation", async () => {
    const user = userEvent.setup();
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { id: "answer", role: "assistant", content: "One mission is running." },
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "Work" }));
    await user.click(await screen.findByRole("button", { name: "Start mission" }));
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveValue("Start a mission to ");
    await user.click(screen.getByRole("button", { name: "Work" }));
    await user.click(screen.getByRole("button", { name: "Check work" }));
    await user.click(screen.getByRole("button", { name: "Send to Butler" }));
    await waitFor(() => expect(streamChat).toHaveBeenCalledWith(
      expect.objectContaining({ controlAssistant: true, engagementId: "project", messages: [{ role: "user", content: "What are my assistants and missions doing in this project?" }] }),
      expect.any(Function), expect.any(AbortSignal),
    ));
    expect(await screen.findByText("One mission is running.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Work" }));
    expect(screen.getByText("Work I can help with")).toBeInTheDocument();
    await user.click(screen.getByText("Work I can help with"));
    await user.click(screen.getByRole("button", { name: "Start assistant" }));
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveValue("Start an assistant to ");
  });

  it("saves Butler's advertised max effort and Daybreak Blue, then uses Core readback on its next turn", async () => {
    const user = userEvent.setup();
    const saved = {
      id: "control", engagementId: "project", backend: "harness", harnessProfileId: "local", model: "model",
      assistantConfig: {
        backend: "harness", profileId: "local", model: "model", harnessReasoningEffort: "high",
        harnessMode: "plan", mcpServerIds: ["notebook"], hookIds: [],
        includeKnowledge: false, allowCloudKnowledge: false, toolsEnabled: true,
        allowSubagents: false, allowAgentMessaging: true,
      },
    };
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: {id: "answer", role: "assistant", content: "Ready."},
    });
    let revision = 3;
    let currentConfig = { ...saved.assistantConfig, harnessCyberAccessProgram: "automatic" };
    const getChatAssistantConfig = vi.fn().mockImplementation(async () => ({sessionId: "control", revision, settings: currentConfig}));
    const updateChatAssistantConfig = vi.fn().mockImplementation(async (_id: string, expected: number, patch: Record<string, unknown>) => {
      expect(expected).toBe(revision);
      currentConfig = { ...currentConfig, ...patch } as typeof currentConfig;
      revision += 1;
      return {sessionId: "control", revision, settings: currentConfig};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),getControlAssistantSession: vi.fn().mockResolvedValue(saved), getChatAssistantConfig, updateChatAssistantConfig,
        listChatMessages: vi.fn().mockResolvedValue([]), streamChat},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", kind: "codex_app_server", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [{model: "model", reasoningEfforts: [
          {id: "low", label: "Low", description: ""}, {id: "high", label: "High", description: ""},
          {id: "max", label: "Max", description: ""}],
          serviceTiers: [], cyberAccessPrograms: ["standard", "daybreakBlue"]}], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onNavigate = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Butler settings"})).toBeEnabled());
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Summarize the work{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledWith(expect.objectContaining({
      controlAssistant: true, sessionId: "control", harnessReasoningEffort: "high", harnessMode: "plan",
      mcpServerIds: ["notebook"], includeKnowledge: false, allowAgentMessaging: true,
    }), expect.any(Function), expect.any(AbortSignal)));
    await user.click(screen.getByRole("button", {name: "Butler settings"}));
    expect(await screen.findByRole("combobox", {name: "Butler effort"})).toHaveValue("high");
    await user.selectOptions(screen.getByRole("combobox", {name: "Butler effort"}), "max");
    await user.selectOptions(screen.getByRole("combobox", {name: "Butler cyber access"}), "daybreakBlue");
    await user.click(screen.getByRole("button", {name: "Save"}));
    expect(await screen.findByText("Saved. Applies to Butler’s next message and scheduled check.")).toBeInTheDocument();
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("control", 3,
      {harnessReasoningEffort: "max", harnessCyberAccessProgram: "daybreakBlue"});
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Continue{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenLastCalledWith(expect.objectContaining({
      harnessReasoningEffort: "max", harnessCyberAccessProgram: "daybreakBlue",
    }), expect.any(Function), expect.any(AbortSignal)));
    await user.click(screen.getByRole("button", {name: "More"}));
    await user.click(screen.getByRole("button", {name: "Full Assistant settings"}));
    expect(onNavigate).toHaveBeenCalledWith("/projects/project/workbench?view=chat&session=control&assistantSettings=open");
  });

  it("lets Butler choose first-turn settings before a saved conversation exists", async () => {
    const user = userEvent.setup();
    let config = {
      backend: "harness" as const, profileId: "local", model: "model",
      harnessReasoningEffort: undefined as string | undefined,
      harnessCyberAccessProgram: "automatic" as string,
    };
    const getChatAssistantConfig = vi.fn().mockImplementation(async () => ({ sessionId: "control", revision: 1, settings: config }));
    const updateChatAssistantConfig = vi.fn().mockImplementation(async (_id: string, _revision: number, patch: Record<string, unknown>) => {
      config = { ...config, ...patch } as typeof config;
    });
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: {id: "answer", role: "assistant", content: "Ready."},
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null),
        getChatAssistantConfig, updateChatAssistantConfig, streamChat },
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", kind: "codex_app_server", enabled: true, healthy: true,
        localOnly: true, permitsSensitiveData: true, models: ["model"], defaultModel: "model",
        modelOptions: [{model: "model", reasoningEfforts: [{id: "high", label: "High", description: ""}],
          serviceTiers: [], cyberAccessPrograms: ["daybreakBlue"]}]}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.click(screen.getByRole("button", {name: "Butler settings"}));
    await user.selectOptions(screen.getByRole("combobox", {name: "Butler effort"}), "high");
    await user.selectOptions(screen.getByRole("combobox", {name: "Butler cyber access"}), "daybreakBlue");
    await user.click(screen.getByRole("button", {name: "Save"}));
    expect(screen.getByText("Saved for Butler’s first message and scheduled check.")).toBeInTheDocument();
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("control", 1,
      { harnessReasoningEffort: "high", harnessCyberAccessProgram: "daybreakBlue" });
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Start work{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledWith(expect.objectContaining({
      controlAssistant: true, harnessReasoningEffort: "high", harnessCyberAccessProgram: "daybreakBlue",
    }), expect.any(Function), expect.any(AbortSignal)));
  });

  it("warns instead of sending when a picked Butler model is not saved", async () => {
    const user = userEvent.setup();
    const saved = {...savedButler, harnessProfileId: "codex", model: "gpt-6-sol"};
    const config = {backend: "harness" as const, profileId: "codex", model: "gpt-6-sol", harnessReasoningEffort: "max",
      harnessCyberAccessProgram: "automatic", allowSubagents: false};
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "codex", model: "gpt-6-sol",
      message: {id: "answer", role: "assistant", content: "Ready."},
    });
    const harness = (id: string, name: string, model: string) => ({id, name, kind: "codex_app_server", enabled: true, healthy: true,
      localOnly: true, permitsSensitiveData: true, models: [model], defaultModel: model,
      modelOptions: [{model, reasoningEfforts: [{id: "max", label: "Max", description: ""}], serviceTiers: []}]});
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(saved), getControlAssistantSession: vi.fn().mockResolvedValue(saved),
        getChatAssistantConfig: vi.fn().mockResolvedValue({sessionId: "control", revision: 3, settings: config}),
        updateChatAssistantConfig: vi.fn(), listChatMessages: vi.fn().mockResolvedValue([]), streamChat},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [harness("codex", "Codex", "gpt-6-sol"), harness("claude", "Claude", "claude-opus-5-5")],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.click(screen.getByRole("button", {name: "Butler settings"}));
    await waitFor(() => expect(screen.getByRole("combobox", {name: "Butler effort"})).toHaveValue("max"));
    expect(screen.queryByText(/Not saved/)).not.toBeInTheDocument();
    await user.selectOptions(screen.getByRole("combobox", {name: "Butler model"}), "Claude · claude-opus-5-5");
    expect(screen.getByText("Not saved. Butler still answers with gpt-6-sol.")).toBeInTheDocument();
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Which model?{enter}");
    expect(screen.getByRole("alert")).toHaveTextContent("Not saved. Butler still answers with gpt-6-sol. Save or discard, then send.");
    expect(streamChat).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox", {name: "Ask Butler a question"})).toHaveValue("Which model?");
    await user.click(screen.getByRole("button", {name: "Discard"}));
    expect(screen.queryByText(/Not saved/)).not.toBeInTheDocument();
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledWith(expect.objectContaining({model: "gpt-6-sol"}), expect.any(Function), expect.any(AbortSignal)));
  });

  it("loads saved settings when the panel opens before conversation restore finishes", async () => {
    const user = userEvent.setup();
    const saved = {
      id: "control", engagementId: "project", backend: "provider", providerId: "local-provider", model: "model",
      assistantConfig: {backend: "provider", profileId: "local-provider", model: "model", reasoningEffort: "high"},
    };
    let resolveSession!: (value: typeof saved) => void;
    const pendingSession = new Promise<typeof saved>((resolve) => { resolveSession = resolve; });
    const getControlAssistantSession = vi.fn().mockReturnValue(pendingSession);
    const getChatAssistantConfig = vi.fn().mockResolvedValue({sessionId: "control", revision: 2, settings: saved.assistantConfig});
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),getControlAssistantSession, getChatAssistantConfig, listChatMessages: vi.fn().mockResolvedValue([])},
      engagement: {id: "project", name: "Project"},
      providers: [{id: "local-provider", name: "Local provider", enabled: true, state: "healthy", healthy: true,
        local: true, permitsSensitiveData: true, models: ["model"], defaultModel: "model"}],
      harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.click(screen.getByRole("button", {name: "Butler settings"}));
    expect(screen.getByText("Loading Butler settings…")).toBeInTheDocument();
    resolveSession(saved);
    await waitFor(() => expect(screen.getByRole("combobox", {name: "Butler effort"})).toHaveValue("high"));
    expect(getControlAssistantSession).toHaveBeenCalledWith("project");
    expect(getChatAssistantConfig).toHaveBeenCalledWith("control");
  });

  it("loads saved effort after a settings deep link opens before the project is ready", async () => {
    const saved = {
      id: "control", engagementId: "project", backend: "harness" as const, harnessProfileId: "local", model: "model",
      assistantConfig: {backend: "harness" as const, profileId: "local", model: "model", harnessReasoningEffort: "low"},
    };
    const getControlAssistantSession = vi.fn().mockResolvedValue(saved);
    const getChatAssistantConfig = vi.fn().mockResolvedValue({sessionId: "control", revision: 2, settings: saved.assistantConfig});
    const api = {getControlAssistantSession, getChatAssistantConfig, listChatMessages: vi.fn().mockResolvedValue([])};
    let workspace = {api: undefined as typeof api | undefined, engagement: undefined as {id: string; name: string} | undefined,
      providers: [], harnesses: [] as unknown[]};
    vi.mocked(useWorkspace).mockImplementation(() => workspace as unknown as ReturnType<typeof useWorkspace>);
    const onNavigate = vi.fn();
    // Butler mode's Settings tab lends the panel a place to show Butler's settings.
    const host = document.createElement("div");
    document.body.append(host);
    function SettingsTab() {
      const bridge = useButlerPanelBridge();
      useLayoutEffect(() => { bridge?.embed({host, view: "more"}); }, [bridge?.embed]);
      return null;
    }
    const assistant = () => <DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()}><SettingsTab /></NebulaControlAssistant></ThemeProvider></DialogProvider>;
    const view = render(assistant());
    act(() => {window.dispatchEvent(new Event("nebula:open-butler-settings"));});
    expect(onNavigate).toHaveBeenCalledWith("/butler?section=settings");
    expect(within(host).getByRole("region", {name: "Butler settings"})).toBeInTheDocument();
    expect(screen.getByRole("button", {name: "Save"})).toBeDisabled();
    expect(screen.getByText("Connect to Core to load Butler settings.")).toBeVisible();

    workspace = {...workspace, api, engagement: {id: "project", name: "Project"},
      harnesses: [{id: "local", name: "Local", kind: "codex_app_server", enabled: true, healthy: true,
        localOnly: true, permitsSensitiveData: true, models: ["model"], defaultModel: "model",
        modelOptions: [{model: "model", reasoningEfforts: [{id: "low", label: "Low", description: ""},
          {id: "max", label: "Max", description: ""}], serviceTiers: []}]}]};
    view.rerender(assistant());
    await waitFor(() => expect(screen.getByRole("combobox", {name: "Butler effort"})).toHaveValue("low"));
    expect(screen.getByRole("button", {name: "Save"})).toBeEnabled();
    expect(getControlAssistantSession).toHaveBeenCalledWith("project");
    expect(getChatAssistantConfig).toHaveBeenCalledWith("control");
  });

  it.each(["saved", "refused"])("a slow settings save that is %s leaves the project opened meanwhile alone", async (outcome) => {
    const user = userEvent.setup();
    const session = (project: string) => ({ ...savedButler, id: `control-${project}`, engagementId: project });
    const config = (id: string, effort: string) => ({ sessionId: id, revision: 1, settings: { backend: "harness", profileId: "local", model: "model", harnessReasoningEffort: effort } });
    let finish!: () => void;
    const updateChatAssistantConfig = vi.fn(() => new Promise<void>((resolve, reject) => {
      finish = () => outcome === "saved" ? resolve() : reject(new Error("Project A refused"));
    }));
    const api = {
      getControlAssistantSession: vi.fn(async (project: string) => session(project)),
      getChatAssistantConfig: vi.fn(async (id: string) => config(id, id === "control-a" ? "low" : "high")),
      updateChatAssistantConfig, listChatMessages: vi.fn().mockResolvedValue([]),
    };
    const shows = (project: string) => vi.mocked(useWorkspace).mockReturnValue({
      api, engagement: { id: project, name: project }, providers: [],
      harnesses: [{ id: "local", name: "Local", kind: "codex_app_server", enabled: true, healthy: true, localOnly: true, permitsSensitiveData: true, models: ["model"], defaultModel: "model",
        modelOptions: [{ model: "model", reasoningEfforts: ["low", "high", "max"].map((id) => ({ id, label: id, description: "" })), serviceTiers: [] }] }],
    } as unknown as ReturnType<typeof useWorkspace>);
    shows("a");
    const tree = () => <DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>;
    const view = render(tree());
    const effort = () => screen.getByRole("combobox", { name: "Butler effort" });
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    await user.selectOptions(effort(), "max");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(updateChatAssistantConfig).toHaveBeenCalledTimes(1));
    shows("b");
    view.rerender(tree());
    await user.click(screen.getByRole("button", { name: "Butler settings" }));
    await waitFor(() => expect(effort()).toHaveValue("high"));
    await user.selectOptions(effort(), "max");
    await act(async () => { finish(); await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(effort()).toHaveValue("max");
    expect(screen.queryByText(/^Saved\. Applies/)).not.toBeInTheDocument();
    expect(screen.queryByText("Project A refused")).not.toBeInTheDocument();
  });

  it("sends provider effort without Codex-only settings after Core readback", async () => {
    const user = userEvent.setup();
    const saved = {
      id: "control", engagementId: "project", backend: "provider", providerId: "local-provider", model: "model",
      assistantConfig: {backend: "provider", profileId: "local-provider", model: "model", reasoningEffort: "high"},
    };
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "provider", providerId: "local-provider", model: "model",
      message: {id: "answer", role: "assistant", content: "Ready."},
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),getControlAssistantSession: vi.fn().mockResolvedValue(saved),
        getChatAssistantConfig: vi.fn().mockResolvedValue({sessionId: "control", revision: 2,
          settings: {...saved.assistantConfig, harnessCyberAccessProgram: "automatic"}}),
        listChatMessages: vi.fn().mockResolvedValue([]), streamChat},
      engagement: {id: "project", name: "Project"},
      providers: [{id: "local-provider", name: "Local provider", enabled: true, healthy: true,
        local: true, permitsSensitiveData: true, models: ["model"], defaultModel: "model"}],
      harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Check status{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledWith(expect.objectContaining({
      reasoningEffort: "high", harnessCyberAccessProgram: undefined,
      harnessReasoningEffort: undefined, harnessServiceTier: undefined, harnessMode: undefined,
    }), expect.any(Function), expect.any(AbortSignal)));
  });

  it("uses the same saved Butler chat for successive voice questions", async () => {
    class VoiceChannel extends EventTarget {
      readyState = "open";
      send() {}
      close() { this.readyState = "closed"; }
      emit(event: Record<string, unknown>) { this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(event) })); }
    }
    class VoicePeer extends EventTarget {
      static latest: VoicePeer;
      channel = new VoiceChannel();
      iceGatheringState = "complete";
      localDescription = { sdp: "v=0\r\nvoice-offer\r\n" };
      constructor() { super(); VoicePeer.latest = this; }
      createDataChannel() { return this.channel; }
      addTrack() { return {}; }
      async createOffer() { return { type: "offer", sdp: this.localDescription.sdp }; }
      async setLocalDescription() {}
      async setRemoteDescription() {}
      close() {}
    }
    const originalSecure = window.isSecureContext;
    const originalDevices = navigator.mediaDevices;
    Object.defineProperty(window, "isSecureContext", { configurable: true, value: true });
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia: vi.fn().mockResolvedValue({
      getTracks: () => [{ stop: vi.fn() }], getAudioTracks: () => [{ enabled: true }],
    }) } });
    vi.stubGlobal("RTCPeerConnection", VoicePeer);
    const saved = { id: "control", engagementId: "project", backend: "harness", harnessProfileId: "local", model: "model" };
    // Initial panel restore can still be pending when Voice starts. The first
    // spoken turn must adopt Core's already-saved conversation on its own.
    const getControlAssistantSession = vi.fn().mockResolvedValueOnce(null).mockResolvedValue(saved);
    const getOrCreateControlAssistantSession = vi.fn().mockResolvedValue({ ...saved, isControlAssistant: true });
    const streamChat = vi.fn().mockResolvedValue({ sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { id: "answer", role: "assistant", content: "I remember." } });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getControlAssistantSession, getOrCreateControlAssistantSession, streamChat, startVoiceSession: vi.fn().mockResolvedValue({ session_id: "live", sdp: "answer" }),
        getVoiceWorkRoster: vi.fn().mockResolvedValue({ project: { id: "project", name: "Project" }, chats: [], missions: [], more_chats: false, more_missions: false }) },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      const user = userEvent.setup();
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", { name: "Open Butler" }));
      await user.click(await screen.findByRole("button", { name: "Start Butler Voice" }));
      await waitFor(() => expect(VoicePeer.latest).toBeDefined());
      VoicePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "Remember blue.", start_ms: 100, end_ms: 600 });
      VoicePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 800, delegation: { id: "first", target: "client" } });
      await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1), { timeout: 3_000 });
      VoicePeer.latest.channel.emit({ type: "session.output_transcript.delta", delta: "I remember.", start_ms: 900, end_ms: 1_200 });
      VoicePeer.latest.channel.emit({ type: "session.input_transcript.delta", delta: "What color?", start_ms: 2_000, end_ms: 2_500 });
      VoicePeer.latest.channel.emit({ type: "session.delegation.created", offset_ms: 2_700, delegation: { id: "second", target: "client" } });
      await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(2), { timeout: 3_000 });
      expect(streamChat.mock.calls[0][0]).toMatchObject({ sessionId: "control", messages: [{ role: "user", content: "Remember blue." }] });
      expect(streamChat.mock.calls[1][0]).toMatchObject({ sessionId: "control", messages: [{ role: "user", content: "What color?" }] });
      expect(streamChat.mock.calls[0][0].contextAttachments).toBeUndefined();
      expect(streamChat.mock.calls[1][0].contextAttachments).toBeUndefined();
      expect(getControlAssistantSession).toHaveBeenCalledWith("project");
      expect(getOrCreateControlAssistantSession).toHaveBeenCalledTimes(2);
    } finally {
      Object.defineProperty(window, "isSecureContext", { configurable: true, value: originalSecure });
      Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: originalDevices });
      vi.unstubAllGlobals();
    }
  });

  it("shows a durable chat link from a successful work receipt when the model omits it", async () => {
    const user = userEvent.setup();
    const sessionId = "70d5a305-6f30-4270-b27d-2322d7385fbf";
    const url = `/projects/project/workbench?view=chat&session=${sessionId}`;
    const getControlAssistantSession = vi.fn().mockResolvedValue(null);
    const listChatMessages = vi.fn().mockResolvedValue([
      { id: "question", role: "user", content: "Start an assistant" },
      { id: "answer", role: "assistant", content: "I started it." },
    ]);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "work-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Started", evidenceIds: [], artifacts: [], step: 0,
        receipt: { session_id: sessionId, url, butler_operation: "nebula.work.start_chat", butler_project_id: "project" } });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { id: "answer", role: "assistant", content: "I started it." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession, listChatMessages, streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onNavigate = vi.fn();
    const mounted = render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "Start an assistant{enter}");
    const link = await screen.findByRole("link", { name: "Open chat" });
    expect(link).toHaveAttribute("href", url);
    await user.click(link);
    expect(onNavigate).toHaveBeenCalledExactlyOnceWith(url);
    getControlAssistantSession.mockResolvedValue({ id: "control", engagementId: "project", backend: "harness", harnessProfileId: "local", model: "model" });
    mounted.unmount();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    expect(await screen.findByRole("link", { name: "Open chat" })).toHaveAttribute("href", url);
  });

  it("opens Butler mode from the launcher instead of a floating panel", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()}>
      <header><NebulaAssistantLauncherButton /></header>
    </NebulaControlAssistant></ThemeProvider></DialogProvider>);
    const launcher = screen.getByRole("button", { name: "Open Butler" });
    expect(launcher.closest("header")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Open Butler" })).toHaveLength(1);
    await user.click(launcher);
    expect(onNavigate).toHaveBeenCalledWith("/butler");
    expect(screen.queryByRole("dialog", { name: "Butler" })).not.toBeInTheDocument();
  });

  it("opens Butler mode for the project in the URL before the workspace selects it", async () => {
    window.history.replaceState(null, "", "/projects/project-from-url/workbench?view=chat");
    try {
      const user = userEvent.setup();
      const onNavigate = vi.fn();
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()}>
        <header><NebulaAssistantLauncherButton /></header>
      </NebulaControlAssistant></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", { name: "Open Butler" }));
      expect(onNavigate).toHaveBeenCalledWith("/butler?project=project-from-url");
    } finally {
      window.history.replaceState(null, "", "/");
    }
  });

  it("checks the selected project's incidents before Butler opens and clears its cue on project switch", async () => {
    let openCount = 2;
    const request = vi.fn().mockImplementation(async (path: string) => ({
      project_id: path.includes("project-b") ? "project-b" : "project-a",
      authority: "watch", watched_goals: [], incidents: [], decisions: [], resources: [], coverage_gaps: [],
      summary: { watched_goals: 0, open_incidents: path.includes("project-b") ? 0 : openCount,
        acknowledged_incidents: 0, resolved_incidents: 0, account_resources: 0, harness_quota_resources: 0 },
      capabilities: { authority_levels: ["watch"], incidents: true, decisions: false, agent_reports: true,
        machine_alerts: true, resource_alerts: true, live_events: false },
    }));
    const api = { request, getControlAssistantSession: vi.fn().mockResolvedValue(null) };
    let projectId = "project-a";
    let coreState: "online" | "offline" = "online";
    vi.mocked(useWorkspace).mockImplementation(() => ({ api, coreState,
      engagement: { id: projectId, name: projectId }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>));
    const view = render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}>
      <header><NebulaAssistantLauncherButton mobile /></header>
    </NebulaControlAssistant></ThemeProvider></DialogProvider>);
    expect(await screen.findByRole("button", { name: "Open Butler; 2 open incidents need attention in the selected project" })).toBeVisible();
    expect(request).toHaveBeenCalledWith("engagements/project-a/butler/overview", { signal: expect.any(AbortSignal) });

    openCount = 3;
    fireEvent(document, new Event("visibilitychange"));
    expect(await screen.findByRole("button", { name: "Open Butler; 3 open incidents need attention in the selected project" })).toBeVisible();

    coreState = "offline";
    view.rerender(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}>
      <header><NebulaAssistantLauncherButton mobile /></header>
    </NebulaControlAssistant></ThemeProvider></DialogProvider>);
    expect(screen.getByRole("button", { name: "Open Butler; 3 open incidents need attention in the selected project" })).toBeVisible();
    openCount = 1;
    coreState = "online";
    view.rerender(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}>
      <header><NebulaAssistantLauncherButton mobile /></header>
    </NebulaControlAssistant></ThemeProvider></DialogProvider>);
    expect(await screen.findByRole("button", { name: "Open Butler; 1 open incident needs attention in the selected project" })).toBeVisible();

    projectId = "project-b";
    view.rerender(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}>
      <header><NebulaAssistantLauncherButton mobile /></header>
    </NebulaControlAssistant></ThemeProvider></DialogProvider>);
    expect(screen.getByRole("button", { name: "Open Butler" })).toHaveAttribute("title", "Butler");
    await waitFor(() => expect(request).toHaveBeenCalledWith("engagements/project-b/butler/overview", { signal: expect.any(AbortSignal) }));
  });

  it("scrolls the mobile body to a new Butler reply", async () => {
    const user = userEvent.setup();
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({ matches: true, addListener: vi.fn(), removeListener: vi.fn(),
      addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn() });
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { id: "answer", role: "assistant", content: "I checked the mission." },
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", { name: "Open Butler" }));
      const body = screen.getByRole("log", { name: "Butler conversation" }).parentElement?.parentElement as HTMLElement;
      Object.defineProperty(body, "scrollHeight", { configurable: true, value: 700 });
      await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "Check the mission{enter}");
      expect(await screen.findByText("I checked the mission.")).toBeVisible();
      await waitFor(() => expect(body.scrollTop).toBe(700));
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it.each([
    {response: "confirmed", lostResponse: false},
    {response: "lost after Core saved the draft", lostResponse: true},
  ])("creates a Butler draft after a $response response and waits for exact Core readback before navigation", async ({lostResponse}) => {
    const user = userEvent.setup();
    const reportId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const saved = {id: reportId, engagementId: "project", title: "Synthetic report", status: "draft",
      executiveSummary: "Current summary", findingIds: [], observationIds: [], revision: 1};
    const getReport = vi.fn().mockRejectedValueOnce(new ApiError("Missing", 404)).mockResolvedValue(saved);
    const createReport = lostResponse
      ? vi.fn().mockRejectedValue(new Error("The create response was lost after Core saved the draft"))
      : vi.fn().mockResolvedValue(saved);
    const retryResource = vi.fn().mockResolvedValue(undefined);
    const onNavigate = vi.fn();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "report-create", capability: "nebula.capabilities.change",
        status: "complete", summary: "Create draft", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.reports.create", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "report_create", project_id: "project", report_id: reportId, title: "Synthetic report",
            executive_summary: "Current summary", finding_ids: [], observation_ids: []}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I requested the draft."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getReport},
      coreState: "online", engagement: {id: "project", name: "Project"}, createReport, retryResource,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Create a report{enter}");
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith(`/projects/project/reports/${reportId}`));
    expect(createReport).toHaveBeenCalledWith({engagementId: "project", reportId, title: "Synthetic report",
      executiveSummary: "Current summary", findingIds: [], observationIds: []});
    expect(createReport).toHaveBeenCalledTimes(1);
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(retryResource).toHaveBeenCalledWith("reports");
  });

  it("opens the saved review revision for human sign-off without signing for the operator", async () => {
    const user = userEvent.setup();
    const reportId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const getReport = vi.fn().mockResolvedValue({id: reportId, engagementId: "project", title: "Synthetic report",
      status: "review", revision: 3});
    const onNavigate = vi.fn();
    const signOffReport = vi.fn();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "report-signoff", capability: "nebula.capabilities.change",
        status: "complete", summary: "Open signoff", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.reports.signoff", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "report_signoff", project_id: "project", report_id: reportId, expected_revision: 3}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "Please review before signing."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getReport},
      coreState: "online", engagement: {id: "project", name: "Project"}, signOffReport,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Open sign-off for the synthetic Butler report{enter}");
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith(`/projects/project/reports/${reportId}?butler_signoff=3`));
    expect(streamChat).toHaveBeenCalledTimes(1);
    expect(signOffReport).not.toHaveBeenCalled();
  });

  it("asks the requesting browser before deleting an exact draft and confirms the Core result", async () => {
    const user = userEvent.setup();
    const reportId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const getReport = vi.fn().mockResolvedValue({id: reportId, engagementId: "project", title: "Synthetic draft",
      status: "draft", revision: 3});
    const deleteReport = vi.fn().mockResolvedValue(undefined);
    const onNavigate = vi.fn();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "report-delete", capability: "nebula.capabilities.change",
        status: "complete", summary: "Delete draft", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.reports.delete", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "report_delete", project_id: "project", report_id: reportId,
            expected_revision: 3, title: "Synthetic draft"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I requested deletion."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getReport},
      coreState: "online", engagement: {id: "project", name: "Project"}, deleteReport,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const ask = async () => {
      await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Delete the synthetic draft{enter}");
    };
    await ask();
    const first = await screen.findByRole("dialog", {name: "Permanently delete Synthetic draft?"});
    await user.click(within(first).getByRole("button", {name: "Cancel"}));
    expect(deleteReport).not.toHaveBeenCalled();
    expect(await screen.findByText(/was not deleted. No change was saved/)).toBeVisible();
    await ask();
    const second = await screen.findByRole("dialog", {name: "Permanently delete Synthetic draft?"});
    await user.click(within(second).getByRole("button", {name: "Delete report"}));
    await waitFor(() => expect(deleteReport).toHaveBeenCalledWith(reportId, "project", 3));
    expect(getReport).toHaveBeenCalledTimes(3);
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith("/projects/project/reports"));
  });

  it.each([
    { name: "desktop transcript", mobile: false },
    { name: "mobile body", mobile: true },
  ])("shows a jump to the latest Butler message when reading older messages in the $name", async ({ mobile }) => {
    const user = userEvent.setup();
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockReturnValue({ matches: mobile, addListener: vi.fn(), removeListener: vi.fn(),
      addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn() });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        listChatMessages: vi.fn().mockResolvedValue([
          { id: "first", role: "user", content: "Earlier question" },
          { id: "last", role: "assistant", content: "Latest answer" },
        ]) },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", { name: "Open Butler" }));
      const transcript = screen.getByRole("log", { name: "Butler conversation" });
      expect(await screen.findByText("Latest answer")).toBeVisible();
      const surface = mobile ? transcript.parentElement?.parentElement as HTMLElement : transcript;
      Object.defineProperty(surface, "scrollHeight", { configurable: true, value: 700 });
      Object.defineProperty(surface, "clientHeight", { configurable: true, value: 200 });
      if (mobile) {
        vi.spyOn(surface, "getBoundingClientRect").mockReturnValue({ bottom: 200 } as DOMRect);
        vi.spyOn(transcript.lastElementChild as HTMLElement, "getBoundingClientRect").mockReturnValue({ bottom: 700 } as DOMRect);
      }
      surface.scrollTop = 100;
      fireEvent.scroll(surface);
      const jump = await screen.findByRole("button", { name: "Scroll to latest message" });
      expect(jump).toHaveAttribute("title", "Scroll to latest message");
      await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "Draft stays here");
      expect(jump).toBeVisible();
      await user.click(jump);
      expect(surface.scrollTop).toBe(700);
      expect(screen.queryByRole("button", { name: "Scroll to latest message" })).not.toBeInTheDocument();
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it("opens from the global icon, applies a device theme, and keeps the setting catalog reachable", async () => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.click(screen.getByRole("button", { name: "More" }));
    await user.click(screen.getByText("Settings I can help with"));
    await user.click(screen.getByRole("button", { name: "Light" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(localStorage.getItem("nebula.theme")).toBe("light");
    await user.type(screen.getByRole("textbox", { name: "Find a setting" }), "provider");
    await user.click(screen.getByRole("button", { name: /Model providers.*Direct actions available/ }));
    expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.providers" }));
    expect(screen.getByRole("button", { name: "Show Butler" })).toBeInTheDocument();
  });

  it.each([
    ["open TypeSafe API key", "settings.typesafe"],
    ["open VPN egress", "settings.vpn-egress"],
  ])("opens private entry for %s without asking a model for its input", async (prompt, id) => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), prompt);
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({id}));
  });

  it.each(["Butler model and effort", "Butler Voice timeout"])("keeps %s visible when opened and revisited from Chat and Work", async (label) => {
    const user = userEvent.setup();
    const api = {
      request: vi.fn().mockResolvedValue({project_id: "project", authority: "watch", watched_goals: [], incidents: [], decisions: [], resources: [], coverage_gaps: [], actions: [], recovery_cases: [],
        summary: {watched_goals: 0, open_incidents: 0, acknowledged_incidents: 0, resolved_incidents: 0, account_resources: 0, harness_quota_resources: 0, recovery_attention: 0},
        capabilities: {authority_levels: ["watch"], incidents: true, decisions: false, agent_reports: true, machine_alerts: true, resource_alerts: true, live_events: false}}),
      getControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
      getChatAssistantConfig: vi.fn().mockResolvedValue({sessionId: "control", revision: 1,
        settings: {backend: "harness", profileId: "local", model: "model"}}),
      listChatMessages: vi.fn().mockResolvedValue([{id: "settings-link", role: "assistant", content: `[${label}](/settings#butler-settings)`}]),
      getPendingChatTurn: vi.fn().mockResolvedValue(undefined),
      getButlerVoiceSettings: vi.fn().mockResolvedValue({autoPauseSeconds: 20, revision: 1}),
    };
    vi.mocked(useWorkspace).mockReturnValue({api, coreState: "online", engagement: {id: "project", name: "Project"}, providers: [], harnesses: []} as unknown as ReturnType<typeof useWorkspace>);
    const onOpenSetting = vi.fn(() => window.dispatchEvent(new Event("nebula:open-butler-settings")));
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await screen.findByRole("link", {name: label});
    const send = async () => {
      const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
      await waitFor(() => expect(composer).toBeEnabled());
      await user.type(composer, `open ${label}`);
      await waitFor(() => expect(screen.getByRole("button", {name: "Send to Butler"})).toBeEnabled());
      await user.click(screen.getByRole("button", {name: "Send to Butler"}));
      expect(screen.getByRole("dialog", {name: "Butler"})).toBeVisible();
      expect(screen.getByRole("region", {name: "Butler settings"})).toBeVisible();
    };
    await send();
    await user.click(screen.getByRole("button", {name: "Chat"}));
    await user.click(screen.getByRole("link", {name: label}));
    expect(screen.getByRole("region", {name: "Butler settings"})).toBeVisible();
    await user.click(screen.getByRole("button", {name: "Work"}));
    await send();
  });

  it("changes device themes from natural text requests without a project or model", async () => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    const onCloseSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} onCloseSetting={onCloseSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "change to zero theme");
    expect(screen.getByRole("button", { name: "Send to Butler" })).toBeEnabled();
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "{enter}");
    await waitFor(() => expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.appearance" })));
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("zero-dark"));
    expect(localStorage.getItem("nebula.theme")).toBe("zero-dark");
    await waitFor(() => expect(onCloseSetting).toHaveBeenCalled(), { timeout: 4000 });
    expect(screen.getByText("Changed this device to Zero Dark. The choice is saved in this browser.")).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: "Ask Butler a question" }), { target: { value: "change it to the light theme" } });
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "{enter}");
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("light"));
    expect(localStorage.getItem("nebula.theme")).toBe("light");
    await waitFor(() => expect(screen.getByText("Changed this device to Light. The choice is saved in this browser.")).toBeInTheDocument(), { timeout: 4000 });
    fireEvent.change(screen.getByRole("textbox", { name: "Ask Butler a question" }), { target: { value: "change it to the rainbow theme" } });
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "{enter}");
    expect(screen.getByText("I couldn't identify that theme. Choose one in Settings → Appearance.")).toBeInTheDocument();
    expect(document.documentElement.dataset.theme).toBe("light");
  }, 15_000);

  it("applies a model-selected theme action on this browser and confirms it after readback", async () => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    const onCloseSetting = vi.fn();
    const getControlAssistantSession = vi.fn().mockResolvedValue(null);
    const listChatMessages = vi.fn().mockResolvedValue([
      { id: "question", role: "user", content: "could you make the screen look like Nebula Zero?" },
      { id: "answer", role: "assistant", content: "The theme request is pending in the browser." },
    ]);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({
        type: "tool_completed", turnId: "turn", toolCallId: "theme-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Action requested", evidenceIds: [], artifacts: [], step: 0,
        receipt: { state: "pending_browser_apply", butler_operation: "nebula.settings.set_device_theme", butler_project_id: "project", client_action: { kind: "device_theme", theme: "zero-dark" } },
      });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { id: "answer", role: "assistant", content: "Applying Zero Dark on this device." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession, listChatMessages, streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    const mounted = render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} onCloseSetting={onCloseSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "could you make the screen look like Nebula Zero?{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.appearance" })));
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("zero-dark"));
    await waitFor(() => expect(onCloseSetting).toHaveBeenCalled(), { timeout: 4000 });
    expect(screen.getByText("Changed this device to Zero Dark. The choice is saved in this browser.")).toBeInTheDocument();
    getControlAssistantSession.mockResolvedValue({ id: "control", engagementId: "project", backend: "harness", harnessProfileId: "local", model: "model" });
    mounted.unmount();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} onCloseSetting={onCloseSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await waitFor(() => expect(listChatMessages).toHaveBeenCalledWith("control"));
    expect(await screen.findByText("Changed this device to Zero Dark. The choice is saved in this browser.")).toBeInTheDocument();
  });

  it("requires operator confirmation for a model-selected Host action before Core readback", async () => {
    const user = userEvent.setup();
    const original = { executionMode: "docker", approvalPolicy: "always", networkEnabled: false, revision: 2 };
    const saved = { ...original, executionMode: "host", revision: 3 };
    const getAutomationPolicy = vi.fn().mockResolvedValueOnce(original).mockResolvedValueOnce(saved);
    const updateAutomationPolicy = vi.fn().mockResolvedValue(saved);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "mode-call", capability: "nebula.settings.set_project_mode",
        status: "complete", summary: "Action requested", evidenceIds: [], artifacts: [], step: 0,
        receipt: { state: "pending_browser_apply", client_action: { kind: "project_execution_mode", mode: "host" } } });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { role: "assistant", content: "I requested the Host mode change." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getAutomationPolicy, updateAutomationPolicy },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onOpenSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} onCloseSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "could you get this project's commands running on the host for me?{enter}");
    await waitFor(() => expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.network-scope" })));
    expect(await screen.findByRole("heading", { name: "Switch Project to Host mode?" })).toBeInTheDocument();
    expect(screen.getByText(/Agents in new sessions can access and modify host folders/)).toBeInTheDocument();
    expect(updateAutomationPolicy).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Switch to Host mode" }));
    await waitFor(() => expect(updateAutomationPolicy).toHaveBeenCalledWith("project", expect.objectContaining({
      executionMode: "host", hostAccessAcknowledged: true, expectedRevision: 2,
    })));
    await waitFor(() => expect(getAutomationPolicy).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByText(/Project is now in Host mode for new sessions/)).toBeInTheDocument(), { timeout: 4000 });
  });

  it("confirms Butler project archive on the requesting browser and checks Core before moving", async () => {
    const user = userEvent.setup();
    const projectId = "70d5a305-6f30-4270-b27d-2322d7385fbf";
    const nextId = "b8e0e1a2-53d3-4adf-a7db-bb0e069da57e";
    const current = {id: projectId, name: "Fixture project", status: "active", revision: 4};
    const archived = {...current, status: "archived", revision: 5};
    const getProjectLifecycle = vi.fn().mockResolvedValueOnce(current).mockResolvedValueOnce(current).mockResolvedValueOnce(archived);
    const setEngagementArchived = vi.fn().mockResolvedValue(nextId);
    const onNavigate = vi.fn();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "archive-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending browser confirmation", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.projects.archive", butler_project_id: projectId,
          state: "pending_browser_apply", client_action: {kind: "project_archive", project_id: projectId, name: current.name, expected_revision: 4}} });
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I asked the browser to confirm the archive."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue({...savedButler, engagementId: projectId}),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getProjectLifecycle},
      coreState: "online", engagement: {id: projectId, name: current.name}, setEngagementArchived,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Archive Fixture project{enter}");
    expect(await screen.findByRole("heading", {name: "Remove Fixture project?"})).toBeVisible();
    expect(setEngagementArchived).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.getByText("Fixture project remains active. No change was saved.")).toBeVisible());
    await user.type(composer, "Archive Fixture project{enter}");
    await user.click(await screen.findByRole("button", {name: "Remove project"}));
    await waitFor(() => expect(setEngagementArchived).toHaveBeenCalledWith(projectId, true, 4));
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith(`/projects/${nextId}/workbench?view=chat`));
    expect(getProjectLifecycle).toHaveBeenCalledTimes(3);
  });

  it("keeps Butler transcript export on the requesting device after confirmation and Core readback", async () => {
    const user = userEvent.setup();
    const chatId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const chat = {id: chatId, engagementId: "project", title: "Research", revision: 4,
      backend: "provider", model: "model", createdAt: "2026-10-30T00:00:00Z", updatedAt: "2026-10-30T00:00:00Z"};
    const getChatSession = vi.fn().mockResolvedValue(chat);
    const listChatMessages = vi.fn().mockResolvedValue([]);
    const createObjectURL = vi.fn().mockReturnValue("blob:butler-export");
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "export-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.chats.export", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "chat_export", project_id: "project", session_id: chatId, expected_revision: 4}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I asked this browser to export the chat."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getChatSession, listChatMessages},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", {name: "Open Butler"}));
      const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
      await user.type(composer, "Export the Research transcript{enter}");
      expect(await screen.findByRole("heading", {name: "Export Research?"})).toBeVisible();
      expect(listChatMessages).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", {name: "Cancel"}));
      await waitFor(() => expect(screen.getByText("Research was not exported. No download started.")).toBeVisible());
      expect(createObjectURL).not.toHaveBeenCalled();
      await user.type(composer, "Export the Research transcript{enter}");
      await user.click(await screen.findByRole("button", {name: "Export transcript"}));
      await waitFor(() => expect(listChatMessages).toHaveBeenCalledWith(chatId));
      await waitFor(() => expect(screen.getByText(/Started a Markdown transcript download for Research/)).toBeVisible());
      expect(getChatSession).toHaveBeenCalledTimes(4);
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      expect(anchorClick).toHaveBeenCalledTimes(1);
    } finally {
      anchorClick.mockRestore();
    }
  });

  it("shows a rotated storage token only in the requesting browser", async () => {
    const user = userEvent.setup();
    const sourceId = "b96e898d-207f-4943-846e-c00f4415fc26";
    const source = {id: sourceId, name: "Fixture NAS", engagement_id: "project", enabled: true,
      backend: "provider", profile_id: "local", model: "model", revision: 1,
      reporting_interval_seconds: 900, callback_url: null, callback_credential_ref: null, last_report_at: null};
    const changed = {...source, revision: 2};
    const storageDashboard = vi.fn().mockResolvedValueOnce({sources: [source]})
      .mockResolvedValueOnce({sources: [source]}).mockResolvedValueOnce({sources: [changed]});
    const rotateStorageSource = vi.fn().mockResolvedValue({source: changed, token: "one-time-secret"});
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "storage-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.storage.rotate", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "storage_rotate", project_id: "project", source_id: sourceId,
            expected_revision: 1, name: "Fixture NAS"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I asked this browser to rotate the storage token."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {baseUrl: "/api/v1", getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, storageDashboard, rotateStorageSource},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Rotate the NAS token{enter}");
    expect(await screen.findByRole("heading", {name: "Rotate Fixture NAS's storage token?"})).toBeVisible();
    expect(rotateStorageSource).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Rotate token"}));
    const issued = await screen.findByRole("region", {name: "New storage source token"});
    expect(within(issued).getByLabelText("Source token")).toHaveValue("one-time-secret");
    expect(within(issued).getByLabelText("Webhook URL")).toHaveValue(`${window.location.origin}/api/v1/storage/events`);
    expect(screen.getByRole("log", {name: "Butler conversation"})).not.toHaveTextContent("one-time-secret");
    expect(JSON.stringify(localStorage)).not.toContain("one-time-secret");
    expect(rotateStorageSource).toHaveBeenCalledWith(source);
    await user.click(within(issued).getByRole("button", {name: "Done"}));
    expect(screen.queryByRole("region", {name: "New storage source token"})).not.toBeInTheDocument();
  });

  it("confirms Butler file deletion and verifies the requesting-device download", async () => {
    const user = userEvent.setup();
    const content = "Saved workspace text\n";
    const {sha256Hex} = await import("../sha256");
    const hash = sha256Hex(content);
    const deleteWorkspaceEntry = vi.fn().mockResolvedValue({path: "notes/research.txt"});
    const previewWorkspaceFile = vi.fn().mockRejectedValue(new ApiError("Missing", 404));
    const blob = new Blob([content], {type: "text/plain"});
    Object.defineProperty(blob, "arrayBuffer", {value: vi.fn().mockResolvedValue(new TextEncoder().encode(content).buffer)});
    const downloadWorkspaceFile = vi.fn().mockResolvedValue(blob);
    const createObjectURL = vi.fn().mockReturnValue("blob:butler-workspace");
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    let requestCount = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      const isDownload = requestCount++ === 2;
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `file-${requestCount}`,
        capability: "nebula.capabilities.change", status: "complete", summary: "Pending on browser",
        evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: isDownload ? "nebula.workspace.download_file" : "nebula.workspace.delete_file",
          butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: isDownload ? "workspace_download" : "workspace_delete", project_id: "project",
            path: "notes/research.txt", expected_sha256: hash, ...(isDownload ? {size: content.length} : {})}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I requested the file action."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, deleteWorkspaceEntry,
        previewWorkspaceFile, downloadWorkspaceFile},
      engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", {name: "Open Butler"}));
      const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
      await user.type(composer, "Delete the research file{enter}");
      await user.click(await screen.findByRole("button", {name: "Cancel"}));
      await waitFor(() => expect(screen.getByText("notes/research.txt was not deleted.")).toBeVisible());
      expect(deleteWorkspaceEntry).not.toHaveBeenCalled();
      await user.type(composer, "Delete the research file{enter}");
      await user.click(await screen.findByRole("button", {name: "Delete"}));
      await waitFor(() => expect(deleteWorkspaceEntry).toHaveBeenCalledWith("project", "notes/research.txt", hash));
      await waitFor(() => expect(screen.getByText(/Core no longer serves the file/)).toBeVisible());
      expect(previewWorkspaceFile).toHaveBeenCalledWith("project", "notes/research.txt");
      await user.type(composer, "Download the research file{enter}");
      await waitFor(() => expect(downloadWorkspaceFile).toHaveBeenCalledWith("project", "notes/research.txt"));
      await waitFor(() => expect(screen.getByText(/Started a download of notes\/research.txt/)).toBeVisible());
      expect(createObjectURL).toHaveBeenCalledOnce();
      expect(anchorClick).toHaveBeenCalledOnce();
    } finally {
      anchorClick.mockRestore();
    }
  });

  it("refreshes Core-saved records and explains a failed visible-list refresh", async () => {
    const user = userEvent.setup();
    const retryResource = vi.fn().mockResolvedValue(undefined);
    let calls = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      const records = [
        {resource: "assets", operation: "nebula.assets.create"},
        {resource: "findings", operation: "nebula.findings.update"},
        {resource: "evidence", operation: "nebula.workspace.preserve_evidence"},
      ] as const;
      const {resource, operation} = records[calls++] ?? records[2];
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `record-${calls}`, capability: "nebula.capabilities.change",
        status: "complete", summary: "Core saved the record", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: operation, butler_project_id: "project",
          state: "core_records_saved", read_back: true, client_action: {kind: "records_refresh", project_id: "project", resource}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model", message: {role: "assistant", content: `Stored fixture result ${calls}.`}};
    });
    vi.mocked(useWorkspace).mockReturnValue({api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
      getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat}, retryResource,
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true, permitsSensitiveData: true,
        models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Save the synthetic inventory record{enter}");
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("assets"));
    expect(await screen.findByText("Core confirmed the record change and refreshed assets.")).toBeVisible();
    retryResource.mockRejectedValueOnce(new Error("Synthetic list outage"));
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Revise the synthetic candidate record{enter}");
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("findings"));
    expect(await screen.findByText("Core confirmed the record change. The findings list could not refresh; use Retry.")).toBeVisible();
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Preserve the exact workspace result as Evidence{enter}");
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("evidence"));
    expect(await screen.findByText("Core confirmed the record change and refreshed evidence.")).toBeVisible();
  });

  it("refreshes Notes for a Core-saved Butler note without writing it again", async () => {
    const user = userEvent.setup();
    const retryResource = vi.fn().mockResolvedValue(undefined);
    const noteId = "b96e898d-207f-4943-846e-c00f4415fc26";
    const createButlerNote = vi.fn();
    const updateObservation = vi.fn();
    let calls = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      const steps = [
        {operation: "nebula.notes.create", title: "Saved note", revision: 1, kind: "created"},
        {operation: "nebula.notes.update", title: "Revised note", revision: 2, kind: "updated"},
      ] as const;
      const step = steps[calls++] ?? steps[1];
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `note-${calls}`, capability: "nebula.capabilities.change",
        status: "complete", summary: "Core saved the note", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: step.operation, butler_project_id: "project", state: "core_records_saved", read_back: true,
          client_action: {kind: "note_saved", project_id: "project", note_id: noteId, title: step.title, revision: step.revision, operation: step.kind}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model", message: {role: "assistant", content: `Saved fixture note ${calls}.`}};
    });
    vi.mocked(useWorkspace).mockReturnValue({api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
      getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, createButlerNote, updateObservation}, retryResource,
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true, permitsSensitiveData: true,
        models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Create the synthetic project note{enter}");
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("notes"));
    expect(await screen.findByText("Created note “Saved note” at Core revision 1. Core confirmed its saved fields and links.")).toBeVisible();
    retryResource.mockRejectedValueOnce(new Error("Synthetic list outage"));
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Revise the synthetic project note{enter}");
    expect(await screen.findByText("Updated note “Revised note” at Core revision 2. Core confirmed its saved fields and links. The Notes list could not refresh; use Retry Notes.")).toBeVisible();
    expect(retryResource).toHaveBeenCalledTimes(2);
    expect(createButlerNote).not.toHaveBeenCalled();
    expect(updateObservation).not.toHaveBeenCalled();
  });

  it("lets the requesting browser upload binary workspace bytes after a scoped Butler handoff", async () => {
    const user = userEvent.setup();
    const {sha256Hex} = await import("../sha256");
    const bytes = new Uint8Array([0, 255, 42, 1]);
    const digest = sha256Hex(bytes);
    const identity = "a".repeat(64);
    const directory = {engagementId: "project", path: "captures", kind: "directory", size: 0,
      entryIdentity: identity};
    let saved = false;
    const getWorkspaceEntryState = vi.fn().mockImplementation(async (_project: string, path: string) => {
      if (path === "captures") return directory;
      if (path === "captures/sample.bin" && saved) return {engagementId: "project", path,
        kind: "file", size: bytes.length, sha256: digest};
      throw new ApiError("Missing", 404);
    });
    const uploadWorkspaceFile = vi.fn().mockImplementation(async () => {
      saved = true;
      return {engagementId: "project", path: "captures/sample.bin", size: bytes.length,
        sha256: digest, overwritten: false};
    });
    let calls = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `upload-${++calls}`,
        capability: "nebula.capabilities.change", status: "complete", summary: "Pending on browser",
        evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.workspace.upload_from_device", butler_project_id: "project",
          state: "pending_browser_apply", client_action: {kind: "workspace_upload", project_id: "project",
            directory: "captures", expected_directory_identity: identity}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "Choose the file in this browser."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat,
        getWorkspaceEntryState, uploadWorkspaceFile},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Upload a binary file{enter}");
    expect(await screen.findByRole("region", {name: "Upload to project workspace"})).toBeVisible();
    await user.click(screen.getByRole("button", {name: "Cancel"}));
    expect(uploadWorkspaceFile).not.toHaveBeenCalled();
    await user.type(composer, "Upload a binary file{enter}");
    const input = await screen.findByLabelText("Choose project workspace file");
    const file = new File([bytes], "sample.bin", {type: "application/octet-stream"});
    Object.defineProperty(file, "stream", {value: () => new ReadableStream<Uint8Array>({
      start(controller) {controller.enqueue(bytes); controller.close();},
    })});
    fireEvent.change(input, {target: {files: [file]}});
    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledWith("project", "captures/sample.bin",
      file, false, expect.any(AbortSignal), undefined, digest, identity));
    expect(await screen.findByText(/Uploaded \/workspace\/captures\/sample.bin in Core/)).toBeVisible();
    expect(getWorkspaceEntryState).toHaveBeenCalledWith("project", "captures/sample.bin");
  });

  it("lets the requesting browser choose and remove a Notebook index with Core revision readback", async () => {
    const user = userEvent.setup();
    let status = {path: null as string | null, state: "none", detail: null, project_revision: 4};
    const notebookFileIndex = vi.fn(async () => ({...status}));
    const setNotebookFileIndex = vi.fn(async (_project: string, path: string, expected: number) => {
      expect(expected).toBe(status.project_revision);
      status = {path, state: "connected", detail: null, project_revision: status.project_revision + 1};
      return {...status};
    });
    const removeNotebookFileIndex = vi.fn(async (_project: string, expected: number) => {
      expect(expected).toBe(status.project_revision);
      status = {path: null, state: "none", detail: null, project_revision: status.project_revision + 1};
      return {...status};
    });
    const listHostWorkspaceFolders = vi.fn(async () => ({path: "/indexes", parent: "/", directories: [],
      files: [{name: "inventory.db", path: "/indexes/inventory.db"}], truncated: false}));
    let calls = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      const remove = ++calls === 3;
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `index-${calls}`,
        capability: "nebula.capabilities.change", status: "complete", summary: "Pending on browser",
        evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: remove ? "nebula.notebook.remove_file_index" : "nebula.notebook.connect_file_index",
          butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: remove ? "notebook_index_remove" : "notebook_index_connect",
            project_id: "project", expected_project_revision: status.project_revision}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: `index-reply-${calls}`, role: "assistant", content: "The requesting browser owns the host index choice."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, notebookFileIndex,
        setNotebookFileIndex, removeNotebookFileIndex, listHostWorkspaceFolders},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    fireEvent.change(composer, {target: {value: "Connect an index"}});
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    const handoff = await screen.findByRole("region", {name: "Connect Notebook file index"});
    await user.click(within(handoff).getByRole("button", {name: "Cancel"}));
    expect(setNotebookFileIndex).not.toHaveBeenCalled();
    fireEvent.change(composer, {target: {value: "Connect an index"}});
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    await user.click(within(await screen.findByRole("region", {name: "Connect Notebook file index"}))
      .getByRole("button", {name: "Browse index files"}));
    await user.click(await screen.findByRole("button", {name: "inventory.db"}));
    await waitFor(() => expect(setNotebookFileIndex).toHaveBeenCalledWith("project", "/indexes/inventory.db", 4));
    expect(await screen.findByText("Connected the selected host file index in Core. Notebook discovery now uses it.")).toBeVisible();
    expect(JSON.parse(localStorage.getItem("nebula.control-assistant.session.project.action-outcomes") ?? "{}")["index-reply-2"])
      .toContain("Connected the selected host file index in Core");
    fireEvent.change(composer, {target: {value: "Remove the index"}});
    await user.click(screen.getByRole("button", {name: "Send to Butler"}));
    await user.click(await screen.findByRole("button", {name: "Remove index"}));
    await waitFor(() => expect(removeNotebookFileIndex).toHaveBeenCalledWith("project", 5));
    expect(await screen.findByText(/The host index file remains on disk/)).toBeVisible();
    expect(notebookFileIndex).toHaveBeenCalled();
  });

  it("confirms an exact shared Library reindex, rereads Core, and refreshes the Library", async () => {
    const user = userEvent.setup();
    const itemId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const current = {id: itemId, name: "Shared note", revision: 4, status: "ready", artifactId: "artifact"};
    const getLibraryItem = vi.fn().mockResolvedValueOnce(current).mockResolvedValueOnce(current)
      .mockResolvedValueOnce(current).mockResolvedValueOnce({...current, revision: 5});
    const reindexLibraryItemAtRevision = vi.fn().mockResolvedValue({...current, revision: 5});
    const retryResource = vi.fn().mockResolvedValue(undefined);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "library-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.library.reindex", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "library_reindex", project_id: "project", item_id: itemId, expected_revision: 4, name: "Shared note"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I asked this browser to reindex the item."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getLibraryItem, reindexLibraryItemAtRevision},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [], retryResource,
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Reindex the shared note{enter}");
    expect(await screen.findByRole("heading", {name: "Reindex Shared note?"})).toBeVisible();
    expect(reindexLibraryItemAtRevision).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.getByText("Shared note was not reindexed. No change was saved.")).toBeVisible());
    await user.type(composer, "Reindex the shared note{enter}");
    await user.click(await screen.findByRole("button", {name: "Reindex shared item"}));
    await waitFor(() => expect(reindexLibraryItemAtRevision).toHaveBeenCalledWith(itemId, 4));
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("library"));
    expect(await screen.findByText("Reindexed Shared note in Core's shared Library at revision 5.")).toBeVisible();
    expect(getLibraryItem).toHaveBeenCalledTimes(4);
  });

  it("removes a shared Library item only after confirmation and a Core 404 readback", async () => {
    const user = userEvent.setup();
    const itemId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const current = {id: itemId, name: "Shared note", revision: 4, status: "ready"};
    const getLibraryItem = vi.fn().mockResolvedValueOnce(current).mockResolvedValueOnce(current)
      .mockRejectedValueOnce(new ApiError("Not found", 404));
    const deleteLibraryItemAtRevision = vi.fn().mockResolvedValue(undefined);
    const retryResource = vi.fn().mockResolvedValue(undefined);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "library-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.library.remove", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "library_remove", project_id: "project", item_id: itemId, expected_revision: 4, name: "Shared note"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I asked this browser to remove the item."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getLibraryItem, deleteLibraryItemAtRevision},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [], retryResource,
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Remove the shared note{enter}");
    expect(await screen.findByRole("heading", {name: "Remove Shared note?"})).toBeVisible();
    expect(deleteLibraryItemAtRevision).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Remove shared item"}));
    await waitFor(() => expect(deleteLibraryItemAtRevision).toHaveBeenCalledWith(itemId, 4));
    await waitFor(() => expect(retryResource).toHaveBeenCalledWith("library"));
    expect(await screen.findByText("Removed Shared note from Core's shared Library. Its original artifact was retained.")).toBeVisible();
  });

  it("opens private project source input from a saved scoped receipt and records cancellation", async () => {
    const user = userEvent.setup();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, event: (value: ChatStreamEvent) => void) => {
      event({type: "tool_completed", turnId: "turn", toolCallId: "source-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending browser input", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.sources.add", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "source_add", project_id: "project", input_kind: "url"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: "source-message", role: "assistant", content: "Choose source input."}};
    });
    const ingestKnowledgeUrlSource = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, ingestKnowledgeUrlSource},
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    await user.type(screen.getByRole("textbox", {name: "Ask Butler a question"}), "Add a source URL{enter}");
    const input = await screen.findByRole("region", {name: "Add project source"});
    await user.type(within(input).getByRole("textbox", {name: "Source URL"}), "https://private.invalid/?key=PRIVATE_URL");
    await user.click(within(input).getByRole("button", {name: "Cancel"}));
    expect(await screen.findByText("No source was added.")).toBeVisible();
    expect(ingestKnowledgeUrlSource).not.toHaveBeenCalled();
    expect(JSON.stringify(streamChat.mock.calls)).not.toContain("PRIVATE_URL");
    expect(screen.queryByRole("region", {name: "Add project source"})).not.toBeInTheDocument();
  });

  it("keeps shared Library file bytes in the requesting browser and confirms Core's saved item", async () => {
    const user = userEvent.setup();
    const item = {id: "9482d86e-2ddc-436b-90be-30b878f68537", name: "note.txt", revision: 1,
      status: "ready", artifactId: "artifact", metadata: {size: 14}};
    const ingestLibraryItem = vi.fn().mockResolvedValue(item);
    const getLibraryItem = vi.fn().mockResolvedValue(item);
    const listLibraryItems = vi.fn().mockResolvedValue({items: [item]});
    const retryResource = vi.fn().mockResolvedValue(undefined);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "add-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.library.add", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "library_add", project_id: "project"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "Choose a file on the requesting device."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getLibraryItem, listLibraryItems},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [], ingestLibraryItem, retryResource,
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    const file = new File(["synthetic note"], "note.txt", {type: "text/plain"});
    Object.defineProperty(file, "arrayBuffer", {value: async () => new TextEncoder().encode("synthetic note").buffer});
    await user.type(composer, "Add a shared Library file{enter}");
    expect(await screen.findByRole("region", {name: "Add to shared Library"})).toBeVisible();
    expect(ingestLibraryItem).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Choose shared Library file"), {target: {files: [file]}});
    const firstDialog = await screen.findByRole("dialog", {name: "Add note.txt to the shared Library?"});
    await user.click(within(firstDialog).getByRole("button", {name: "Cancel"}));
    expect(ingestLibraryItem).not.toHaveBeenCalled();
    await user.type(composer, "Add a shared Library file{enter}");
    await screen.findByRole("region", {name: "Add to shared Library"});
    fireEvent.change(screen.getByLabelText("Choose shared Library file"), {target: {files: [file]}});
    const dialog = await screen.findByRole("dialog", {name: "Add note.txt to the shared Library?"});
    await user.click(within(dialog).getByRole("button", {name: "Add shared file"}));
    await waitFor(() => expect(ingestLibraryItem).toHaveBeenCalledWith({
      filename: "note.txt", mediaType: "text/plain", contentBase64: btoa("synthetic note"),
    }));
    expect(await screen.findByText("Added note.txt to Core's shared Library. It is available to every project.")).toBeVisible();
    expect(getLibraryItem).toHaveBeenCalledWith(item.id);
    expect(listLibraryItems).toHaveBeenCalled();
    expect(retryResource).toHaveBeenCalledWith("library");
    expect(screen.queryByRole("region", {name: "Add to shared Library"})).not.toBeInTheDocument();
  });

  it("downloads a shared Library artifact only after confirmation and stable Core readback", async () => {
    const user = userEvent.setup();
    const itemId = "9482d86e-2ddc-436b-90be-30b878f68537";
    const current = {id: itemId, name: "Shared note", revision: 4, status: "ready",
      artifactId: "artifact", metadata: {filename: "note.txt", size: 4}};
    const getLibraryItem = vi.fn().mockResolvedValue(current);
    const getArtifactContent = vi.fn().mockResolvedValue(new Blob(["note"]));
    const createObjectURL = vi.fn().mockReturnValue("blob:library-file");
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    Object.defineProperty(URL, "createObjectURL", {configurable: true, value: createObjectURL});
    Object.defineProperty(URL, "revokeObjectURL", {configurable: true, value: vi.fn()});
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "download-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending on browser", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.library.download", butler_project_id: "project", state: "pending_browser_apply",
          client_action: {kind: "library_download", project_id: "project", item_id: itemId, expected_revision: 4, name: "Shared note"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "The browser will confirm the download."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, getLibraryItem, getArtifactContent},
      coreState: "online", engagement: {id: "project", name: "Project"}, providers: [],
      harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    try {
      render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
      await user.click(screen.getByRole("button", {name: "Open Butler"}));
      const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
      await user.type(composer, "Download the shared note{enter}");
      expect(await screen.findByRole("dialog", {name: "Download Shared note?"})).toBeVisible();
      expect(getArtifactContent).not.toHaveBeenCalled();
      await user.click(screen.getByRole("button", {name: "Cancel"}));
      await waitFor(() => expect(screen.getByText("Shared note was not downloaded. No file transfer started.")).toBeVisible());
      await user.type(composer, "Download the shared note{enter}");
      await user.click(await screen.findByRole("button", {name: "Download original"}));
      await waitFor(() => expect(getArtifactContent).toHaveBeenCalledWith("artifact"));
      expect(await screen.findByText("Started a download of Shared note's original file on this device.")).toBeVisible();
      expect(getLibraryItem).toHaveBeenCalledTimes(4);
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      expect(anchorClick).toHaveBeenCalledTimes(1);
    } finally {
      anchorClick.mockRestore();
    }
  });

  it.each([
    {caseName: "an archived project already has the name", projects: [{id: "8c516abd-4d22-4a54-a43a-79923ed66af9", name: "  SAME   NAME ", status: "archived"}], listFails: false, message: "Core already has a project named Same name"},
    {caseName: "Core cannot list projects", projects: [], listFails: true, message: "Core's project list is unavailable"},
  ])("refuses Butler project creation when $caseName", async ({projects, listFails, message}) => {
    const user = userEvent.setup();
    const projectId = "70d5a305-6f30-4270-b27d-2322d7385fbf";
    const createEngagement = vi.fn();
    const listEngagements = listFails ? vi.fn().mockRejectedValue(new Error("offline")) : vi.fn().mockResolvedValue({items: projects});
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "create-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Pending browser creation", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.projects.create", butler_project_id: projectId,
          state: "pending_browser_apply", client_action: {kind: "project_create", name: "Same name", description: "", client_name: "", request_id: "e02b1f22-7a31-4810-b912-16300357494c"}} });
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {role: "assistant", content: "I requested project creation."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue({...savedButler, engagementId: projectId}),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, listEngagements},
      coreState: "online", engagement: {id: projectId, name: "Current project"}, createEngagement,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    fireEvent.change(composer, {target: {value: "Create Same name"}});
    await user.type(composer, "{enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(createEngagement).not.toHaveBeenCalled();
  });

  it("lets the requesting browser choose a linked project folder and leaves Host consent pending", async () => {
    const user = userEvent.setup();
    const sourceProjectId = "70d5a305-6f30-4270-b27d-2322d7385fbf";
    const createdProjectId = "8c516abd-4d22-4a54-a43a-79923ed66af9";
    const hostFolder = "/srv/linked-project";
    const createEngagement = vi.fn().mockResolvedValue({id: createdProjectId, name: "Linked project", workspacePath: hostFolder});
    const listHostWorkspaceFolders = vi.fn().mockResolvedValue({path: hostFolder, parent: "/srv", directories: [], truncated: false});
    const savedLifecycle = {id: createdProjectId, name: "Linked project", status: "draft" as const, revision: 1, workspacePath: hostFolder};
    let resolveLifecycle!: (value: typeof savedLifecycle) => void;
    const getProjectLifecycle = vi.fn().mockImplementation(() => new Promise<typeof savedLifecycle>(resolve => {resolveLifecycle = resolve;}));
    const getAutomationPolicy = vi.fn().mockResolvedValue({hostAccessAcknowledged: false});
    const onNavigate = vi.fn();
    let reply = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: "linked-call", capability: "nebula.capabilities.change",
        status: "complete", summary: "Choose a host folder", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.projects.create_linked", butler_project_id: sourceProjectId,
          state: "pending_browser_apply", client_action: {kind: "project_create_linked", name: "Linked project",
            description: "", client_name: "", request_id: "e02b1f22-7a31-4810-b912-16300357494c"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: `linked-reply-${++reply}`, role: "assistant", content: "Choose a folder on the Nebula host."}};
    });
    const sourceWorkspace = {
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue({...savedButler, engagementId: sourceProjectId}),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, listEngagements: vi.fn().mockResolvedValue({items: []}),
        listHostWorkspaceFolders, getProjectLifecycle, getAutomationPolicy},
      coreState: "online", engagement: {id: sourceProjectId, name: "Source project"}, createEngagement,
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>;
    vi.mocked(useWorkspace).mockReturnValue(sourceWorkspace);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Create a linked project{enter}");
    const handoff = await screen.findByRole("region", {name: "Choose linked project folder"});
    expect(createEngagement).not.toHaveBeenCalled();
    await user.click(within(handoff).getByRole("button", {name: "Cancel"}));
    expect(createEngagement).not.toHaveBeenCalled();
    expect(JSON.parse(localStorage.getItem(`nebula.control-assistant.session.${sourceProjectId}.action-outcomes`) ?? "{}")["linked-reply-1"])
      .toContain("No project was created");
    await user.type(composer, "Create a linked project{enter}");
    await user.click(within(await screen.findByRole("region", {name: "Choose linked project folder"})).getByRole("button", {name: "Browse folders"}));
    const picker = await screen.findByRole("dialog", {name: "Choose project folder"});
    await user.click(within(picker).getByRole("button", {name: "Select folder"}));
    await waitFor(() => expect(createEngagement).toHaveBeenCalledWith(expect.objectContaining({
      name: "Linked project", workspacePath: hostFolder, hostAccessAcknowledged: false,
      requestId: "e02b1f22-7a31-4810-b912-16300357494c",
    }), {select: false}));
    await waitFor(() => expect(getProjectLifecycle).toHaveBeenCalledWith(createdProjectId));
    expect(onNavigate).not.toHaveBeenCalled();
    await act(async () => {resolveLifecycle(savedLifecycle);});
    expect(getAutomationPolicy).toHaveBeenCalledWith(createdProjectId);
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith(`/projects/${createdProjectId}/workbench?view=chat`));
    expect(JSON.parse(localStorage.getItem(`nebula.control-assistant.session.${sourceProjectId}.action-outcomes`) ?? "{}")["linked-reply-2"])
      .toContain("Created Linked project with host folder");
  }, 20_000);

  it("confirms an existing project relink and waits for Core path read-back", async () => {
    const user = userEvent.setup();
    const projectId = "70d5a305-6f30-4270-b27d-2322d7385fbf";
    const current = {id: projectId, name: "Current project", status: "active" as const,
      revision: 4, workspacePath: "/srv/old"};
    const saved = {...current, revision: 5, workspacePath: "/srv/new"};
    const relinkProjectWorkspace = vi.fn().mockRejectedValue(new Error("response lost after save"));
    const getProjectLifecycle = vi.fn().mockImplementation(async () => relinkProjectWorkspace.mock.calls.length ? saved : current);
    const refreshProjectLifecycle = vi.fn().mockResolvedValue(saved);
    const listHostWorkspaceFolders = vi.fn().mockResolvedValue({path: "/srv/new", parent: "/srv", directories: [], truncated: false});
    const onNavigate = vi.fn();
    let reply = 0;
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({type: "tool_completed", turnId: "turn", toolCallId: `relink-${++reply}`, capability: "nebula.capabilities.change",
        status: "complete", summary: "Choose a host folder", evidenceIds: [], artifacts: [], step: 0,
        receipt: {butler_operation: "nebula.projects.relink", butler_project_id: projectId,
          state: "pending_browser_apply", client_action: {kind: "project_relink", project_id: projectId,
            expected_revision: 4, name: "Current project"}}});
      return {sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: {id: `relink-reply-${reply}`, role: "assistant", content: "Choose a host folder."}};
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: {getOrCreateControlAssistantSession: vi.fn().mockResolvedValue({...savedButler, engagementId: projectId}),
        getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat,
        getProjectLifecycle, relinkProjectWorkspace, listHostWorkspaceFolders},
      refreshProjectLifecycle,
      coreState: "online", engagement: {id: projectId, name: "Current project"},
      providers: [], harnesses: [{id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model"}],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", {name: "Open Butler"}));
    const composer = screen.getByRole("textbox", {name: "Ask Butler a question"});
    await user.type(composer, "Relink this project{enter}");
    const handoff = await screen.findByRole("region", {name: "Relink project folder"});
    await user.click(within(handoff).getByRole("button", {name: "Cancel"}));
    expect(relinkProjectWorkspace).not.toHaveBeenCalled();
    await user.type(composer, "Relink this project{enter}");
    await user.click(within(await screen.findByRole("region", {name: "Relink project folder"})).getByRole("button", {name: "Browse folders"}));
    await user.click(within(await screen.findByRole("dialog", {name: "Choose project folder"})).getByRole("button", {name: "Select folder"}));
    const confirmation = await screen.findByRole("dialog", {name: "Relink Current project?"});
    expect(confirmation).toHaveTextContent("/srv/old");
    expect(confirmation).toHaveTextContent("/srv/new");
    expect(relinkProjectWorkspace).not.toHaveBeenCalled();
    await user.click(within(confirmation).getByRole("button", {name: "Relink project"}));
    await waitFor(() => expect(relinkProjectWorkspace).toHaveBeenCalledWith(projectId, "/srv/new", 4));
    expect(relinkProjectWorkspace).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(onNavigate).toHaveBeenCalledWith(`/projects/${projectId}/workbench?view=workspace`));
    expect(refreshProjectLifecycle).toHaveBeenCalledWith(projectId);
    expect(JSON.parse(localStorage.getItem(`nebula.control-assistant.session.${projectId}.action-outcomes`) ?? "{}")["relink-reply-2"])
      .toContain("Relinked Current project in Core");
    expect(localStorage.getItem(`nebula.control-assistant.session.${projectId}.action-outcomes`))
      .not.toContain("/srv/new");
  }, 20_000);

  it("saves an all-destinations policy from a model receipt and refreshes Project Policy", async () => {
    const user = userEvent.setup();
    const current = { revision: 2, allow_all_targets: false, bypass_permissions: false, local_only: true,
      allowed_cidrs: [], allowed_domains: ["example.test"], allowed_urls: [], allowed_ports: [443],
      prohibited_actions: [], grants: [], max_concurrency: 1 };
    const saved = { ...current, revision: 3, allow_all_targets: true };
    const request = vi.fn().mockResolvedValueOnce(current).mockResolvedValueOnce(saved).mockResolvedValueOnce(saved);
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "scope-call", capability: "nebula.settings.set_project_scope",
        status: "complete", summary: "Action requested", evidenceIds: [], artifacts: [], step: 0,
        receipt: { state: "pending_browser_apply", client_action: { kind: "project_scope", changes: { mode: "all_destinations" } } } });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { role: "assistant", content: "Applying the scope." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, request },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onSavedSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} onSavedSetting={onSavedSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "allow all URLs and network targets{enter}");
    await waitFor(() => expect(onSavedSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.network-scope" }), expect.stringContaining("All destinations")));
    expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({ allow_all_targets: true, bypass_permissions: false, local_only: true, expected_revision: 2 });
    expect(screen.queryByRole("button", { name: /Confirm|Allow all/ })).not.toBeInTheDocument();
  });

  it("starts the Core headless browser and reports its observed session", async () => {
    const user = userEvent.setup();
    const currentScope = { revision: 2, allow_all_targets: false, bypass_permissions: false, local_only: true };
    const savedScope = { ...currentScope, revision: 3, allow_all_targets: true };
    const request = vi.fn().mockResolvedValueOnce(currentScope).mockResolvedValueOnce(savedScope).mockResolvedValueOnce(savedScope);
    const startHeadlessSecuritySession = vi.fn().mockResolvedValue({ session_id: "headless", state: "active" });
    const getHeadlessSecuritySession = vi.fn().mockResolvedValue({ session_id: "headless", state: "active" });
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "headless-call", capability: "nebula.settings.headless_session",
        status: "complete", summary: "Action requested", evidenceIds: [], artifacts: [], step: 0,
        receipt: { state: "pending_browser_apply", client_action: { kind: "headless_session", action: "start" } } });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { role: "assistant", content: "Starting the browser." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat, request, startHeadlessSecuritySession, getHeadlessSecuritySession },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "set project policy to allow all URLs and network targets, then start the headless browser session{enter}");
    await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(startHeadlessSecuritySession).toHaveBeenCalledWith("project"));
    expect(JSON.parse(request.mock.calls[1][1].body)).toMatchObject({ allow_all_targets: true, bypass_permissions: false });
    await waitFor(() => expect(screen.getByText(/headless security browser: active/)).toBeInTheDocument());
    expect(getHeadlessSecuritySession).toHaveBeenCalledWith("project");
  });

  it("hides, restores, and closes without discarding the draft", async () => {
    const user = userEvent.setup();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "Help me choose a theme");
    await user.click(screen.getByRole("button", { name: "Hide Butler" }));
    await user.click(screen.getByRole("button", { name: "Show Butler" }));
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveValue("Help me choose a theme");
    await user.click(screen.getByRole("button", { name: "Close Butler" }));
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    expect(screen.getByRole("textbox", { name: "Ask Butler a question" })).toHaveValue("Help me choose a theme");
  });

  it("opens a named setting from Enter through the settings lens callback", async () => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "open MCP servers{enter}");
    expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.mcp" }));
    expect(screen.getByRole("button", { name: "Show Butler" })).toBeInTheDocument();
  });

  it("opens All projects immediately from 'show me my projects', without a model or selected project", async () => {
    const user = userEvent.setup();
    const onNavigate = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "show me my projects{enter}");
    expect(onNavigate).toHaveBeenCalledExactlyOnceWith("/projects");
    expect(screen.getByRole("button", { name: "Show Butler" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show Butler" }));
    expect(screen.getByText("Opened All projects.")).toBeInTheDocument();
  });

  it("applies a model-selected page action only from its scoped tool receipt", async () => {
    const user = userEvent.setup();
    const streamChat = vi.fn().mockImplementation(async (_body: unknown, onEvent: (event: ChatStreamEvent) => void) => {
      onEvent({ type: "tool_completed", turnId: "turn", toolCallId: "nav-call", capability: "nebula.navigate.open",
        status: "complete", summary: "Navigation requested", evidenceIds: [], artifacts: [], step: 0,
        receipt: { state: "pending_browser_apply", client_action: { kind: "navigate", destination_id: "projects" } } });
      return { sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
        message: { role: "assistant", content: "Opening the Projects list." } };
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onNavigate = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={onNavigate} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "locate the place with everything I've built{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(onNavigate).toHaveBeenCalledExactlyOnceWith("/projects"));
  });

  it("keeps the catalog available from a navigation prompt without a model", async () => {
    const user = userEvent.setup();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "open pineapple moon");
    const send = screen.getByRole("button", { name: "Send to Butler" });
    expect(send).toBeEnabled();
    await user.click(send);
    expect(screen.getByText("I couldn't identify a Nebula destination. Browse the places and settings below.")).toBeInTheDocument();
  });

  it("sends once on Enter, keeps Shift+Enter as a newline, and ignores composition", async () => {
    const user = userEvent.setup();
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { role: "assistant", content: "Done" },
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "First{shift>}{enter}{/shift}second");
    expect(composer).toHaveValue("First\nsecond");
    fireEvent.keyDown(composer, { key: "Enter", isComposing: true });
    expect(streamChat).not.toHaveBeenCalled();
    await user.type(composer, "{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    expect(streamChat.mock.calls[0][0]).toMatchObject({ messages: [{ content: "First\nsecond" }] });
  });

  it("answers a Docker host-file question and opens a cited setting as a lens", async () => {
    const user = userEvent.setup();
    const onOpenSetting = vi.fn();
    const streamChat = vi.fn().mockResolvedValue({
      sessionId: "control", backend: "harness", harnessProfileId: "local", model: "model",
      message: { role: "assistant", content: "Docker can edit the linked project workspace. [Open Project Policy](/settings#engagement-policy-settings) to review Host mode." },
    });
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), streamChat },
      engagement: { id: "project", name: "Project" }, providers: [],
      harnesses: [{ id: "local", name: "Local", enabled: true, healthy: true, localOnly: true,
        permitsSensitiveData: true, models: ["model"], modelOptions: [], defaultModel: "model" }],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "Why can't my assistant edit a host file in Docker mode?{enter}");
    await waitFor(() => expect(streamChat).toHaveBeenCalledTimes(1));
    expect(streamChat.mock.calls[0][0]).toMatchObject({ controlAssistant: true });
    expect(onOpenSetting).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("link", { name: "Open Project Policy" }));
    expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.network-scope" }));
    expect(screen.getByRole("button", { name: "Show Butler" })).toBeInTheDocument();
  });

  it("opens Project Policy, saves Host acknowledgment, preserves fields, and reads Core back", async () => {
    const user = userEvent.setup();
    const original = {
      id: "policy", engagementId: "project", executionMode: "docker", hostAccessAcknowledged: false,
      approvalPolicy: "always", networkEnabled: true, runnerProfileId: "runner", vpnProfileId: "vpn",
      maxTimeoutMs: 120000, revision: 3,
    } as const;
    const saved = { ...original, executionMode: "host", hostAccessAcknowledged: true, revision: 4 } as const;
    const getAutomationPolicy = vi.fn().mockResolvedValueOnce(original).mockResolvedValueOnce(saved);
    const updateAutomationPolicy = vi.fn().mockResolvedValue(saved);
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null), getAutomationPolicy, updateAutomationPolicy },
      engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    const onOpenSetting = vi.fn();
    const onCloseSetting = vi.fn();
    const onSavedSetting = vi.fn();
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={onOpenSetting} onCloseSetting={onCloseSetting} onSavedSetting={onSavedSetting} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "open project policy and change from dockermode to host mode{enter}");
    await waitFor(() => expect(onOpenSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.network-scope" })));
    expect(await screen.findByRole("heading", { name: "Switch Project to Host mode?" })).toBeInTheDocument();
    expect(updateAutomationPolicy).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Switch to Host mode" }));
    await waitFor(() => expect(updateAutomationPolicy).toHaveBeenCalledWith("project", {
      executionMode: "host", hostAccessAcknowledged: true, approvalPolicy: "always",
      networkEnabled: true, runnerProfileId: "runner", vpnProfileId: "vpn",
      maxTimeoutMs: 120000, expectedRevision: 3,
    }));
    await waitFor(() => expect(onSavedSetting).toHaveBeenCalledWith(expect.objectContaining({ id: "settings.network-scope" }), "Project saved in Host mode for new sessions.", "host"));
    await waitFor(() => expect(onCloseSetting).toHaveBeenCalled(), { timeout: 4000 });
    expect(getAutomationPolicy).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/Project is now in Host mode for new sessions/)).toBeInTheDocument();
  });

  it("leaves Core policy untouched when the operator cancels Host access", async () => {
    const user = userEvent.setup();
    const updateAutomationPolicy = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null),
        getAutomationPolicy: vi.fn().mockResolvedValue({ executionMode: "docker", revision: 3 }), updateAutomationPolicy },
      engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} onCloseSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    await user.type(screen.getByRole("textbox", { name: "Ask Butler a question" }), "open project policy and change from dockermode to host mode{enter}");
    expect(await screen.findByRole("heading", { name: "Switch Project to Host mode?" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(updateAutomationPolicy).not.toHaveBeenCalled();
    expect(await screen.findByText("Project remains in Docker mode. No change was saved.")).toBeInTheDocument();
  });

  it("does not change mode when the requested source mode differs from Core", async () => {
    const user = userEvent.setup();
    const updateAutomationPolicy = vi.fn();
    vi.mocked(useWorkspace).mockReturnValue({
      api: { getOrCreateControlAssistantSession: vi.fn().mockResolvedValue(savedButler), getControlAssistantSession: vi.fn().mockResolvedValue(null),
        getAutomationPolicy: vi.fn().mockResolvedValue({ executionMode: "host" }), updateAutomationPolicy },
      engagement: { id: "project", name: "Project" }, providers: [], harnesses: [],
    } as unknown as ReturnType<typeof useWorkspace>);
    render(<DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()} onCloseSetting={vi.fn()} /></ThemeProvider></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Open Butler" }));
    const composer = screen.getByRole("textbox", { name: "Ask Butler a question" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "open project policy and change from dockermode to host mode{enter}");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("already in Host mode"));
    expect(updateAutomationPolicy).not.toHaveBeenCalled();
    expect(composer).toHaveValue("open project policy and change from dockermode to host mode");
  });
});
