import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import { BUTLER_GOAL_MODELS_CHANGED_EVENT } from "../api/butlerGoalModels";
import type { ButlerReviewerModels } from "../api/butlerReviewerModels";
import { ButlerReviewerSettings } from "./ButlerReviewerSettings";

const { workspace } = vi.hoisted(() => ({
  workspace: {
    harnesses: [{
      id: "claude", name: "Claude team", enabled: true, models: ["opus", "sonnet"],
      modelOptions: [{ model: "opus", reasoningEfforts: [{ id: "high" }], defaultReasoningEffort: "high", serviceTiers: [] }],
    }, {
      id: "codex", name: "Codex", enabled: true, models: ["gpt-6-sol"],
      modelOptions: [{ model: "gpt-6-sol", reasoningEfforts: [{ id: "medium" }], defaultReasoningEffort: "medium", serviceTiers: [], cyberAccessPrograms: ["standard", "daybreakBlue"] }],
    }],
    providers: [{ id: "router", name: "Router", enabled: true, models: ["flash"] }],
  },
}));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));

function snapshot(overrides: Partial<ButlerReviewerModels> = {}): ButlerReviewerModels {
  return {
    default: null,
    stages: [],
    revision: 0,
    saved_at: null,
    source: "environment",
    environment: { backend: "harness", profile_id: "codex", model: "gpt", label: "Codex / gpt" },
    stage_catalog: [{ label: "Discovery", projects: 2, goals: 4 }, { label: "Build", projects: 1, goals: 1 }],
    recent: {
      last: {
        at: "2026-12-07T15:52:00Z", stage: "Build", verdict: "ACCEPT", reviewer_label: "Claude team / opus",
        skipped: [{ code: "reviewer_quota_exhausted", reviewer_label: "Codex / gpt" }],
      },
      stages: [{ stage: "Build", reviews: 2, verdicts: { ACCEPT: 2 }, unavailable: 0, skipped: 2 }],
    },
    ...overrides,
  };
}

const request = vi.fn();
const api = { request } as unknown as ApiClient;

beforeEach(() => { request.mockReset(); });

