import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { BUTLER_GOAL_MODELS_CHANGED_EVENT, type ButlerGoalModels } from "../api/butlerGoalModels";
import { ButlerGoalModelsSettings } from "./ButlerGoalModelsSettings";

const { workspace } = vi.hoisted(() => ({
  workspace: {
    harnesses: [{
      id: "claude", name: "Claude team", enabled: true, models: ["opus", "sonnet"],
      modelOptions: [{ model: "opus", reasoningEfforts: [{ id: "medium" }, { id: "high" }], defaultReasoningEffort: "high", serviceTiers: [] }],
    }],
    providers: [{ id: "router", name: "Router", enabled: true, models: ["flash"] }],
  },
}));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));

function snapshot(overrides: Partial<ButlerGoalModels> = {}): ButlerGoalModels {
  return {
    default: { stage: "", main: { backend: "provider", profile_id: "router", model: "flash", effort: "high" } },
    stages: [],
    revision: 3,
    saved_at: null,
    applied_at: "2026-12-07T14:05:00Z",
    pending_apply: false,
    environment_policy: false,
    next_check_at: null,
    stage_catalog: [{ label: "Discovery", projects: 2, goals: 4 }, { label: "Build", projects: 1, goals: 1 }],
    goals: [{
      session_id: "chat-1", project_id: "p1", project_name: "Parser", title: "Fuzz harness", goal_status: "running",
      stage: "Build", from: "Router / flash", to: "Claude team / opus", when: "next_turn", pinned: false,
    }],
    counts: { goals: 5, pinned: 0, off_model: 1 },
    template: "{{nebula.goal_models}}",
    template_in_butler_md: false,
    preview: "## Goal models (from Nebula settings)",
    bulk_check_in_tool_calls: 150,
    ...overrides,
  };
}

const request = vi.fn();
const api = { request } as unknown as ApiClient;

beforeEach(() => { request.mockReset(); });

it("saves a stage's model with Core's revision and shows Core's result", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(init.body ?? "{}");
      return snapshot({ stages: body.stages, revision: 4, pending_apply: true, saved_at: "2026-12-07T14:10:00Z" });
    }
    return snapshot();
  });
  render(<ButlerGoalModelsSettings api={api} />);
  const build = await screen.findByRole("combobox", { name: "Build main agent" });
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  await userEvent.selectOptions(build, "harness|claude|opus");
  expect(screen.getByRole("combobox", { name: "Build main agent effort" })).toHaveValue("high");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/goal-models", expect.objectContaining({ method: "PUT" })));
  const put = request.mock.calls.find(([, init]) => init?.method === "PUT")!;
  expect(JSON.parse(put[1].body)).toEqual({
    default: { stage: "", main: { backend: "provider", profile_id: "router", model: "flash", effort: "high" }, alternatives: [], subagents: null, deep_subagents: null, fallback: null },
    stages: [{ stage: "Build", main: { backend: "harness", profile_id: "claude", model: "opus", effort: "high" }, alternatives: [], subagents: null, deep_subagents: null, fallback: null }],
    expected_revision: 3,
  });
  expect(await screen.findByText(/applies at Butler's next check-in/)).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Build main agent" })).toHaveValue("harness|claude|opus");
});

it("saves a stage's bulk and deep subagent tiers and the bulk check-in", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(init.body ?? "{}");
      return snapshot({ stages: body.stages, revision: 4, pending_apply: true, bulk_check_in_tool_calls: body.bulk_check_in_tool_calls });
    }
    return snapshot({ stages: [{ stage: "Discovery", main: { backend: "provider", profile_id: "router", model: "flash" } }] });
  });
  render(<ButlerGoalModelsSettings api={api} />);
  const deep = await screen.findByRole("combobox", { name: "Discovery deep subagents" });
  expect(deep).toHaveDisplayValue("Same as Bulk");
  expect(screen.getByRole("combobox", { name: "Discovery bulk subagents" })).toHaveDisplayValue("Same as main agent");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Discovery bulk subagents" }), "provider|router|flash");
  await userEvent.selectOptions(deep, "harness|claude|opus");
  const checkIn = screen.getByRole("spinbutton", { name: /Bulk check-in/ });
  await userEvent.clear(checkIn);
  await userEvent.type(checkIn, "80");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/goal-models", expect.objectContaining({ method: "PUT" })));
  const body = JSON.parse(request.mock.calls.find(([, init]) => init?.method === "PUT")![1].body);
  expect(body.stages[0].subagents).toEqual({ backend: "provider", profile_id: "router", model: "flash", effort: null });
  expect(body.stages[0].deep_subagents).toEqual({ backend: "harness", profile_id: "claude", model: "opus", effort: "high" });
  expect(body.bulk_check_in_tool_calls).toBe(80);
  expect(await screen.findByRole("combobox", { name: "Discovery deep subagents" })).toHaveValue("harness|claude|opus");
  expect(screen.getByRole("spinbutton", { name: /Bulk check-in/ })).toHaveValue(80);
});

