import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { nativeLedgerEntries } from "./activityLedgerModel";
import { WorkBlock } from "./WorkBlock";
import type { WorkEntry } from "./workTimeline";

const failed = nativeLedgerEntries([{ assistantId: "a", toolCallId: "c9", capability: "command.run", displayName: "pytest -k fuzz", status: "failed", summary: "exit 1 · 2 failed", evidenceIds: [], artifacts: [] }])[0];

const entries: WorkEntry[] = [
  { kind: "thought", key: "t1", text: "Reproduce first.", visibility: "summary", durationMs: 6000, tokens: 120 },
  { kind: "update", key: "u1", text: "Found it: the length is trusted." },
  { kind: "action", key: failed.id, entry: failed },
  { kind: "thought", key: "t2", text: "The test should feed the exact length.", active: true },
];

describe("WorkBlock", () => {
  it("shows what is running, a thought peek and failures while collapsed", () => {
    render(<WorkBlock title="Work summary for message 2" phase="working" entries={entries} elapsed={<span>0:42</span>} />);
    const region = screen.getByRole("region", { name: "Work summary for message 2" });
    expect(region).toHaveTextContent("Running");
    expect(region).toHaveTextContent("Thinking");
    expect(region).toHaveTextContent("The test should feed the exact length.");
    expect(screen.getByRole("list", { name: "Failed actions" })).toHaveTextContent("pytest -k fuzz");
    expect(region).toHaveTextContent("2 thoughts · 1 action · 1 update");
    expect(screen.getByRole("button", { name: /Show work/ })).toHaveAttribute("aria-expanded", "false");
  });

  it("opens one timeline in order with durations and visibility labels", () => {
    render(<WorkBlock title="Work" phase="working" entries={entries} />);
    fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
    const list = screen.getByRole("list", { name: "Work, oldest first" });
    const rows = Array.from(list.children).map((row) => row.textContent ?? "");
    expect(rows[0]).toContain("Thought · 6s");
    expect(rows[0]).toContain("summary");
    expect(rows[0]).toContain("120 thinking tokens");
    expect(rows[1]).toContain("Found it");
    expect(rows[2]).toContain("pytest -k fuzz");
    expect(rows[3]).toContain("Thinking");
  });

  it("settles into a receipt and loads saved thinking on demand", async () => {
    const load = vi.fn(async () => {});
    render(<WorkBlock title="Work" phase="done" durationMs={134_000} loadReasoning={load} entries={[{ kind: "thought", key: "t", visibility: "raw" }]} />);
    expect(screen.getByRole("region", { name: "Work" })).toHaveTextContent("Thought for 2m 14s");
    fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
    await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  });

  it("says when thinking was hidden and when the turn needs the operator", () => {
    render(<WorkBlock title="Work" phase="needs_you" entries={[{ kind: "thought", key: "h", visibility: "hidden", tokens: 2300 }]} />);
    expect(screen.getByRole("region", { name: "Work" })).toHaveTextContent("Needs you");
    fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
    expect(screen.getByText("The model did not share its thinking text for this step.")).toBeVisible();
    expect(screen.getByText("2,300 thinking tokens")).toBeVisible();
  });

  it("renders nothing for a finished turn with no work", () => {
    const { container } = render(<WorkBlock title="Work" phase="done" entries={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
