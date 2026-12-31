import { useLayoutEffect, useState } from "react";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { useButlerPanelBridge } from "../state/ButlerPanelBridge";
import { ThemeProvider } from "../state/ThemeContext";
import { useWorkspace } from "../state/WorkspaceContext";
import { DialogProvider } from "./DialogSystem";
import { NebulaControlAssistant } from "./NebulaControlAssistant";

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: vi.fn() }));

/** A Core that, as the real one does, refuses a save made at an older revision. */
function fakeCore() {
  const core = {
    revision: 3,
    settings: { backend: "harness", profileId: "codex", model: "gpt", harnessReasoningEffort: "low",
      harnessCyberAccessProgram: "automatic", allowSubagents: false } as Record<string, unknown>,
    pending: undefined as Record<string, unknown> | undefined,
    movesDuringSave: 0,
    refuse: undefined as ApiError | undefined,
  };
  const read = async (sessionId: string) => ({ sessionId, revision: core.revision, settings: core.settings, pendingRuntimeSwitch: core.pending });
  const update = vi.fn(async (sessionId: string, revision: number, patch: Record<string, unknown>) => {
    if (core.refuse) throw core.refuse;
    if (core.movesDuringSave > 0) { core.movesDuringSave -= 1; core.revision += 1; }
    if (revision !== core.revision) throw new ApiError("conversation changed; read its Assistant settings and try again", 422, undefined, { error: { code: "chat_settings_revision_changed" } });
    core.revision += 1;
    core.settings = { ...core.settings, ...patch };
    return read(sessionId);
  });
  const session = { id: "control", engagementId: "project", backend: "harness", harnessProfileId: "codex", model: "gpt", isControlAssistant: true };
  const api = {
    getControlAssistantSession: vi.fn(async (projectId: string) => ({ ...session, engagementId: projectId })),
    getChatAssistantConfig: vi.fn(read),
    updateChatAssistantConfig: update,
    listChatMessages: vi.fn().mockResolvedValue([]),
  };
  return { core, api, update };
}

const harness = (id: string, name: string, model: string) => ({ id, name, kind: "codex_app_server", enabled: true, healthy: true, localOnly: true,
  permitsSensitiveData: true, models: [model], defaultModel: model, modelOptions: [{ model, serviceTiers: [], cyberAccessPrograms: ["standard", "daybreakBlue"],
    reasoningEfforts: ["low", "high", "max"].map((effort) => ({ id: effort, label: effort, description: "" })) }] });

/** Butler mode: its Settings section lends the panel a host, and takes it back on another section. */
function ButlerPage() {
  const bridge = useButlerPanelBridge();
  const [section, setSection] = useState("settings");
  const [host, setHost] = useState<HTMLElement | null>(null);
  const embed = bridge?.embed;
  useLayoutEffect(() => { embed?.(section === "settings" && host ? { host, view: "more" } : undefined); }, [embed, section, host]);
  return <><button type="button" onClick={() => setSection("board")}>Board</button><button type="button" onClick={() => setSection("settings")}>Settings</button>
    {section === "settings" && <div ref={setHost} />}</>;
}

function open(api: unknown, engagementId = "project", workspace: Record<string, unknown> = {}) {
  vi.mocked(useWorkspace).mockReturnValue({ api, engagement: { id: engagementId, name: engagementId }, providers: [],
    harnesses: [harness("codex", "Codex", "gpt"), harness("claude", "Claude", "opus")], ...workspace } as unknown as ReturnType<typeof useWorkspace>);
  return <DialogProvider><ThemeProvider><NebulaControlAssistant onNavigate={vi.fn()} onOpenSetting={vi.fn()}><ButlerPage /></NebulaControlAssistant></ThemeProvider></DialogProvider>;
}
const settings = () => within(screen.getByRole("region", { name: "Butler settings" }));
const effort = () => settings().getByRole("combobox", { name: "Butler effort" });

