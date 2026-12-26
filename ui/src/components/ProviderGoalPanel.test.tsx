import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import type { ChatGoal } from "../api/types";
import { DialogProvider } from "./DialogSystem";
import { activeSeconds, DEFAULT_GOAL_RESUME_INSTRUCTION, estimateLiveTokens, estimateTokensFromBytes, ProviderGoalPanel, utf8Length } from "./ProviderGoalPanel";

const draft: ChatGoal = {
  id: "goal", engagementId: "project", sessionId: "session",
  objective: "Inspect safely", completionCriteria: ["Evidence retained"],
  plan: ["Inspect"], currentStep: 0, status: "draft",
  usage: { inputTokens: 0, outputTokens: 0, totalTokens: 0 },
  elapsedSeconds: 0, childrenStarted: 0,
  linkedTurnIds: [], completionEvidence: [], skillSnapshots: [], revision: 1,
};

it("shows an explicitly estimated token total while a goal turn streams", () => {
  const running: ChatGoal = {
    ...draft,
    status: "running",
    usage: { inputTokens: 80, outputTokens: 20, totalTokens: 100 },
  };
  const view = render(<DialogProvider><ProviderGoalPanel
    api={{} as ApiClient}
    sessionId="session"
    goal={running}
    liveTokenEstimate={25}
    onChange={vi.fn()}
  /></DialogProvider>);

  expect(screen.getByText("~125 tokens")).toHaveAttribute("title", expect.stringContaining("Estimated while this turn streams"));
  view.rerender(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={running} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByText("100 tokens")).not.toHaveAttribute("title");
  expect(estimateLiveTokens("streaming response")).toBeGreaterThan(0);
});

it("names the limit a paused goal reached", () => {
  const paused: ChatGoal = { ...draft, status: "paused", tokenBudget: 90_000, usage: { inputTokens: 89_000, outputTokens: 500, totalTokens: 89_500 }, blockedReason: "Goal token budget cannot fit the next provider request." };
  const show = (goal: ChatGoal) => <DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={goal} onChange={vi.fn()} /></DialogProvider>;
  const view = render(show(paused));
  expect(screen.getByText("Token limit: 90,000. Used: 89,500. To resume, raise it with Edit goal.")).toBeVisible();
  view.rerender(show({ ...paused, currentStep: 4, stepBudget: 4, blockedReason: "Goal step budget is exhausted." }));
  expect(screen.getByText("Step limit: 4. Used: 4. To resume, raise it with Edit goal.")).toBeVisible();
  view.rerender(show({ ...paused, blockedReason: "Paused by the operator." }));
  expect(screen.queryByText(/limit: /i)).toBeNull();
  // A response can fail on the goal's last step: the reason names the failure, the limit still refuses a resume.
  const failed = { ...paused, blockedReason: "Response failed before the goal finished. Review the error, then resume the goal." };
  view.rerender(show({ ...failed, currentStep: 4, stepBudget: 4 }));
  expect(screen.getByText(/^Step limit: 4\. Used: 4\. To resume, raise it/)).toBeVisible();
  view.rerender(show({ ...failed, tokenBudget: 89_500 }));
  expect(screen.getByText(/^Token limit: 89,500\. Used: 89,500\. To resume, raise it/)).toBeVisible();
  view.rerender(show({ ...failed, timeBudgetSeconds: 1_800, elapsedSeconds: 1_800 }));
  expect(screen.getByText(/^Active time limit: 30 minutes\. Used: 30\. To resume, raise it/)).toBeVisible();
  view.rerender(show({ ...failed, status: "completed", currentStep: 4, stepBudget: 4 }));
  expect(screen.queryByText(/limit: /i)).toBeNull();
});

it("labels a running goal as waiting while no worker executes its project", () => {
  const waiting: ChatGoal = {
    ...draft,
    status: "running",
    executionWaiting: { reason: "starting", detail: "The project's execution worker stopped responding. Saved work continues after automatic recovery." },
  };
  const view = render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={waiting} onChange={vi.fn()} /></DialogProvider>);
  const status = document.querySelector(".chat-goal-status");
  expect(status).toHaveTextContent("waiting");
  expect(status).toHaveClass("waiting");
  expect(status).not.toHaveTextContent("running");
  expect(screen.getByRole("status")).toHaveTextContent("Saved work continues after automatic recovery.");

  view.rerender(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={{ ...waiting, executionWaiting: { reason: "held", detail: "Project execution is held: Synthetic blocker" } }} onChange={vi.fn()} /></DialogProvider>);
  expect(document.querySelector(".chat-goal-status")).toHaveTextContent("held");
  expect(screen.getByRole("status")).toHaveTextContent("Synthetic blocker");

  view.rerender(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={{ ...waiting, executionWaiting: undefined }} onChange={vi.fn()} /></DialogProvider>);
  expect(document.querySelector(".chat-goal-status")).toHaveTextContent("running");
  expect(screen.queryByRole("status")).toBeNull();
});

