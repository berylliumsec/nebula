import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ChatStreamEvent } from "../api/types";
import { ButlerLiveWorkBlock, ButlerSavedWorkBlock, butlerAnswerText, butlerLiveWork } from "./ButlerWork";

describe("Butler work", () => {
  it("keeps live thinking in order with the tools that started between it", () => {
    let work = butlerLiveWork(undefined, { type: "reasoning_delta", delta: "Check approvals first." } as ChatStreamEvent);
    work = butlerLiveWork(work, { type: "tool_started", turnId: "t", toolCallId: "c1", capability: "nebula.work.overview", arguments: {}, step: 1 } as ChatStreamEvent);
    work = butlerLiveWork(work, { type: "reasoning_delta", delta: "Kernel fuzz waited longest." } as ChatStreamEvent);
    expect(work?.segments).toEqual([
      { kind: "thought", chars: 22, afterTools: 0 },
      { kind: "thought", chars: 27, afterTools: 1 },
    ]);
    // Unrelated events leave it unchanged.
    expect(butlerLiveWork(work, { type: "admitted", turnId: "t" } as ChatStreamEvent)).toBe(work);
    render(<ButlerLiveWorkBlock title="Butler's work" phase="working" work={work}
      cards={[{ assistantId: "live", toolCallId: "c1", capability: "nebula.work.overview", displayName: "List attention", status: "running", evidenceIds: [], artifacts: [] }]} />);
    const region = screen.getByRole("region", { name: "Butler's work" });
    expect(region).toHaveTextContent("Running");
    expect(region).toHaveTextContent("Kernel fuzz waited longest.");
    fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
    const rows = Array.from(screen.getByRole("list", { name: "Work, oldest first" }).children).map((row) => row.textContent ?? "");
    expect(rows[0]).toContain("Check approvals first.");
    expect(rows[1]).toContain("List attention");
    expect(rows[2]).toContain("Kernel fuzz waited longest.");
  });

  it("shows a saved answer's steps in order and loads its thinking on demand", async () => {
    const getChatMessageReasoning = vi.fn().mockResolvedValue("Look at approvals.\n\nTwo chats are blocked.");
    const message = {
      id: "m1", role: "assistant" as const, content: "Checking.\n\nThree chats need you.",
      metadata: {
        reasoning_available: true, progress_prefix_utf16_length: 9,
        work_steps: [
          { step: 0, thought_chars: 18, progress_chars: 9, tool_call_ids: ["c1"], visibility: "summary" },
          { step: 1, thought_chars: 22, progress_chars: 0, tool_call_ids: [] },
        ],
      },
      toolResults: [{ toolCallId: "c1", capability: "nebula.work.overview", displayName: "List attention", status: "complete", evidenceIds: [] }],
    };
    expect(butlerAnswerText(message)).toBe("Three chats need you.");
    render(<ButlerSavedWorkBlock title="Butler's work for message 2" message={message} sessionId="s"
      api={{ getChatMessageReasoning } as never} />);
    const region = screen.getByRole("region", { name: "Butler's work for message 2" });
    expect(region).toHaveTextContent("2 thoughts · 1 action · 1 update");
    fireEvent.click(screen.getByRole("button", { name: /Show work/ }));
    await waitFor(() => expect(getChatMessageReasoning).toHaveBeenCalledWith("s", "m1"));
    const list = await screen.findByRole("list", { name: "Work, oldest first" });
    await waitFor(() => expect(list).toHaveTextContent("Look at approvals."));
    const rows = Array.from(list.children).map((row) => row.textContent ?? "");
    expect(rows[0]).toContain("Look at approvals.");
    expect(rows[1]).toContain("Checking.");
    expect(rows[2]).toContain("List attention");
    expect(rows[3]).toContain("Two chats are blocked.");
  });
});
