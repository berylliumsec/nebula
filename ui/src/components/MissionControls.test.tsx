import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DialogProvider } from "./DialogSystem";
import { localDateTimeInputValue, NewMissionButton } from "./MissionControls";

const startMission = vi.fn().mockResolvedValue({ id: "run-1" });
const reverifyProvider = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const harness = {
  id: "harness-1",
  name: "Codex",
  kind: "codex_app_server",
  enabled: true,
  healthy: true,
  models: ["gpt-5.6-sol"],
  modelOptions: [{
    model: "gpt-5.6-sol",
    reasoningEfforts: [{ id: "high", label: "High", description: "Deeper review" }],
    defaultReasoningEffort: "high",
    serviceTiers: [{ id: "priority", label: "Priority", description: "Faster execution" }],
    defaultServiceTier: "priority",
  }],
  localOnly: true,
  permitsSensitiveData: true,
  nativeCapabilities: { workspaceAccess: "write", shell: true },
};
const api = {
  listHarnesses: vi.fn().mockResolvedValue([harness]),
  listMcpServers: vi.fn().mockResolvedValue([]),
  listHarnessSessions: vi.fn().mockResolvedValue([]),
  getAutomationRuntime: vi.fn().mockResolvedValue({ configured: true, ready: true, detail: "Pinned automation runtime ready" }),
  setHarnessToolResultSharing: vi.fn(),
};

let engagementId = "engagement-1";
let providers: Array<Record<string, unknown>> = [];

vi.mock("../state/WorkspaceContext", () => ({
  useWorkspaceMissions: () => ({ run: undefined }),
  useWorkspace: () => ({
    api,
    coreState: "online",
    engagement: { id: engagementId },
    previewMode: false,
    providers,
    reverifyProvider,
    startMission,
  }),
}));

const mcpServer = {
  id: "mcp-1",
  name: "Recon tools",
  transport: "stdio",
  arguments: [],
  authMode: "none",
  enabled: true,
  required: false,
  trustedStdio: true,
  defaultApproval: "risk_based",
  toolOverrides: {},
  tools: [],
};

async function openDialog(user: ReturnType<typeof userEvent.setup>) {
  const view = render(<DialogProvider><NewMissionButton /></DialogProvider>);
  const trigger = await screen.findByRole("button", { name: "Automate task" });
  await waitFor(() => expect(trigger).toBeEnabled());
  await user.click(trigger);
  return { ...view, dialog: within(screen.getByRole("dialog")) };
}