it("counts streamed goal text incrementally with the same estimate as encoding it whole", () => {
  const chunks = ["plain ascii ", "café ", "日本語 ", "emoji 🚀 ", "\u{1F9EA}", "lone \uD800 surrogate"];
  let bytes = 0;
  for (const chunk of chunks) {
    bytes += utf8Length(chunk);
    // Each chunk's length matches what the browser would encode.
    expect(utf8Length(chunk)).toBe(new TextEncoder().encode(chunk).length);
  }
  expect(estimateTokensFromBytes(bytes)).toBe(estimateLiveTokens(chunks.join("")));
  expect(estimateTokensFromBytes(0)).toBe(0);
});

it("collapses goal controls while keeping the objective and progress visible", () => {
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={{ ...draft, status: "running" }} onChange={vi.fn()} /></DialogProvider>);
  const collapse = screen.getByRole("button", { name: "Collapse goal controls" });
  expect(document.querySelector(".chat-goal-heading strong")).toHaveTextContent("Inspect safely");
  expect(screen.getByText("step 0")).toBeVisible();
  expect(screen.getByRole("button", { name: "Pause" })).toBeVisible();
  expect(within(screen.getByRole("group", { name: "Set goal outcome" })).getByRole("button", { name: "Complete" })).toHaveClass("quiet");
  fireEvent.click(collapse);
  expect(screen.getByRole("button", { name: "Expand goal controls" })).toHaveAttribute("aria-expanded", "false");
  expect(document.querySelector(".chat-goal-heading strong")).toHaveTextContent("Inspect safely");
  expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Expand goal controls" }));
  expect(screen.getByRole("button", { name: "Pause" })).toBeVisible();
});

it("shows agent-reported completion evidence after Core closes the goal", () => {
  const completed: ChatGoal = {
    ...draft,
    status: "completed",
    completionSummary: "Synthetic recon handoff complete.",
    completionEvidence: [{kind: "agent_reported", detail: "Synthetic artifact saved."}],
  };
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={completed} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByText("completed", {exact: true})).toBeVisible();
  fireEvent.click(screen.getByText("Completion evidence"));
  expect(screen.getByText("Synthetic recon handoff complete.")).toBeVisible();
  expect(screen.getByText("Synthetic artifact saved.")).toBeVisible();
  expect(screen.queryByRole("button", {name: "Pause"})).toBeNull();
});

it("reveals the full saved goal and evidence gates from the session rail", async () => {
  const goal = { ...draft, status: "running" as const, objective: "Investigate a long indexed-store memory-safety hypothesis", completionCriteria: ["Prove the writer reaches the store", "Verify the buffer capacity"], plan: ["Bind the writer", "Check the store"] };
  const view = render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={goal} onChange={vi.fn()} /></DialogProvider>);
  const details = screen.getByText("Objective and completion criteria").closest("details")!;
  expect(details).not.toHaveAttribute("open");
  view.rerender(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={goal} showFullGoal onChange={vi.fn()} /></DialogProvider>);
  await waitFor(() => expect(details).toHaveAttribute("open"));
  expect(within(details).getByText(goal.objective)).toBeVisible();
  expect(within(details).getByText("Prove the writer reaches the store")).toBeVisible();
  expect(within(details).getByText("Check the store")).toBeVisible();
});

it("creates a durable draft from explicit objective and criteria", async () => {
  const createChatGoal = vi.fn().mockResolvedValue(draft);
  const onChange = vi.fn();
  const api = { createChatGoal } as unknown as ApiClient;
  render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" onChange={onChange} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Add goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Inspect safely" } });
  fireEvent.change(screen.getByLabelText("Completion criteria"), { target: { value: "Evidence retained\nChecks pass" } });
  fireEvent.change(screen.getByLabelText("Plan"), { target: { value: "Inspect\nValidate" } });
  expect(screen.getByLabelText("Resume instruction")).toHaveValue(DEFAULT_GOAL_RESUME_INSTRUCTION);
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(createChatGoal).toHaveBeenCalledWith("session", {
    objective: "Inspect safely",
    completionCriteria: ["Evidence retained", "Checks pass"],
    plan: ["Inspect", "Validate"],
  }));
  expect(onChange).toHaveBeenCalledWith(draft);
});

it("saves a custom resume instruction and restores the default in the goal editor", async () => {
  const current = { ...draft, status: "paused" as const, resumeInstruction: "Check the saved proof first." };
  const updateChatGoal = vi.fn().mockResolvedValue({ ...current, resumeInstruction: DEFAULT_GOAL_RESUME_INSTRUCTION, revision: 2 });
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={current} onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  expect(screen.getByLabelText("Resume instruction")).toHaveValue("Check the saved proof first.");
  fireEvent.click(screen.getByRole("button", { name: "Use default" }));
  expect(screen.getByLabelText("Resume instruction")).toHaveValue(DEFAULT_GOAL_RESUME_INSTRUCTION);
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", expect.objectContaining({
    expectedRevision: 1,
    resumeInstruction: DEFAULT_GOAL_RESUME_INSTRUCTION,
  })));
});

