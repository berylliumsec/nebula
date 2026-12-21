import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ButlerBoardItem } from "../api/butlerBoard";
import type { ChatGoal } from "../api/types";
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));
import { clearGoalPeekCache, GOAL_PEEK_DELAY_MS, GoalPeekPanel, goalBudgets, peekGoal, useGoalPeek } from "./ButlerGoalPeek";

const item: ButlerBoardItem = {
  sessionId: "s1", title: "Triage", project: { id: "p1", name: "Bounty" }, section: "idle", state: "idle", backend: "provider", isSubagent: false,
  updatedAt: "2026-12-21T10:00:00Z", goal: { objective: "Triage the crashes", status: "blocked", currentStep: 1, planLength: 3, revision: 4 },
};
const goal = (overrides: Partial<ChatGoal> = {}): ChatGoal => ({
  id: "g1", engagementId: "p1", sessionId: "s1", objective: "Triage the crashes", completionCriteria: [], plan: ["Dedupe", "Reproduce", "Rank"],
  currentStep: 1, activePlanIndex: 1, status: "blocked", elapsedSeconds: 0, childrenStarted: 0, usage: { inputTokens: 0, outputTokens: 0, totalTokens: 0 },
  linkedTurnIds: [], completionEvidence: [], skillSnapshots: [], revision: 4, ...overrides,
});

function Card({ api, enabled = true }: { api: { getChatGoal: (id: string) => Promise<ChatGoal> }; enabled?: boolean }) {
  const peek = useGoalPeek(enabled);
  return <article><button type="button" {...peek.anchorProps}>Triage</button>{peek.open && <GoalPeekPanel api={api} item={item} clock={Date.parse("2026-12-21T10:05:00Z")} panel={peek.panelProps} />}</article>;
}

let hover = true;
beforeEach(() => {
  hover = true;
  clearGoalPeekCache();
  vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({ matches: hover && query.includes("hover: hover"), media: query, onchange: null, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn() }) as MediaQueryList);
});
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

describe("goal peek", () => {
  it("opens after the hover delay with the blocker first, and closes on Escape", async () => {
    vi.useFakeTimers();
    const api = { getChatGoal: vi.fn(async () => goal({ blockedReason: "The fuzzer host is unreachable" })) };
    render(<Card api={api} />);
    fireEvent.pointerEnter(screen.getByRole("button"), { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(GOAL_PEEK_DELAY_MS - 1));
    expect(screen.queryByRole("tooltip")).toBeNull();
    await act(async () => { vi.advanceTimersByTime(1); });
    const panel = screen.getByRole("tooltip");
    expect(panel.firstElementChild).toHaveTextContent(/^Blocked\s*The fuzzer host is unreachable$/);
    expect(panel).toHaveTextContent("Plan · step 2 of 3");
    expect(panel).toHaveTextContent("No budget set");
    expect(panel).toHaveTextContent("Updated 5m ago");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("never opens for touch or on screens without hover, but opens for keyboard focus", () => {
    vi.useFakeTimers();
    const api = { getChatGoal: vi.fn(async () => goal()) };
    render(<Card api={api} />);
    const button = screen.getByRole("button");
    fireEvent.pointerEnter(button, { pointerType: "touch" });
    act(() => vi.advanceTimersByTime(GOAL_PEEK_DELAY_MS * 2));
    expect(screen.queryByRole("tooltip")).toBeNull();
    hover = false;
    fireEvent.pointerEnter(button, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(GOAL_PEEK_DELAY_MS * 2));
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(api.getChatGoal).not.toHaveBeenCalled();
    const matches = vi.spyOn(button, "matches").mockReturnValue(true);
    fireEvent.focus(button);
    expect(screen.getByRole("tooltip")).toBeInTheDocument();
    matches.mockRestore();
  });

  it("says so in one line when Core cannot read the goal", async () => {
    const api = { getChatGoal: vi.fn(async () => { throw new Error("Core is offline."); }) };
    render(<Card api={api} />);
    const button = screen.getByRole("button");
    vi.spyOn(button, "matches").mockReturnValue(true);
    fireEvent.focus(button);
    expect(screen.getByRole("tooltip")).toHaveTextContent("Triage the crashes");
    expect(await screen.findByText("Core is offline.")).toBeInTheDocument();
  });

  it("reuses the read goal until the board reports a new revision", async () => {
    const api = { getChatGoal: vi.fn(async () => goal()) };
    await peekGoal(api, item);
    await peekGoal(api, item);
    expect(api.getChatGoal).toHaveBeenCalledTimes(1);
    await peekGoal(api, { ...item, goal: { ...item.goal!, revision: 5 } });
    expect(api.getChatGoal).toHaveBeenCalledTimes(2);
  });

  it("lists only the budgets the goal has, with the running stretch counted", () => {
    const rows = goalBudgets(goal({ status: "running", timeBudgetSeconds: 3600, elapsedSeconds: 600, activeSince: "2026-12-21T10:00:00Z", stepBudget: 40, currentStep: 12, childBudget: 3, childrenStarted: 2 }), Date.parse("2026-12-21T10:18:00Z"));
    expect(rows.map((row) => `${row.label} ${row.text}`)).toEqual(["Time 28m / 1h", "Steps 12 / 40", "Subagents 2 / 3"]);
  });
});

it("lists the plan without a current step until the agent names one", async () => {
  const api = { getChatGoal: vi.fn(async () => goal({ currentStep: 5, activePlanIndex: undefined })) };
  render(<Card api={api} />);
  const button = screen.getByRole("button");
  vi.spyOn(button, "matches").mockReturnValue(true);
  fireEvent.focus(button);
  expect(await screen.findByText("Plan")).toBeInTheDocument();
  expect(screen.getByRole("tooltip").querySelector("[aria-current]")).toBeNull();
});

it("stays open while its own text scrolls and closes when the page scrolls", async () => {
  const api = { getChatGoal: vi.fn(async () => goal()) };
  render(<Card api={api} />);
  const button = screen.getByRole("button");
  vi.spyOn(button, "matches").mockReturnValue(true);
  fireEvent.focus(button);
  const panel = screen.getByRole("tooltip");
  fireEvent.scroll(panel);
  expect(screen.getByRole("tooltip")).toBeInTheDocument();
  fireEvent.scroll(document);
  expect(screen.queryByRole("tooltip")).toBeNull();
});

it("stays open when focus moves into the panel and closes when it leaves both", () => {
  const api = { getChatGoal: vi.fn(async () => goal()) };
  render(<><Card api={api} /><button type="button">Elsewhere</button></>);
  const button = screen.getByRole("button", { name: "Triage" });
  vi.spyOn(button, "matches").mockReturnValue(true);
  fireEvent.focus(button);
  const panel = screen.getByRole("tooltip");
  fireEvent.blur(button, { relatedTarget: panel });
  expect(screen.getByRole("tooltip")).toBeInTheDocument();
  fireEvent.blur(panel, { relatedTarget: screen.getByRole("button", { name: "Elsewhere" }) });
  expect(screen.queryByRole("tooltip")).toBeNull();
});
