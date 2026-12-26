import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { HarnessProfile, PostToolAssistantConfig } from "../api/types";
import { PostToolAssistantSettings } from "./PostToolAssistantSettings";
import {notifyProjectDataChanged} from "../api/projectDataEvents";
import {startingProject} from "../test/projectRuntimeStarting";

const harnessWithoutDiscoveredModel: HarnessProfile = {
  permissionMode: "managed",
  id: "harness-1",
  name: "Codex harness",
  kind: "codex_app_server",
  connectionMode: "spawn",
  transport: "stdio",
  authMode: "existing_session",
  models: [],
  enabled: true,
  localOnly: true,
  permitsSensitiveData: true,
  autoShareToolResults: false,
  nativeCapabilities: {
    workspaceAccess: "write",
    shell: true,
    webSearch: true,
    webFetch: false,
    browser: true,
    computerUse: false,
    imageGeneration: false,
    skills: true,
    subagents: true,
  },
  revision: 1,
};

describe("PostToolAssistantSettings", () => {
  it("waits for a starting project's worker instead of reporting the settings unavailable", async () => {
    const {projectRuntime, unavailable} = startingProject();
    const saved: PostToolAssistantConfig = {suggestNextSteps: false, takeNotes: false,
      backendKind: "harness", harnessProfileId: "harness-1", model: "Saved model", cloudConfirmed: false, revision: 2};
    const getPostToolAssistant = vi.fn()
      .mockImplementationOnce(async () => { throw unavailable("engagements/project-1/post-tool-assistant"); })
      .mockResolvedValue(saved);
    const api = {getPostToolAssistant, listHarnesses: vi.fn().mockResolvedValue([harnessWithoutDiscoveredModel]), projectRuntime} as unknown as ApiClient;
    render(<PostToolAssistantSettings api={api} engagementId="project-1" providers={[]} />);
    await waitFor(() => expect(getPostToolAssistant).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", {name: "Reload tool follow-up"})).toBeDisabled();
    const model = screen.getByRole("combobox", {name: "Tool follow-up model"});
    await waitFor(() => expect(model).toHaveValue("Saved model"), {timeout: 4_000});
    expect(getPostToolAssistant).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("retains a draft and its observed revision until explicit reload after a scoped Core change", async () => {
    const initial: PostToolAssistantConfig = {suggestNextSteps: false, takeNotes: false,
      backendKind: "harness", harnessProfileId: "harness-1", model: "Original model", cloudConfirmed: false, revision: 4};
    const getPostToolAssistant = vi.fn().mockResolvedValue(initial);
    const api = {getPostToolAssistant, listHarnesses: vi.fn().mockResolvedValue([harnessWithoutDiscoveredModel])} as unknown as ApiClient;
    const user = userEvent.setup();
    render(<PostToolAssistantSettings api={api} engagementId="project-1" providers={[]} />);
    const model = await screen.findByRole("combobox", {name: "Tool follow-up model"});
    await waitFor(() => expect(model).toHaveValue("Original model"));
    await user.clear(model);
    await user.type(model, "Operator draft");
    act(() => notifyProjectDataChanged({projectId: "other-project", resource: "post-tool-settings"}));
    expect(screen.queryByText(/Saved follow-up settings changed/)).not.toBeInTheDocument();
    getPostToolAssistant.mockResolvedValue({...initial, revision: 5, model: "Core saved model"});
    act(() => notifyProjectDataChanged({projectId: "project-1", resource: "post-tool-settings"}));
    expect(await screen.findByText(/Saved follow-up settings changed/)).toBeVisible();
    expect(model).toHaveValue("Operator draft");
    expect(getPostToolAssistant).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", {name: "Reload tool follow-up"}));
    await waitFor(() => expect(model).toHaveValue("Core saved model"));
  });
  it("persists an explicit harness model without enabling either Workbench control", async () => {
    const user = userEvent.setup();
    const initial: PostToolAssistantConfig = {
      suggestNextSteps: false,
      takeNotes: false,
      backendKind: "provider",
      cloudConfirmed: false,
    };
    const setPostToolAssistant = vi.fn(async (_engagementId: string, config: PostToolAssistantConfig) => config);
    const api = {
      getPostToolAssistant: vi.fn().mockResolvedValue(initial),
      listHarnesses: vi.fn().mockResolvedValue([harnessWithoutDiscoveredModel]),
      setPostToolAssistant,
    } as unknown as ApiClient;
    render(<PostToolAssistantSettings api={api} engagementId="project-1" providers={[]} />);

    const runtime = await screen.findByRole("combobox", { name: "Tool follow-up runtime" });
    await user.selectOptions(runtime, "harness:harness-1");
    await user.type(screen.getByLabelText("Tool follow-up model"), "gpt-5-codex");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(setPostToolAssistant).toHaveBeenCalledWith("project-1", {
      suggestNextSteps: false,
      takeNotes: false,
      backendKind: "harness",
      harnessProfileId: "harness-1",
      providerId: undefined,
      model: "gpt-5-codex",
      cloudConfirmed: false,
    }));
    expect(await screen.findByText("Ready")).toBeVisible();
  });

  it("does not show one project's saved settings in the project opened since", async () => {
    const settings = (model: string): PostToolAssistantConfig => ({suggestNextSteps: false, takeNotes: false,
      backendKind: "harness", harnessProfileId: "harness-1", model, cloudConfirmed: false, revision: 1});
    let finish!: (value: PostToolAssistantConfig) => void;
    const api = {
      getPostToolAssistant: vi.fn(async (project: string) => settings(`model-${project}`)),
      listHarnesses: vi.fn().mockResolvedValue([harnessWithoutDiscoveredModel]),
      setPostToolAssistant: vi.fn(() => new Promise<PostToolAssistantConfig>((resolve) => { finish = resolve; })),
    } as unknown as ApiClient;
    const user = userEvent.setup();
    const view = render(<PostToolAssistantSettings api={api} engagementId="a" providers={[]} />);
    const model = () => screen.getByRole("combobox", {name: "Tool follow-up model"});
    await waitFor(() => expect(model()).toHaveValue("model-a"));
    await user.click(screen.getByRole("button", {name: "Save changes"}));
    view.rerender(<PostToolAssistantSettings api={api} engagementId="b" providers={[]} />);
    await waitFor(() => expect(model()).toHaveValue("model-b"));
    await act(async () => finish(settings("model-a")));
    expect(model()).toHaveValue("model-b");
  });
});