it("requires a 30 minute active time limit and saves it in seconds", async () => {
  const createChatGoal = vi.fn().mockResolvedValue({ ...draft, timeBudgetSeconds: 1800 });
  const api = { createChatGoal } as unknown as ApiClient;
  render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Add goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Finish on time" } });
  fireEvent.change(screen.getByLabelText("Completion criteria"), { target: { value: "Clean handoff" } });
  fireEvent.click(screen.getByText("Limits", { exact: true }));
  const timeLimit = screen.getByLabelText("Active time limit (minutes, 30 minimum)");
  fireEvent.change(timeLimit, { target: { value: "29" } });
  expect(screen.getByRole("button", { name: "Save draft" })).toBeDisabled();
  fireEvent.change(timeLimit, { target: { value: "30" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(createChatGoal).toHaveBeenCalledWith("session", {
    objective: "Finish on time",
    completionCriteria: ["Clean handoff"],
    plan: [],
    timeBudgetSeconds: 1800,
  }));
});

it("shows the saved active time remaining", () => {
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={{ ...draft, status: "paused", elapsedSeconds: 1200, timeBudgetSeconds: 1800 }} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByText("10m left")).toBeVisible();
});

it("creates the conversation with its goal before the first message", async () => {
  const onCreate = vi.fn().mockResolvedValue(draft);
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} onCreate={onCreate} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Add goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Start with a goal" } });
  fireEvent.change(screen.getByLabelText("Completion criteria"), { target: { value: "First turn is linked" } });
  fireEvent.change(screen.getByLabelText("Resume instruction"), { target: { value: "Resume from the saved checkpoint." } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));

  await waitFor(() => expect(onCreate).toHaveBeenCalledWith({
    objective: "Start with a goal",
    completionCriteria: ["First turn is linked"],
    plan: [],
    resumeInstruction: "Resume from the saved checkpoint.",
  }));
  expect(onChange).toHaveBeenCalledWith(draft);
});

it.each(["draft", "running"] as const)("edits goal content while %s", async status => {
  const current = { ...draft, status, revision: status === "draft" ? 1 : 4 };
  const updated = {
    ...current,
    objective: "Revised objective",
    completionCriteria: ["Revised criterion", "Visible after refresh"],
    plan: ["Continue"],
    stepBudget: 5,
    revision: current.revision + 1,
  };
  const updateChatGoal = vi.fn().mockResolvedValue(updated);
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={current} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  expect(screen.getByLabelText("Objective")).toHaveFocus();
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Revised objective" } });
  fireEvent.change(screen.getByLabelText("Completion criteria"), { target: { value: "Revised criterion\nVisible after refresh" } });
  fireEvent.change(screen.getByLabelText("Plan"), { target: { value: "Continue" } });
  fireEvent.click(screen.getByText("Limits", { exact: true }));
  fireEvent.change(screen.getByLabelText("Step budget"), { target: { value: "5" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", {
    expectedRevision: current.revision,
    objective: "Revised objective",
    completionCriteria: ["Revised criterion", "Visible after refresh"],
    plan: ["Continue"],
    stepBudget: 5,
  }));
  expect(onChange).toHaveBeenCalledWith(updated);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save changes" })).not.toBeInTheDocument());
});

it("leaves the plan and criteria as saved when only the objective is edited", async () => {
  const current = { ...draft, completionCriteria: ["Proof saved\n- with hashes"], plan: ["Map:\n- readers\n\n- writers", "Fuzz"] };
  const updateChatGoal = vi.fn().mockResolvedValue(current);
  const panel = (goal: ChatGoal) => <DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={goal} onChange={vi.fn()} /></DialogProvider>;
  const view = render(panel(current));
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Revised objective" } });
  // Butler adds a step while the form is open; an untouched plan does not undo it.
  view.rerender(panel({ ...current, plan: [...current.plan, "Report"], revision: 2 }));
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", {
    expectedRevision: 2,
    objective: "Revised objective",
    completionCriteria: current.completionCriteria,
    plan: [...current.plan, "Report"],
  }));
});