it("keeps a stage's goal of its own when another setting is saved", async () => {
  const handoff = { entry_check: "The design works.", completion_criteria: ["The build passes"] };
  request.mockImplementation(async () => snapshot({ stages: [{ stage: "Build", main: { backend: "harness", profile_id: "claude", model: "opus" }, handoff }] }));
  render(<ButlerGoalModelsSettings api={api} />);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Build bulk subagents" }), "provider|router|flash");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/goal-models", expect.objectContaining({ method: "PUT" })));
  const body = JSON.parse(request.mock.calls.find(([, init]) => init?.method === "PUT")![1].body);
  expect(body.stages[0].handoff).toEqual(handoff);
});

it("opens a goal of its own for a stage once the condition is written, and turns it off again", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => init?.method === "PUT"
    ? snapshot({ stages: JSON.parse(init.body ?? "{}").stages, revision: 4 })
    : snapshot({ stages: [{ stage: "Build", main: { backend: "harness", profile_id: "claude", model: "opus" } }] }));
  render(<ButlerGoalModelsSettings api={api} />);
  const toggle = await screen.findByRole("checkbox", { name: "Open a goal of its own for work at Build" });
  expect(toggle).not.toBeChecked();
  expect(screen.queryByRole("checkbox", { name: /Any stage/ })).toBeNull();
  await userEvent.click(toggle);
  // Never saved half-done, also when something else changed.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Build bulk subagents" }), "provider|router|flash");
  expect(screen.getByText("Write what must be true before the goal opens.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Build: a reviewer must confirm" }), "The design works.");
  // An accidental untick keeps text that was never saved.
  await userEvent.click(toggle);
  await userEvent.click(toggle);
  expect(screen.getByRole("textbox", { name: "Build: a reviewer must confirm" })).toHaveValue("The design works.");
  await userEvent.type(screen.getByRole("textbox", { name: "Build: done when, one per line" }), "Build passes{Enter}{Enter}Docs exist{Enter}");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  const puts = () => request.mock.calls.filter(([, init]) => init?.method === "PUT").map(([, init]) => JSON.parse(init.body));
  await waitFor(() => expect(puts()).toHaveLength(1));
  expect(puts()[0].stages[0].handoff).toEqual({ entry_check: "The design works.", completion_criteria: ["Build passes", "Docs exist"] });

  const saved = await screen.findByRole("checkbox", { name: "Open a goal of its own for work at Build" });
  await userEvent.click(saved);
  await userEvent.click(saved);
  expect(screen.getByRole("textbox", { name: "Build: a reviewer must confirm" })).toHaveValue("The design works.");
  await userEvent.click(saved);
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(puts()).toHaveLength(2));
  expect(puts()[1].stages[0].handoff).toBeUndefined();
});

it("offers subagents only the efforts Core can run them at", async () => {
  workspace.harnesses[0].modelOptions[0].reasoningEfforts.push({ id: "max" }, { id: "ultra" });
  try {
    request.mockImplementation(async () => snapshot({ stages: [{ stage: "Build", main: { backend: "harness", profile_id: "claude", model: "opus" }, subagents: { backend: "harness", profile_id: "claude", model: "opus" } }] }));
    render(<ButlerGoalModelsSettings api={api} />);
    const options = (select: HTMLElement) => within(select).getAllByRole("option").map((option) => (option as HTMLOptionElement).value);
    expect(options(await screen.findByRole("combobox", { name: "Build main agent effort" }))).toContain("max");
    const bulk = options(screen.getByRole("combobox", { name: "Build bulk subagents effort" }));
    expect(bulk).toContain("max");
    expect(bulk).not.toContain("ultra");
  } finally {
    workspace.harnesses[0].modelOptions[0].reasoningEfforts.splice(2);
  }
});