describe("settings on Butler's page", () => {
  beforeEach(() => localStorage.clear());

  it("saves after Butler's own turns moved the chat's revision", async () => {
    const user = userEvent.setup();
    const { core, api } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    core.revision = 9; // Butler answered a check while the page was open.
    await user.selectOptions(effort(), "max");
    await user.click(settings().getByRole("button", { name: "Save" }));
    expect(await settings().findByText(/^Saved\./)).toBeVisible();
    expect(core.settings.harnessReasoningEffort).toBe("max");
    expect(effort()).toHaveValue("max");
  });

  it("keeps a refused change editable, says why, and saves it on retry", async () => {
    const user = userEvent.setup();
    const { core, api } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    core.refuse = new ApiError("Core is restarting", 503);
    await user.selectOptions(effort(), "max");
    await user.click(settings().getByRole("button", { name: "Save" }));
    expect(await settings().findByRole("alert")).toHaveTextContent("Core is restarting");
    expect(effort()).toHaveValue("max");
    core.refuse = undefined;
    await user.click(settings().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(core.settings.harnessReasoningEffort).toBe("max"));
    expect(settings().queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reads Core again when the operator returns to Settings", async () => {
    const user = userEvent.setup();
    const { core, api } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    await user.click(screen.getByRole("button", { name: "Board" }));
    core.settings = { ...core.settings, harnessReasoningEffort: "high" }; // Saved in full Assistant settings.
    core.revision += 1;
    await user.click(screen.getByRole("button", { name: "Settings" }));
    await waitFor(() => expect(effort()).toHaveValue("high"));
  });

  it("sends only what changed, so newer choices saved elsewhere stay", async () => {
    const user = userEvent.setup();
    const { core, api, update } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    core.settings = { ...core.settings, harnessCyberAccessProgram: "daybreakBlue" };
    core.revision += 1;
    await user.selectOptions(effort(), "max");
    await user.click(settings().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(update).toHaveBeenCalledWith("control", 4, { harnessReasoningEffort: "max" }));
    await waitFor(() => expect(settings().getByRole("combobox", { name: "Butler cyber access" })).toHaveValue("daybreakBlue"));
  });

  it("shows the settings of a project picked while Settings is open", async () => {
    const { api } = fakeCore();
    const view = render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    view.rerender(open(api, "other"));
    await waitFor(() => expect(api.getControlAssistantSession).toHaveBeenLastCalledWith("other"));
    await act(async () => { await Promise.resolve(); });
    expect(effort()).toBeInTheDocument();
  });

  it("says a model waits for Butler's current work instead of showing the old model as saved", async () => {
    const user = userEvent.setup();
    const { core, api, update } = fakeCore();
    update.mockImplementation(async (sessionId) => {
      core.revision += 1;
      core.pending = { status: "waiting_for_idle", reason: "Waiting for the current response.", model: "opus", backend: "harness", profileId: "claude" };
      return api.getChatAssistantConfig(sessionId);
    });
    render(open(api));
    const model = () => settings().getByRole("combobox", { name: "Butler model" });
    await waitFor(() => expect(effort()).toHaveValue("low"));
    await user.selectOptions(model(), "Claude · opus");
    await user.click(settings().getByRole("button", { name: "Save" }));
    expect(await settings().findByText(/opus.*after.*current work/i)).toBeVisible();
    expect(settings().queryByText(/^Saved\. Applies to Butler’s next message/)).not.toBeInTheDocument();
  });

  it("saves when Butler moves the revision between the read and the write", async () => {
    const user = userEvent.setup();
    const { core, api, update } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    core.movesDuringSave = 1;
    await user.selectOptions(effort(), "max");
    await user.click(settings().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(core.settings.harnessReasoningEffort).toBe("max"));
    expect(update).toHaveBeenCalledTimes(2);
  });

  it("asks for a review instead of applying an edit to a model chosen elsewhere", async () => {
    const user = userEvent.setup();
    const { core, api, update } = fakeCore();
    render(open(api));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    core.settings = { ...core.settings, profileId: "claude", model: "opus", harnessReasoningEffort: "high" };
    core.revision += 1;
    await user.selectOptions(effort(), "max");
    await user.click(settings().getByRole("button", { name: "Save" }));
    expect(await settings().findByRole("alert")).toHaveTextContent("Butler's model was changed to opus elsewhere.");
    expect(effort()).toHaveValue("high");
    expect(update).not.toHaveBeenCalled();
  });

  it("offers Retry when the settings could not be loaded", async () => {
    const user = userEvent.setup();
    const { api } = fakeCore();
    api.getChatAssistantConfig.mockRejectedValue(new ApiError("Core could not read this chat", 500));
    render(open(api));
    expect(await settings().findByRole("alert")).toHaveTextContent("Core could not read this chat");
    expect(settings().getByRole("button", { name: "Save" })).toBeDisabled();
    api.getChatAssistantConfig.mockImplementation(async (sessionId: string) => ({ sessionId, revision: 3, pendingRuntimeSwitch: undefined,
      settings: { backend: "harness", profileId: "codex", model: "gpt", harnessReasoningEffort: "low" } }));
    await user.click(settings().getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    expect(effort()).toBeEnabled();
  });

  it("verifies a provider model and confirms compaction before switching to it", async () => {
    const user = userEvent.setup();
    const { core, api, update } = fakeCore();
    const reverifyProvider = vi.fn().mockResolvedValue(undefined);
    const preflightChatRuntimeSwitch = vi.fn().mockResolvedValue({ compatible: true, requiresCompactionConfirmation: true, confirmationToken: "token",
      targetInputTokens: 1000, estimatedActiveInputTokens: 5000 });
    render(open({ ...api, preflightChatRuntimeSwitch }, "project", { reverifyProvider,
      providers: [{ id: "local", name: "Local", enabled: true, healthy: true, local: true, permitsSensitiveData: true, models: ["small"], defaultModel: "small" }] }));
    await waitFor(() => expect(effort()).toHaveValue("low"));
    await user.selectOptions(settings().getByRole("combobox", { name: "Butler model" }), "Local · small");
    await user.click(settings().getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Switch and compact" }));
    await waitFor(() => expect(core.settings.model).toBe("small"));
    expect(reverifyProvider).toHaveBeenCalledWith("local", "small");
    expect(update).toHaveBeenCalledWith("control", 3, expect.objectContaining({ backend: "provider", profileId: "local", model: "small" }), { confirmationToken: "token" });
  });
});