it("keeps an untouched step of several lines whole when another step is added", async () => {
  const current = { ...draft, plan: ["Map:\n- readers\n- writers", "Fuzz"] };
  const updateChatGoal = vi.fn().mockResolvedValue(current);
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={current} onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  fireEvent.change(screen.getByLabelText("Plan"), { target: { value: `Prepare\n${current.plan.join("\n")}` } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", expect.objectContaining({ plan: ["Prepare", ...current.plan] })));
});

it("keeps an edit draft when Core reports a newer goal revision", async () => {
  const conflict = new ApiError("goal changed", 409);
  const latest = { ...draft, objective: "Changed elsewhere", revision: 3 };
  const updateChatGoal = vi.fn().mockRejectedValue(conflict);
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal, getChatGoal: vi.fn().mockResolvedValue(latest) } as unknown as ApiClient} sessionId="session" goal={draft} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Keep my draft" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("Your draft is still here");
  expect(screen.getByLabelText("Objective")).toHaveValue("Keep my draft");
  expect(onChange).toHaveBeenCalledWith(latest);
});

it("retries a running edit when only goal progress advanced", async () => {
  const running = { ...draft, status: "running" as const, revision: 2 };
  const advanced = { ...running, currentStep: 2, revision: 5 };
  const saved = { ...advanced, objective: "Refined while active", revision: 6 };
  const updateChatGoal = vi.fn()
    .mockRejectedValueOnce(new ApiError("goal changed", 409))
    .mockResolvedValueOnce(saved);
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal, getChatGoal: vi.fn().mockResolvedValue(advanced) } as unknown as ApiClient} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Refined while active" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledTimes(2));
  expect(updateChatGoal.mock.calls[1][1]).toMatchObject({ expectedRevision: 5, objective: "Refined while active" });
  expect(onChange).toHaveBeenLastCalledWith(saved);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("records explicit blocked and completed outcomes", async () => {
  const running: ChatGoal = { ...draft, status: "running", revision: 2 };
  const blocked: ChatGoal = { ...running, status: "blocked", blockedReason: "No new evidence", revision: 3 };
  const writeChatGoal = vi.fn().mockResolvedValueOnce(blocked).mockResolvedValueOnce({
    ...running,
    status: "completed",
    completionSummary: "Checks passed.",
    completionEvidence: [{ kind: "operator_confirmation", detail: "Focused tests passed" }],
    revision: 4,
  });
  const onChange = vi.fn();
  const getChatGoal = vi.fn()
    .mockResolvedValueOnce(running)
    .mockResolvedValueOnce({ ...running, revision: 3 });
  const api = { getChatGoal, writeChatGoal } as unknown as ApiClient;
  const view = render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Block" }));
  fireEvent.change(screen.getByLabelText("Blocked reason"), { target: { value: "No new evidence" } });
  fireEvent.click(screen.getByRole("button", { name: "Confirm blocked" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledWith("session", {
    expectedRevision: 2, action: "block", reason: "No new evidence",
  }));

  view.rerender(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" goal={{ ...running, revision: 3 }} onChange={onChange} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Complete" }));
  fireEvent.change(screen.getByLabelText("Completion summary"), { target: { value: "Checks passed." } });
  fireEvent.change(screen.getByLabelText("Completion evidence"), { target: { value: "Focused tests passed" } });
  fireEvent.click(screen.getByRole("button", { name: "Confirm complete" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenLastCalledWith("session", {
    expectedRevision: 3,
    action: "complete",
    completionSummary: "Checks passed.",
    completionEvidence: [{ kind: "operator_confirmation", detail: "Focused tests passed" }],
  }));
});

it("requires an explicit Start and uses the latest revision", async () => {
  const running = { ...draft, status: "running" as const, revision: 2 };
  const writeChatGoal = vi.fn().mockResolvedValue(running);
  const onChange = vi.fn();
  const onWorkDispatched = vi.fn().mockResolvedValue(undefined);
  const api = { getChatGoal: vi.fn().mockResolvedValue(draft), writeChatGoal } as unknown as ApiClient;
  render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" goal={draft} onChange={onChange} onWorkDispatched={onWorkDispatched} /></DialogProvider>);
  expect(screen.getByText("draft")).toBeVisible();
  expect(screen.getByText("step 0")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledWith("session", {
    expectedRevision: 1, action: "start",
  }));
  expect(onChange).toHaveBeenCalledWith(running);
  expect(onWorkDispatched).toHaveBeenCalledOnce();
});

it("waits for durable assistant settings before resuming a goal", () => {
  const paused: ChatGoal = { ...draft, status: "paused", revision: 2 };
  const writeChatGoal = vi.fn();
  render(<DialogProvider><ProviderGoalPanel
    api={{ writeChatGoal } as unknown as ApiClient}
    sessionId="session"
    goal={paused}
    settingsBusy
    onChange={vi.fn()}
  /></DialogProvider>);

  const resume = screen.getByRole("button", { name: "Resume" });
  expect(resume).toBeDisabled();
  fireEvent.click(resume);
  expect(writeChatGoal).not.toHaveBeenCalled();
});

it("explicitly replaces immutable goal skills by exact source path", async () => {
  const running: ChatGoal = {
    ...draft,
    status: "running",
    revision: 3,
    skillSnapshots: [{
      name: "retained",
      path: "/workspace/.agents/skills/retained/SKILL.md",
      source: "project",
      sha256: "a".repeat(64),
    }],
  };
  const updated = { ...running, revision: 4, skillSnapshots: [] };
  const replaceChatGoalSkills = vi.fn().mockResolvedValue(updated);
  const onChange = vi.fn();
  const api = { getChatGoal: vi.fn().mockResolvedValue(running), replaceChatGoalSkills } as unknown as ApiClient;
  const view = render(<DialogProvider><form aria-label="Chat composer"><ProviderGoalPanel
      api={api}
      sessionId="session"
      goal={running}
      skills={[{
        name: "report",
        path: "/managed/.agents/skills/report/SKILL.md",
        source: "installed",
      }]}
      onChange={onChange}
    /></form></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Edit skills" }));
  expect(view.container.querySelectorAll("form")).toHaveLength(1);
  expect(screen.getByText(/retained snapshot; source unavailable/)).toBeVisible();
  fireEvent.click(screen.getByRole("checkbox", { name: /retained/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: /report/ }));
  fireEvent.click(screen.getByRole("button", { name: "Save skills" }));

  await waitFor(() => expect(replaceChatGoalSkills).toHaveBeenCalledWith("session", {
    expectedRevision: 3,
    skills: [{ name: "report", path: "/managed/.agents/skills/report/SKILL.md" }],
  }));
  expect(onChange).toHaveBeenCalledWith(updated);
});

it("confirms before cancelling a goal because cancellation is final", async () => {
  const running: ChatGoal = { ...draft, status: "running", revision: 2 };
  const writeChatGoal = vi.fn().mockResolvedValue({ ...running, status: "cancelled", revision: 3 });
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{ getChatGoal: vi.fn().mockResolvedValue(running), writeChatGoal } as unknown as ApiClient} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Cancel goal" }));
  const dialog = await screen.findByRole("dialog", { name: "Cancel this goal?" });
  expect(writeChatGoal).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Keep goal" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(writeChatGoal).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Cancel goal" }));
  fireEvent.click(within(await screen.findByRole("dialog", { name: "Cancel this goal?" })).getByRole("button", { name: "Cancel goal" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledWith("session", { expectedRevision: 2, action: "cancel" }));
  expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ status: "cancelled" }));
});