it("pins an off-model goal through Core's route and reloads", async () => {
  let pinned = false;
  request.mockImplementation(async (path: string, init?: { method?: string; body?: string }) => {
    if (path.endsWith("/goal/runtime-route")) { pinned = JSON.parse(init?.body ?? "{}").route === "release"; return {}; }
    return snapshot(pinned ? { goals: [{ ...snapshot().goals[0], when: "locked", pinned: true, locked: true }], counts: { goals: 5, pinned: 1, off_model: 1 } } : {});
  });
  render(<ButlerGoalModelsSettings api={api} />);
  const list = (await screen.findByText("Goals not on their stage's model")).closest("div")!;
  await userEvent.click(within(list).getByRole("button", { name: "Pin Fuzz harness to its current model" }));
  expect(request).toHaveBeenCalledWith("chat/sessions/chat-1/goal/runtime-route", expect.objectContaining({ method: "POST" }));
  expect(await within(list).findByRole("button", { name: "Unpin Fuzz harness" })).toBeVisible();
  expect(within(list).getByText("Pinned by you")).toBeVisible();
});

it("offers Pin for a goal moved by hand and Unpin for one Butler pinned", async () => {
  request.mockImplementation(async () => snapshot({ goals: [
    { ...snapshot().goals[0], when: "pinned", pinned: true, locked: false },
    { ...snapshot().goals[0], session_id: "chat-2", title: "Parser audit", when: "locked", pinned: true, locked: true, pinned_by: "butler" },
  ], counts: { goals: 5, pinned: 2, off_model: 2 } }));
  render(<ButlerGoalModelsSettings api={api} />);
  const list = (await screen.findByText("Goals not on their stage's model")).closest("div")!;
  expect(await within(list).findByRole("button", { name: "Pin Fuzz harness to its current model" })).toBeVisible();
  expect(within(list).getByText("Pinned")).toBeVisible();
  expect(within(list).getByRole("button", { name: "Unpin Parser audit" })).toBeVisible();
  expect(within(list).getByText("Pinned by Butler")).toBeVisible();
});

it("lists a second model for a stage, saves both in order and removes one", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method === "PUT") return snapshot({ stages: JSON.parse(init.body ?? "{}").stages, revision: 4, pending_apply: true });
    return snapshot({ stages: [{ stage: "Discovery", main: { backend: "harness", profile_id: "claude", model: "opus", effort: "high" } }] });
  });
  render(<ButlerGoalModelsSettings api={api} />);
  await userEvent.click(await screen.findByRole("button", { name: "Add a model to Discovery" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Discovery model 2" }), "provider|router|flash");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/goal-models", expect.objectContaining({ method: "PUT" })));
  const put = request.mock.calls.find(([, init]) => init?.method === "PUT")!;
  expect(JSON.parse(put[1].body).stages).toEqual([{
    stage: "Discovery",
    main: { backend: "harness", profile_id: "claude", model: "opus", effort: "high" },
    alternatives: [{ backend: "provider", profile_id: "router", model: "flash", effort: null }],
    subagents: null,
    deep_subagents: null,
    fallback: null,
  }]);
  expect(await screen.findByRole("combobox", { name: "Discovery model 2" })).toHaveValue("provider|router|flash");
  await userEvent.click(screen.getByRole("button", { name: "Remove Discovery model 2" }));
  expect(screen.queryByRole("combobox", { name: "Discovery model 2" })).toBeNull();
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
});

it("offers a provider with no allowlist by the models its profile names", async () => {
  const providers = workspace.providers;
  workspace.providers = [...providers, {
    id: "openai", name: "OpenAI", enabled: true, models: [], modelAllowlist: [], defaultModel: "gpt-sol",
    metadata: { model_descriptors: [{ id: "gpt-sol" }, { id: "gpt-mini" }] },
    capabilityVerifications: { "gpt-check": { model: "gpt-check", status: "verified" }, "gpt-bad": { model: "gpt-bad", status: "failed" } },
  } as never];
  try {
    request.mockImplementation(async () => snapshot());
    render(<ButlerGoalModelsSettings api={api} />);
    const build = await screen.findByRole("combobox", { name: "Build main agent" });
    const group = build.querySelector('optgroup[label="Provider · OpenAI"]');
    expect(group).not.toBeNull();
    expect([...group!.querySelectorAll("option")].map((option) => option.textContent)).toEqual(["gpt-sol", "gpt-mini", "gpt-check"]);
  } finally {
    workspace.providers = providers;
  }
});