describe("NewMissionButton", () => {
  afterEach(() => {
    engagementId = "engagement-1";
    providers = [];
    startMission.mockClear();
    api.listMcpServers.mockResolvedValue([]);
  });

  it("keeps the dialog open while a mission is starting so a failure stays visible", async () => {
    const user = userEvent.setup();
    let rejectStart: (error: Error) => void = () => undefined;
    startMission.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectStart = reject; }));
    const { dialog } = await openDialog(user);
    await user.type(screen.getByLabelText("Mission name"), "Perimeter review");
    await user.type(screen.getByLabelText("Objective"), "Review the bounded project");
    await waitFor(() => expect(screen.getByLabelText("Model")).toHaveValue("gpt-5.6-sol"));
    await waitFor(() => expect(dialog.getByRole("button", { name: "Automate task" })).toBeEnabled());
    await user.click(dialog.getByRole("button", { name: "Automate task" }));
    await waitFor(() => expect(startMission).toHaveBeenCalled());

    expect(dialog.getByRole("button", { name: "Close automation dialog" })).toBeDisabled();
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await act(async () => { rejectStart(new Error("Core refused the mission.")); });
    expect(await dialog.findByText("Core refused the mission.")).toBeVisible();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("asks for one task at a time unless the supervisor may create child tasks", async () => {
    const user = userEvent.setup();
    await openDialog(user);
    await user.click(screen.getByText("Advanced"));
    await waitFor(() => expect(screen.getByText("Ready")).toBeInTheDocument());
    expect(screen.getByLabelText("Maximum concurrency")).toHaveValue(1);
    await user.click(screen.getByRole("checkbox", { name: /Let the supervisor create child tasks/ }));
    expect(screen.getByLabelText("Maximum concurrency")).toHaveValue(2);
  });

  it("keeps typed execution limits when an MCP server is ticked", async () => {
    const user = userEvent.setup();
    api.listMcpServers.mockResolvedValueOnce([mcpServer]);
    await openDialog(user);
    await user.click(screen.getByText("Advanced"));
    await waitFor(() => expect(screen.getByText("Ready")).toBeInTheDocument());
    const limit = screen.getByLabelText("Maximum execution calls");
    const concurrency = screen.getByLabelText("Maximum concurrency");
    await user.type(limit, "5");
    await user.clear(concurrency);
    await user.type(concurrency, "2");
    expect(limit).toHaveValue(5);
    expect(concurrency).toHaveValue(2);

    await user.click(screen.getByRole("checkbox", { name: /Recon tools/ }));
    expect(screen.getByRole("checkbox", { name: /Recon tools/ })).toBeChecked();
    expect(limit).toHaveValue(5);
    expect(concurrency).toHaveValue(2);
  });

  it("offers shared MCP servers and only this project's Notebook grant", async () => {
    api.listMcpServers.mockResolvedValue([
      mcpServer,
      {...mcpServer, id: "notebook-1", name: "Notebook", projectId: "engagement-1", transport: "builtin", tools: [{}]},
      {...mcpServer, id: "notebook-2", name: "Notebook", projectId: "engagement-2", transport: "builtin", tools: [{}, {}]},
    ]);
    const user = userEvent.setup();
    const {rerender} = await openDialog(user);
    await user.click(screen.getByText("Advanced"));
    expect(await screen.findByRole("checkbox", {name: /Recon tools/})).toBeVisible();
    expect(screen.getAllByRole("checkbox", {name: /Notebook/})).toHaveLength(1);
    expect(screen.getByText(/builtin · 1 discovered tools/)).toBeVisible();

    engagementId = "engagement-2";
    rerender(<DialogProvider><NewMissionButton /></DialogProvider>);
    expect(await screen.findByText(/builtin · 2 discovered tools/)).toBeVisible();
    expect(screen.queryByText(/builtin · 1 discovered tools/)).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", {name: /Recon tools/})).toBeVisible();
  });

  it("re-checks the automation runtime for the project selected while the dialog is open", async () => {
    const user = userEvent.setup();
    api.getAutomationRuntime.mockClear();
    const { rerender } = await openDialog(user);
    await waitFor(() => expect(api.getAutomationRuntime).toHaveBeenCalledWith(undefined, "engagement-1"));

    engagementId = "engagement-2";
    rerender(<DialogProvider><NewMissionButton /></DialogProvider>);
    await waitFor(() => expect(api.getAutomationRuntime).toHaveBeenCalledWith(undefined, "engagement-2"));
  });

  it("builds the earliest start time from the operator's local clock", async () => {
    vi.stubEnv("TZ", "Etc/GMT+5");
    const clock = vi.spyOn(Date, "now").mockReturnValue(new Date("2026-06-15T13:05:00Z").getTime());
    try {
      expect(new Date(2026, 5, 15, 8, 5).getTimezoneOffset()).toBe(300);
      expect(localDateTimeInputValue(new Date(2026, 5, 15, 8, 5))).toBe("2026-06-15T08:05");
      const user = userEvent.setup();
      await openDialog(user);
      await user.click(screen.getByText("Advanced"));
      const min = screen.getByLabelText("Start time").getAttribute("min");
      expect(min).toBe("2026-06-15T08:06");
    } finally {
      clock.mockRestore();
      vi.unstubAllEnvs();
    }
  });

  it("submits frozen harness options, durable stages, and a recurring schedule", async () => {
    const user = userEvent.setup();
    const scheduledLocal = "2099-08-24T09:30";
    startMission.mockClear();
    render(<DialogProvider><NewMissionButton /></DialogProvider>);
    const trigger = await screen.findByRole("button", { name: "Automate task" });
    await waitFor(() => expect(trigger).toBeEnabled());
    await user.click(trigger);
    await user.type(screen.getByLabelText("Mission name"), "Weekly security review");
    await user.type(screen.getByLabelText("Objective"), "Review the bounded project");
    await user.click(screen.getByText("Advanced"));
    expect(screen.getByText("Supervised security automation")).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.getByText("Bash and process I/O use the project’s selected execution mode.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("Model")).toHaveValue("gpt-5.6-sol"));
    expect(screen.getByLabelText("Mission harness effort")).toHaveValue("high");
    expect(screen.getByLabelText("Mission harness speed")).toHaveValue("priority");
    expect(screen.getByLabelText("Duration (minutes)")).toHaveValue(null);
    expect(screen.getByLabelText("Token limit")).toHaveValue(null);
    expect(screen.getByLabelText("Cost limit (USD)")).toHaveValue(null);
    expect(screen.getByLabelText("Maximum execution calls")).toHaveValue(null);
    await user.click(screen.getByRole("button", { name: "Add stage" }));
    const stageObjectives = screen.getAllByLabelText("Objective");
    await user.type(stageObjectives[1], "Verify the strongest observation");
    fireEvent.change(screen.getByLabelText("Start time"), { target: { value: scheduledLocal } });
    await user.selectOptions(screen.getByLabelText("Repeat"), "86400");
    const dialog = within(screen.getByRole("dialog"));
    await waitFor(() => expect(dialog.getByRole("button", { name: "Automate task" })).toBeEnabled());
    await user.click(dialog.getByRole("button", { name: "Automate task" }));
    await waitFor(() => expect(startMission).toHaveBeenCalled());
    const submitted = startMission.mock.calls[0][0] as Record<string, unknown>;
    expect(submitted).not.toHaveProperty("maxDurationSeconds");
    expect(submitted).not.toHaveProperty("maxTokens");
    expect(submitted).not.toHaveProperty("maxCostUsd");
    expect(submitted).not.toHaveProperty("maxToolCalls");
    expect(startMission).toHaveBeenCalledWith(expect.objectContaining({
      backend: "harness",
      harnessProfileId: "harness-1",
      model: "gpt-5.6-sol",
      harnessReasoningEffort: "high",
      harnessServiceTier: "priority",
      stages: [{ title: "Stage 1", objective: "Verify the strongest observation" }],
      scheduledFor: new Date(`${scheduledLocal}:00`).toISOString(),
      repeatIntervalSeconds: 86_400,
    }));
  });

  it("lets a harness Mission supervisor select a verified provider child model", async () => {
    providers = [{
      id: "provider-1", name: "Local provider", enabled: true, state: "healthy",
      models: ["model-a"], defaultModel: "model-a", modelAllowlist: ["model-a"],
      kind: "local", privacy: "local_only", permitsSensitiveData: true,
      capabilityVerifications: { "model-a": { model: "model-a", status: "verified" } },
    }];
    const user = userEvent.setup();
    const { dialog } = await openDialog(user);
    await user.type(screen.getByLabelText("Mission name"), "Delegated review");
    await user.type(screen.getByLabelText("Objective"), "Review the project");
    await user.click(screen.getByText("Advanced"));
    await user.selectOptions(screen.getByLabelText("Mission runtime"), "harness");
    await user.click(screen.getByRole("checkbox", { name: /Let the supervisor create child tasks/ }));
    expect(screen.getByLabelText("Mission child provider")).toHaveValue("provider-1");
    expect(screen.getByLabelText("Mission child model")).toHaveValue("model-a");
    await waitFor(() => expect(dialog.getByRole("button", { name: "Automate task" })).toBeEnabled());
    await user.click(dialog.getByRole("button", { name: "Automate task" }));
    await waitFor(() => expect(startMission).toHaveBeenCalledWith(expect.objectContaining({
      backend: "harness", allowSubagents: true,
      subagentProviderId: "provider-1", subagentModel: "model-a",
    })));
  });

  it("starts with the harness's saved default model and its effort", async () => {
    api.listHarnesses.mockResolvedValueOnce([{ ...harness, models: ["first-listed", "gpt-5.6-sol"], defaultModel: "gpt-5.6-sol" }]);
    const user = userEvent.setup();
    const { dialog } = await openDialog(user);
    await waitFor(() => expect(screen.getByLabelText("Model")).toHaveValue("gpt-5.6-sol"));
    await user.type(screen.getByLabelText("Mission name"), "Review");
    await user.type(screen.getByLabelText("Objective"), "Review the project");
    await waitFor(() => expect(dialog.getByRole("button", { name: "Automate task" })).toBeEnabled());
    await user.click(dialog.getByRole("button", { name: "Automate task" }));
    await waitFor(() => expect(startMission).toHaveBeenLastCalledWith(expect.objectContaining({ model: "gpt-5.6-sol", harnessReasoningEffort: "high" })));
  });

  const listedProvider = (id: string, models: string[], defaultModel: string, verified: string[]) => ({
    id, name: id, enabled: true, state: "healthy", models, defaultModel, modelAllowlist: [], kind: "local", privacy: "local_only", permitsSensitiveData: true,
    capabilityVerifications: Object.fromEntries(verified.map((model) => [model, { model, status: "verified" }])),
  });

  it("frees the dialog when the operator picks a verified model during another model's check", async () => {
    const user = userEvent.setup();
    let finish!: () => void;
    api.listHarnesses.mockResolvedValueOnce([]);
    reverifyProvider.mockImplementationOnce(() => new Promise<void>((resolve) => { finish = resolve; }));
    providers = [listedProvider("local-a", ["unverified", "verified"], "unverified", ["verified"])];
    const { dialog } = await openDialog(user);
    await waitFor(() => expect(reverifyProvider).toHaveBeenCalledWith("local-a", "unverified"));
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await user.click(dialog.getByText("Advanced"));
    await user.selectOptions(dialog.getByLabelText("Model"), "verified");
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled();
    await user.selectOptions(dialog.getByLabelText("Model"), "unverified");
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await act(async () => finish());
    expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("starts a chosen provider on its saved default model", async () => {
    const user = userEvent.setup();
    api.listHarnesses.mockResolvedValueOnce([]);
    providers = [listedProvider("local-a", ["a"], "a", ["a"]), listedProvider("local-b", ["first", "saved"], "saved", ["first", "saved"])];
    const { dialog } = await openDialog(user);
    await user.click(dialog.getByText("Advanced"));
    await user.selectOptions(dialog.getByLabelText("Provider"), "local-b");
    expect(dialog.getByLabelText("Model")).toHaveValue("saved");
  });

  it("does not check a harness's model on an unrelated provider", async () => {
    const user = userEvent.setup();
    reverifyProvider.mockClear();
    providers = [listedProvider("local-a", ["a"], "a", ["a"])];
    const { dialog } = await openDialog(user);
    await user.click(dialog.getByText("Advanced"));
    await waitFor(() => expect(dialog.getByLabelText("Model")).toHaveValue("gpt-5.6-sol"));
    await waitFor(() => expect(dialog.getByRole("button", { name: "Cancel" })).toBeEnabled());
    expect(reverifyProvider).not.toHaveBeenCalled();
  });

  it("keeps the chosen harness model and effort after Always allow, for a retry", async () => {
    const user = userEvent.setup();
    const efforts = [{ id: "low", label: "Low" }, { id: "high", label: "High" }];
    const remote = {
      ...harness, localOnly: false, defaultModel: "gpt-5.6-sol", models: ["gpt-5.6-sol", "other"], revision: 1,
      modelOptions: [...harness.modelOptions, { model: "other", reasoningEfforts: efforts, defaultReasoningEffort: "low", serviceTiers: [] }],
    };
    api.listHarnesses.mockResolvedValueOnce([remote]);
    api.listMcpServers.mockResolvedValue([mcpServer]);
    // Core returns the whole profile again, as new objects.
    api.setHarnessToolResultSharing.mockResolvedValueOnce({ ...structuredClone(remote), autoShareToolResults: true });
    startMission.mockRejectedValueOnce(new Error("Core busy"));
    const { dialog } = await openDialog(user);
    await user.click(dialog.getByText("Advanced"));
    await user.selectOptions(dialog.getByLabelText("Model"), "other");
    await user.selectOptions(dialog.getByLabelText("Mission harness effort"), "high");
    await user.click(dialog.getByRole("checkbox", { name: /Recon tools/ }));
    await user.type(dialog.getByLabelText("Mission name"), "Review");
    await user.type(dialog.getByLabelText("Objective"), "Check it");
    await user.click(dialog.getByRole("button", { name: "Automate task" }));
    await user.click(await screen.findByRole("checkbox", { name: /Always allow/ }));
    await user.click(screen.getByRole("button", { name: "Allow this mission" }));
    await dialog.findByText("Core busy");
    expect(dialog.getByLabelText("Model")).toHaveValue("other");
    expect(dialog.getByLabelText("Mission harness effort")).toHaveValue("high");
  });
});