it("saves an ordered reviewer list for Any stage with Core's revision", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(init.body ?? "{}");
      return snapshot({ default: body.default, stages: body.stages, revision: 1, source: "settings", saved_at: "2026-12-07T16:00:00Z" });
    }
    return snapshot();
  });
  render(<ButlerReviewerSettings api={api} />);

  expect(await screen.findByText(/Using Codex \/ gpt from Core's environment/)).toBeVisible();
  expect(screen.getByText("Codex / gpt skipped: usage limit")).toBeVisible();
  expect(screen.getByText("2 reviews · 2 accept")).toBeVisible();
  expect(screen.getByRole("button", { name: "Save reviewers" })).toBeDisabled();

  await userEvent.click(screen.getByRole("button", { name: "Add a reviewer to Any stage" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Any stage reviewer 1" }), "harness|claude|opus");
  // Reviewers pick a model only: no effort control.
  expect(screen.queryByRole("combobox", { name: "Any stage reviewer 1 effort" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Add a reviewer to Any stage" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Any stage reviewer 2" }), "provider|router|flash");
  await userEvent.click(screen.getByRole("button", { name: "Save reviewers" }));

  await waitFor(() => expect(request).toHaveBeenCalledWith("butler/reviewer-models", expect.objectContaining({ method: "PUT" })));
  const put = request.mock.calls.find(([, init]) => init?.method === "PUT")!;
  expect(JSON.parse(put[1].body)).toEqual({
    default: { stage: "", reviewers: [
      { backend: "harness", profile_id: "claude", model: "opus" },
      { backend: "provider", profile_id: "router", model: "flash" },
    ] },
    stages: [],
    expected_revision: 0,
  });
  expect(await screen.findByText("Saved. The next review uses it.")).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Any stage reviewer 2" })).toHaveValue("provider|router|flash");
});

it("warns when every reviewer of a stage is unavailable and removes one", async () => {
  request.mockResolvedValue(snapshot({
    source: "settings",
    stages: [{ stage: "Discovery", reviewers: [{ backend: "harness", profile_id: "gone", model: "opus" }] }],
  }));
  render(<ButlerReviewerSettings api={api} />);

  expect(await screen.findByText(/Every reviewer for Discovery is unavailable/)).toBeVisible();
  expect(screen.getAllByText("Uses Any stage")).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Remove Discovery reviewer 1" }));
  expect(screen.queryByText(/Every reviewer for Discovery is unavailable/)).toBeNull();
  expect(screen.getAllByText("Uses Any stage")).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Save reviewers" })).toBeEnabled();
});

it("saves Daybreak Blue for a Codex reviewer", async () => {
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => (
    init?.method === "PUT"
      ? snapshot({ default: JSON.parse(init.body ?? "{}").default, revision: 1, source: "settings" })
      : snapshot()
  ));
  render(<ButlerReviewerSettings api={api} />);
  await screen.findByText(/Using Codex \/ gpt from Core's environment/);
  await userEvent.click(screen.getByRole("button", { name: "Add a reviewer to Any stage" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Any stage reviewer 1" }), "harness|codex|gpt-6-sol");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Any stage reviewer 1 cyber access" }), "daybreakBlue");
  expect(screen.queryByRole("combobox", { name: "Any stage reviewer 1 effort" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Save reviewers" }));
  const put = request.mock.calls.find(([, init]) => init?.method === "PUT")!;
  expect(JSON.parse(put[1].body).default.reviewers).toEqual([{
    backend: "harness", profile_id: "codex", model: "gpt-6-sol", cyber_access_program: "daybreakBlue",
  }]);
});

const pickOpus = async () => {
  await userEvent.click(await screen.findByRole("button", { name: "Add a reviewer to Any stage" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Any stage reviewer 1" }), "harness|claude|opus");
};
const changedElsewhere = () => act(async () => {
  window.dispatchEvent(new Event(BUTLER_GOAL_MODELS_CHANGED_EVENT));
  await new Promise((resolve) => setTimeout(resolve, 50));
});
const theirs = snapshot({ revision: 5, source: "settings", default: { stage: "", reviewers: [{ backend: "provider", profile_id: "router", model: "flash" }] } });

it("keeps unsaved rows when only goal models change", async () => {
  request.mockImplementation(async () => snapshot());
  render(<ButlerReviewerSettings api={api} />);
  await pickOpus();
  await userEvent.click(screen.getByRole("button", { name: "Add a reviewer to Discovery" }));
  await changedElsewhere();
  expect(request).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("combobox", { name: "Any stage reviewer 1" })).toHaveValue("harness|claude|opus");
  expect(screen.getByRole("combobox", { name: "Discovery reviewer 1" })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("button", { name: "Save reviewers" })).toBeEnabled();
});

it("says so before unsaved rows replace reviewers saved elsewhere, and Discard shows those", async () => {
  request.mockResolvedValueOnce(snapshot()).mockResolvedValue(theirs);
  render(<ButlerReviewerSettings api={api} />);
  await pickOpus();
  await changedElsewhere();
  expect(screen.getByRole("alert")).toHaveTextContent("Reviewers were saved elsewhere");
  expect(screen.getByRole("combobox", { name: "Any stage reviewer 1" })).toHaveValue("harness|claude|opus");
  expect(screen.queryByRole("button", { name: "Save reviewers" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Discard reviewer changes" }));
  expect(screen.getByRole("combobox", { name: "Any stage reviewer 1" })).toHaveValue("provider|router|flash");
  expect(screen.queryByRole("alert")).toBeNull();
});

it("a save Core refuses as outdated keeps the rows and offers to replace the newer ones", async () => {
  let current = snapshot();
  request.mockImplementation(async (_path: string, init?: { method?: string; body?: string }) => {
    if (init?.method !== "PUT") return current;
    const body = JSON.parse(init.body ?? "{}");
    if (body.expected_revision !== current.revision) throw new ApiError("Reviewers changed elsewhere; reload before saving", 409);
    return snapshot({ default: body.default, revision: current.revision + 1, source: "settings" });
  });
  render(<ButlerReviewerSettings api={api} />);
  await pickOpus();
  current = theirs;
  await userEvent.click(screen.getByRole("button", { name: "Save reviewers" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Reviewers were saved elsewhere");
  await userEvent.click(screen.getByRole("button", { name: "Replace saved reviewers" }));
  expect(await screen.findByText("Saved. The next review uses it.")).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Any stage reviewer 1" })).toHaveValue("harness|claude|opus");
  expect(screen.queryByRole("alert")).toBeNull();
});