it("cancels a goal whose revision moved while the model was working", async () => {
  // Core advances a goal on every turn, so the revision an operator is looking
  // at is stale the moment the model works. Their decision still stands.
  const running: ChatGoal = { ...draft, status: "running", revision: 2 };
  const advanced: ChatGoal = { ...running, currentStep: 3, revision: 7 };
  const cancelled: ChatGoal = { ...advanced, status: "cancelled", revision: 8 };
  const conflict = new ApiError("goal changed on another device; reload before retrying", 409);
  const writeChatGoal = vi.fn().mockRejectedValueOnce(conflict).mockResolvedValueOnce(cancelled);
  const getChatGoal = vi.fn().mockResolvedValue(advanced);
  const onChange = vi.fn();
  const api = { writeChatGoal, getChatGoal } as unknown as ApiClient;

  render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Cancel goal" }));
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel goal" }));

  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledTimes(2));
  // The retry carries the revision Core actually holds, not the stale one.
  expect(writeChatGoal.mock.calls[0][1]).toMatchObject({ expectedRevision: 2, action: "cancel" });
  expect(writeChatGoal.mock.calls[1][1]).toMatchObject({ expectedRevision: 7, action: "cancel" });
  expect(onChange).toHaveBeenLastCalledWith(cancelled);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("says what a goal already is instead of silently failing a transition", async () => {
  const running: ChatGoal = { ...draft, status: "running", revision: 2 };
  const completed: ChatGoal = { ...running, status: "completed", revision: 9 };
  const conflict = new ApiError("goal changed on another device; reload before retrying", 409);
  const writeChatGoal = vi.fn().mockRejectedValue(conflict);
  const getChatGoal = vi.fn().mockResolvedValue(completed);
  const onChange = vi.fn();
  const api = { writeChatGoal, getChatGoal } as unknown as ApiClient;

  render(<DialogProvider><ProviderGoalPanel api={api} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Pause" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("already completed");
  // The panel shows what Core holds rather than leaving a stale goal on screen.
  expect(onChange).toHaveBeenCalledWith(completed);
  expect(writeChatGoal).toHaveBeenCalledTimes(1);
});

it("counts the active stretch a running goal is still accruing", () => {
  const since = new Date("2026-09-20T12:00:00Z");
  const now = since.getTime() + 90_000;
  const running: ChatGoal = { ...draft, status: "running", elapsedSeconds: 30, activeSince: since.toISOString() };

  // Core banks elapsed time on a transition, so the stored value alone would
  // report the time this goal had when it was last paused.
  expect(activeSeconds(running, now)).toBeCloseTo(120);
  expect(activeSeconds({ ...running, status: "paused" }, now)).toBe(30);
  expect(activeSeconds({ ...running, activeSince: undefined }, now)).toBe(30);
  expect(activeSeconds({ ...running, activeSince: "not a date" }, now)).toBe(30);

  render(<DialogProvider><ProviderGoalPanel api={{} as unknown as ApiClient} sessionId="session" goal={running} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByRole("region", { name: "Conversation goal" })).toHaveTextContent(/\ds active/);
});

it("offers step and time limits when a harness has no usable token counts", () => {
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} tokenBudgetAvailable={false} onCreate={vi.fn()} onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Add goal" }));
  fireEvent.click(screen.getByText("Limits", { exact: true }));
  expect(screen.queryByLabelText("Token budget")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Step budget")).toBeVisible();
  expect(screen.getByLabelText("Active time limit (minutes, 30 minimum)")).toBeVisible();
  expect(screen.getByText(/Token limits need usage reported by the harness/)).toBeVisible();
});

it("shows incomplete harness usage and lets the operator remove an existing token limit", async () => {
  const limited: ChatGoal = { ...draft, status: "paused", revision: 5, tokenBudget: 100, usageUnknown: true, blockedReason: "Harness token usage was unavailable." };
  const updateChatGoal = vi.fn().mockResolvedValue({ ...limited, revision: 6, tokenBudget: undefined });
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={limited} tokenBudgetAvailable={false} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByText(/usage incomplete/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  fireEvent.click(screen.getByText("Limits", { exact: true }));
  fireEvent.change(screen.getByLabelText("Token budget"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", expect.not.objectContaining({ tokenBudget: 100 })));
});

it("marks goal usage that is partly an estimate", () => {
  const goal: ChatGoal = { ...draft, status: "paused", usage: { ...draft.usage, totalTokens: 120 }, usageEstimated: true };
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={goal} onChange={vi.fn()} /></DialogProvider>);
  expect(screen.getByText(/~120 tokens/)).toBeVisible();
});

it("saves the closure review choice when creating and editing a goal", async () => {
  const createChatGoal = vi.fn().mockResolvedValue({ ...draft, completionRequiresReview: true });
  const created = render(<DialogProvider><ProviderGoalPanel api={{ createChatGoal } as unknown as ApiClient} sessionId="session" onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Add goal" }));
  fireEvent.change(screen.getByLabelText("Objective"), { target: { value: "Inspect safely" } });
  fireEvent.change(screen.getByLabelText("Completion criteria"), { target: { value: "Evidence retained" } });
  const choice = screen.getByLabelText(/Hold completion for review/);
  expect(choice).not.toBeChecked();
  fireEvent.click(choice);
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(createChatGoal).toHaveBeenCalledWith("session", expect.objectContaining({ completionRequiresReview: true })));
  created.unmount();

  const updateChatGoal = vi.fn().mockResolvedValue({ ...draft, completionRequiresReview: false, revision: 2 });
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={{ ...draft, completionRequiresReview: true }} onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  expect(screen.getByLabelText(/Hold completion for review/)).toBeChecked();
  fireEvent.click(screen.getByLabelText(/Hold completion for review/));
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(updateChatGoal).toHaveBeenCalledWith("session", expect.objectContaining({ completionRequiresReview: false })));
});

const awaitingReview: ChatGoal = {
  ...draft,
  status: "blocked",
  completionRequiresReview: true,
  blockedReason: "Awaiting closure review: the agent reports this goal complete.",
  completionProposal: {
    summary: "Recon handoff is complete.",
    evidence: [{ kind: "agent_reported", detail: "The requested artifact is saved.", turn_id: "turn" }],
  },
  revision: 4,
};

it("approves an agent's held completion with its saved proposal", async () => {
  const completed = { ...awaitingReview, status: "completed" as const, completionProposal: undefined, revision: 5 };
  const writeChatGoal = vi.fn().mockResolvedValue(completed);
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{ writeChatGoal } as unknown as ApiClient} sessionId="session" goal={awaitingReview} onChange={onChange} /></DialogProvider>);
  expect(document.querySelector(".chat-goal-status")).toHaveTextContent("awaiting review");
  const review = screen.getByRole("region", { name: "Completion awaiting review" });
  expect(within(review).getByText("Recon handoff is complete.")).toBeVisible();
  expect(within(review).getByText("The requested artifact is saved.")).toBeVisible();
  expect(within(review).getByText(/not verified/)).toBeVisible();
  // The review decision replaces the generic resume of a blocked goal.
  expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  // A decision the operator owes stays visible when goal controls collapse.
  fireEvent.click(screen.getByRole("button", { name: "Collapse goal controls" }));
  expect(within(review).getByRole("button", { name: "Approve completion" })).toBeVisible();
  fireEvent.click(within(review).getByRole("button", { name: "Approve completion" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledWith("session", { expectedRevision: 4, action: "complete" }));
  expect(onChange).toHaveBeenCalledWith(completed);
});

it("sends a held completion back with the reviewer's feedback", async () => {
  const resumed = { ...awaitingReview, status: "running" as const, completionProposal: undefined, blockedReason: undefined, revision: 5 };
  const writeChatGoal = vi.fn().mockResolvedValue(resumed);
  const onWorkDispatched = vi.fn().mockResolvedValue(undefined);
  render(<DialogProvider><ProviderGoalPanel api={{ writeChatGoal } as unknown as ApiClient} sessionId="session" goal={awaitingReview} onChange={vi.fn()} onWorkDispatched={onWorkDispatched} /></DialogProvider>);
  const review = screen.getByRole("region", { name: "Completion awaiting review" });
  fireEvent.click(within(review).getByRole("button", { name: "Send back" }));
  fireEvent.change(within(review).getByLabelText("What still needs work"), { target: { value: "Criterion 2 has no saved artifact." } });
  fireEvent.click(within(review).getByRole("button", { name: "Send back" }));
  await waitFor(() => expect(writeChatGoal).toHaveBeenCalledWith("session", {
    expectedRevision: 4,
    action: "resume",
    reason: "Criterion 2 has no saved artifact.",
  }));
  await waitFor(() => expect(onWorkDispatched).toHaveBeenCalled());
});

it("adds a supervisor note to a running goal and says when the agent hears it", async () => {
  const running: ChatGoal = { ...draft, status: "running", revision: 4, supervisorNotes: [] };
  const note = { id: "note-1", text: "Prioritize the parser crash", author: "operator", createdAt: "2026-11-23T10:00:00Z", standing: true };
  const noted: ChatGoal = { ...running, revision: 5, supervisorNotes: [note] };
  const addChatGoalNote = vi.fn()
    .mockRejectedValueOnce(new ApiError("Core is busy", 503))
    .mockResolvedValueOnce({ goal: noted, noteId: "note-1", delivery: "next_step" });
  const removeChatGoalNote = vi.fn().mockResolvedValue({ goal: { ...noted, revision: 6, supervisorNotes: [] }, noteId: "note-1", delivery: "next_step" });
  const onChange = vi.fn();
  const view = render(<DialogProvider><ProviderGoalPanel api={{ addChatGoalNote, removeChatGoalNote } as unknown as ApiClient} sessionId="session" goal={running} onChange={onChange} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Add note" }));
  const field = screen.getByLabelText("Supervisor note");
  expect(field).toHaveAttribute("maxLength", "4000");
  fireEvent.change(field, { target: { value: "  Prioritize the parser crash  " } });
  const submit = within(document.querySelector(".chat-goal-note-form") as HTMLElement).getByRole("button", { name: "Add note" });
  fireEvent.click(screen.getByRole("checkbox", { name: /Keep for every turn/ }));
  fireEvent.click(submit);
  // A failure keeps the draft so the operator can retry.
  expect(await screen.findByRole("alert")).toHaveTextContent("Core is busy");
  expect(screen.getByLabelText("Supervisor note")).toHaveValue("  Prioritize the parser crash  ");
  fireEvent.click(submit);
  await waitFor(() => expect(addChatGoalNote).toHaveBeenLastCalledWith("session", "Prioritize the parser crash", true));
  expect(onChange).toHaveBeenCalledWith(noted);
  expect(await screen.findByRole("status")).toHaveTextContent("before its next step");
  expect(screen.queryByLabelText("Supervisor note")).toBeNull();

  view.rerender(<DialogProvider><ProviderGoalPanel api={{ addChatGoalNote, removeChatGoalNote } as unknown as ApiClient} sessionId="session" goal={noted} onChange={onChange} /></DialogProvider>);
  expect(screen.getByText("Supervisor notes · 1")).toBeInTheDocument();
  expect(screen.getByText(/· Every turn$/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Remove note" }));
  await waitFor(() => expect(removeChatGoalNote).toHaveBeenCalledWith("session", "note-1"));
  expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ supervisorNotes: [] }));
});

it("edits a saved supervisor note in place and keeps the draft when Core refuses", async () => {
  const note = { id: "note-1", text: "Use host one", author: "butler", createdAt: "2026-11-23T10:00:00Z", standing: false };
  const blocked: ChatGoal = { ...draft, status: "running", supervisorNotes: [note] };
  const edited: ChatGoal = { ...blocked, supervisorNotes: [{ ...note, text: "Use host two", editedBy: "operator" }] };
  const editChatGoalNote = vi.fn()
    .mockRejectedValueOnce(new ApiError("Core is busy", 503))
    .mockResolvedValueOnce({ goal: edited, noteId: "note-1", delivery: "next_turn" });
  const onChange = vi.fn();
  const panel = (goal: ChatGoal) => <DialogProvider><ProviderGoalPanel api={{ editChatGoalNote } as unknown as ApiClient} sessionId="session" goal={goal} onChange={onChange} /></DialogProvider>;
  const view = render(panel(blocked));
  fireEvent.click(screen.getByText("Supervisor notes · 1"));
  fireEvent.click(screen.getByRole("button", { name: "Edit note" }));
  fireEvent.change(screen.getByLabelText("Edit note"), { target: { value: " Use host two " } });
  fireEvent.click(screen.getByRole("button", { name: "Save note" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Core is busy");
  expect(screen.getByLabelText("Edit note")).toHaveValue(" Use host two ");
  fireEvent.click(screen.getByRole("button", { name: "Save note" }));
  await waitFor(() => expect(onChange).toHaveBeenCalledWith(edited));
  expect(editChatGoalNote).toHaveBeenLastCalledWith("session", "note-1", "Use host two");
  view.rerender(panel(edited));
  expect(screen.getByText("Use host two")).toBeInTheDocument();
  expect(screen.getByText(/^Butler.*edited by you$/)).toBeInTheDocument();
});

it("clones a finished goal into a new chat with its guidance and limits but not its progress", async () => {
  const completed: ChatGoal = {
    ...draft,
    status: "completed",
    objective: "Audit the upload parser",
    completionCriteria: ["Every length field is checked", "Each fix has a test"],
    plan: ["Map entry points", "Fuzz lengths"],
    stepBudget: 40,
    timeBudgetSeconds: 7_200,
    completionRequiresReview: true,
    usage: { inputTokens: 900, outputTokens: 100, totalTokens: 1_000 },
    currentStep: 12,
  };
  let finish: () => void = () => {};
  const onClone = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
  const onChange = vi.fn();
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={completed} onClone={onClone} onChange={onChange} /></DialogProvider>);

  // A finished goal offers no other utilities, but it can still be rerun.
  expect(screen.queryByRole("button", { name: "Edit goal" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Clone goal" }));
  const form = screen.getByRole("group", { name: "New chat with this goal" });
  expect(within(form).getByLabelText("Objective")).toHaveValue("Audit the upload parser");
  expect(within(form).getByLabelText("Completion criteria")).toHaveValue("Every length field is checked\nEach fix has a test");
  expect(within(form).getByLabelText("Step budget")).toHaveValue(40);
  expect(within(form).getByRole("checkbox", { name: /Hold completion for review/ })).toBeChecked();

  fireEvent.change(within(form).getByLabelText("Objective"), { target: { value: "Audit the download parser" } });
  fireEvent.click(within(form).getByRole("button", { name: "Start in new chat" }));
  expect(within(form).getByRole("button", { name: "Start in new chat" })).toBeDisabled();
  expect(onClone).toHaveBeenCalledWith({
    objective: "Audit the download parser",
    completionCriteria: ["Every length field is checked", "Each fix has a test"],
    plan: ["Map entry points", "Fuzz lengths"],
    timeBudgetSeconds: 7_200,
    stepBudget: 40,
    completionRequiresReview: true,
  });
  finish();
  await waitFor(() => expect(screen.queryByRole("group", { name: "New chat with this goal" })).toBeNull());
  // The source goal is never written.
  expect(onChange).not.toHaveBeenCalled();
});

it("keeps the clone form and its edits when the new chat cannot be created", async () => {
  const running: ChatGoal = { ...draft, status: "running" };
  const onClone = vi.fn().mockRejectedValue(new Error("Choose an assistant and model before adding a goal."));
  render(<DialogProvider><ProviderGoalPanel api={{} as ApiClient} sessionId="session" goal={running} onClone={onClone} onChange={vi.fn()} /></DialogProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Clone goal" }));
  const form = screen.getByRole("group", { name: "New chat with this goal" });
  fireEvent.change(within(form).getByLabelText("Objective"), { target: { value: "Inspect again" } });
  fireEvent.click(within(form).getByRole("button", { name: "Start in new chat" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Choose an assistant and model");
  expect(within(form).getByLabelText("Objective")).toHaveValue("Inspect again");
});

it("shows a stored child budget over Core's limit and saves once it is within it", () => {
  const updateChatGoal = vi.fn(() => new Promise(() => {}));
  render(<DialogProvider><ProviderGoalPanel api={{ updateChatGoal } as unknown as ApiClient} sessionId="session" goal={{ ...draft, childBudget: 40 }} onChange={vi.fn()} /></DialogProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Edit goal" }));
  const budget = screen.getByLabelText("Child budget");
  const save = screen.getByRole("button", { name: /Save/ });
  expect(budget).toHaveValue(40);
  expect(save).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent("from 0 to 32");
  fireEvent.change(budget, { target: { value: "32" } });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  fireEvent.click(save);
  expect(updateChatGoal).toHaveBeenCalledWith("session", expect.objectContaining({ childBudget: 32 }));
});