it("keeps unsaved edits when a goal is pinned, and saves them at the revision Core moved to", async () => {
  let pinned = false;
  request.mockImplementation(async (path: string, init?: { method?: string; body?: string }) => {
    if (path.endsWith("/goal/runtime-route")) { pinned = true; return {}; }
    if (init?.method === "PUT") return snapshot({ stages: JSON.parse(init.body ?? "{}").stages, revision: 5 });
    // Butler's check-in applied the same rows meanwhile, which moves only the revision.
    return snapshot(pinned ? { revision: 4, goals: [{ ...snapshot().goals[0], when: "locked", pinned: true, locked: true }] } : {});
  });
  render(<ButlerGoalModelsSettings api={api} />);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Build main agent" }), "harness|claude|opus");
  await userEvent.click(screen.getByRole("button", { name: "Pin Fuzz harness to its current model" }));
  expect(await screen.findByRole("button", { name: "Unpin Fuzz harness" })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Build main agent" })).toHaveValue("harness|claude|opus");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/goal-models", expect.objectContaining({ method: "PUT" })));
  expect(JSON.parse(request.mock.calls.find(([, init]) => init?.method === "PUT")![1].body).expected_revision).toBe(4);
});

it("keeps unsaved edits when the setting changes elsewhere, without overwriting that change, until Discard loads it", async () => {
  let current = snapshot();
  request.mockImplementation(async (_path: string, init?: { method?: string }) => {
    if (init?.method === "PUT") throw new Error("Goal models changed elsewhere; reload before saving");
    return current;
  });
  render(<ButlerGoalModelsSettings api={api} />);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Build main agent" }), "harness|claude|opus");
  current = snapshot({ revision: 4, stages: [{ stage: "Discovery", main: { backend: "harness", profile_id: "claude", model: "sonnet" } }] });
  act(() => { window.dispatchEvent(new Event(BUTLER_GOAL_MODELS_CHANGED_EVENT)); });
  expect(await screen.findByText(/Goal models changed elsewhere\. Discard/)).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Build main agent" })).toHaveValue("harness|claude|opus");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("reload before saving");
  expect(JSON.parse(request.mock.calls.find(([, init]) => init?.method === "PUT")![1].body).expected_revision).toBe(3);
  await userEvent.click(screen.getByRole("button", { name: "Discard goal model changes" }));
  expect(screen.getByRole("combobox", { name: "Build main agent" })).toHaveValue("");
  expect(screen.getByRole("combobox", { name: "Discovery main agent" })).toHaveValue("harness|claude|sonnet");
});

it("discards an unsaved bulk check-in, also when it was left empty", async () => {
  request.mockImplementation(async () => snapshot());
  render(<ButlerGoalModelsSettings api={api} />);
  const checkIn = await screen.findByRole("spinbutton", { name: /Bulk check-in/ });
  const discard = screen.getByRole("button", { name: "Discard goal model changes" });
  await userEvent.clear(checkIn);
  await userEvent.type(checkIn, "80");
  await userEvent.click(discard);
  expect(checkIn).toHaveValue(150);
  await userEvent.clear(checkIn);
  await userEvent.click(discard);
  expect(checkIn).toHaveValue(150);
  expect(discard).toBeDisabled();
});

it("gives one listed model its own subagents, keeps them when the model changes, and hands them back to the stage", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method === "PUT") return snapshot({ stages: JSON.parse(init.body ?? "{}").stages, revision: 4 });
    return snapshot({ stages: [{ stage: "Build", main: { backend: "provider", profile_id: "router", model: "flash" }, alternatives: [{ backend: "harness", profile_id: "claude", model: "opus", effort: "high" }] }] });
  });
  render(<ButlerGoalModelsSettings api={api} />);
  await userEvent.click(await screen.findByRole("button", { name: "Own subagents for Build model 2" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Build model 2 subagents" }), "harness|claude|sonnet");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Build model 2" }), "harness|claude|sonnet");
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  const puts = () => request.mock.calls.filter(([, init]) => init?.method === "PUT").map(([, init]) => JSON.parse(init.body).stages[0]);
  await waitFor(() => expect(puts()).toHaveLength(1));
  expect(puts()[0].alternatives[0].subagents).toEqual({ backend: "harness", profile_id: "claude", model: "sonnet", effort: null });
  expect(puts()[0].main).not.toHaveProperty("subagents");
  expect(puts()[0].subagents).toBeNull();
  await userEvent.click(await screen.findByRole("button", { name: "Own subagents for Build model 2" }));
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(puts()).toHaveLength(2));
  expect(puts()[1].alternatives[0]).not.toHaveProperty("subagents");
});
