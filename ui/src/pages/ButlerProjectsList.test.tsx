import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ButlerBoard, ButlerBoardItem } from "../api/butlerBoard";
import { ButlerProjectsList } from "./ButlerProjectsList";

const now = new Date().toISOString();
function item(sessionId: string, project: { id: string; name: string }, state: ButlerBoardItem["state"], stage?: string): ButlerBoardItem {
  return {
    sessionId, title: `Goal ${sessionId}`, project, section: state === "idle" ? "idle" : "active", state, backend: "provider", isSubagent: false, updatedAt: now,
    ...(stage ? { workStage: { key: stage.toLowerCase(), label: stage, itemId: `work-${sessionId}`, itemTitle: stage } } : {}),
  } as ButlerBoardItem;
}

const bounty = { id: "bounty", name: "Apple Bug Bounty" };
const lab = { id: "lab", name: "Research Lab" };
const quiet = { id: "quiet", name: "Archive review" };
const board = {
  counts: { active: 3, idle: 1, completed: 0 },
  projects: [{ id: "bounty", name: bounty.name, counts: { active: 1, idle: 1, completed: 0 } }, { id: "lab", name: lab.name, counts: { active: 2, idle: 0, completed: 0 } }],
  items: [item("a", lab, "working", "Triage"), item("b", lab, "working", "Triage"), item("c", bounty, "waiting", "Reproduce"), item("d", bounty, "idle")],
  stages: [], noStage: { active: 0, idle: 0, completed: 0 }, operatorActions: [], truncated: false,
} as unknown as ButlerBoard;

describe("All projects in the iPhone app", () => {
  it("lists every project, what needs the operator first, and opens a project's Snapshot", async () => {
    const onOpenSnapshot = vi.fn();
    render(<ButlerProjectsList projects={[quiet, lab, bounty]} board={board} onOpenSnapshot={onOpenSnapshot} />);
    const cards = screen.getAllByRole("button", { name: /open Project Snapshot/ });
    expect(cards.map((card) => card.getAttribute("aria-label"))).toEqual([
      "Apple Bug Bounty: open Project Snapshot", "Research Lab: open Project Snapshot", "Archive review: open Project Snapshot",
    ]);
    expect(cards[0]).toHaveTextContent("1 need you");
    expect(cards[0]).toHaveTextContent("Reproduce");
    expect(cards[1]).toHaveTextContent("2 working");
    expect(cards[2]).toHaveTextContent("No goal chats");
    await userEvent.click(cards[1]);
    expect(onOpenSnapshot).toHaveBeenCalledWith(lab);
  });

  it("filters by stage and by name", async () => {
    render(<ButlerProjectsList projects={[quiet, lab, bounty]} board={board} onOpenSnapshot={vi.fn()} />);
    const stages = screen.getByRole("group", { name: "Filter projects by stage" });
    await userEvent.click(within(stages).getByRole("button", { name: "Triage 1" }));
    expect(screen.getAllByRole("button", { name: /open Project Snapshot/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Research Lab: open Project Snapshot" })).toBeInTheDocument();
    await userEvent.click(within(stages).getByRole("button", { name: "All 3" }));
    await userEvent.type(screen.getByRole("searchbox", { name: "Search projects" }), "archive");
    expect(screen.getAllByRole("button", { name: /open Project Snapshot/ }).map((card) => card.getAttribute("aria-label"))).toEqual(["Archive review: open Project Snapshot"]);
  });

  it("leaves out projects the operator cannot open", () => {
    render(<ButlerProjectsList projects={[lab]} board={board} onOpenSnapshot={vi.fn()} />);
    expect(screen.getAllByRole("button", { name: /open Project Snapshot/ })).toHaveLength(1);
  });
});
