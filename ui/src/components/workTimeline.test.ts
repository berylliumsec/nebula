import { describe, expect, it } from "vitest";
import type { HarnessActivityItem } from "../pages/harnessActivity";
import { nativeLedgerEntries, type NativeActivitySource } from "./activityLedgerModel";
import {
  currentWorkLabel,
  formatWorkDuration,
  harnessPlan,
  harnessWorkEntries,
  latestPeek,
  parseWorkSteps,
  providerWorkEntriesFlat,
  providerWorkEntriesFromSteps,
  providerWorkEntriesLive,
  workCounts,
  workCountsLabel,
} from "./workTimeline";

function tool(id: string, status = "completed", capability = "command.run"): NativeActivitySource {
  return { assistantId: "a", toolCallId: id, capability, displayName: `run ${id}`, status, evidenceIds: [], artifacts: [] };
}

function item(overrides: Partial<HarnessActivityItem> & { key: string; sequence: number }): HarnessActivityItem {
  return { assistantId: "a", type: "item_upsert", title: "", streams: {}, payload: {}, artifactIds: [], ...overrides };
}

describe("provider work steps", () => {
  it("parses Core's saved steps and ignores malformed entries", () => {
    expect(parseWorkSteps(undefined)).toBeUndefined();
    expect(parseWorkSteps([null, "x"])).toBeUndefined();
    const [step] = parseWorkSteps([{ step: 0, started_at: "2026-11-29T10:00:00Z", ended_at: "2026-11-29T10:00:06Z", thought_chars: 5, progress_chars: 0, tool_call_ids: ["c1", 7], visibility: "raw", reasoning_tokens: 40 }])!;
    expect(step).toEqual({ step: 0, startedAt: "2026-11-29T10:00:00Z", endedAt: "2026-11-29T10:00:06Z", thoughtChars: 5, progressChars: 0, toolCallIds: ["c1"], visibility: "raw", reasoningTokens: 40 });
    expect(parseWorkSteps([{ visibility: "secret" }])![0].visibility).toBeUndefined();
  });

  it("puts each thought and update before the tools its step called", () => {
    const steps = parseWorkSteps([
      { step: 0, started_at: "2026-11-29T10:00:00Z", ended_at: "2026-11-29T10:00:06Z", thought_chars: 5, progress_chars: 0, tool_call_ids: ["c1"], visibility: "summary" },
      { step: 1, thought_chars: 6, progress_chars: 8, tool_call_ids: ["c2"] },
      { step: 2, thought_chars: 4, progress_chars: 0, tool_call_ids: [] },
    ])!;
    const entries = providerWorkEntriesFromSteps({
      steps,
      reasoning: "first\n\nsecond\n\nlast",
      progress: "Found it",
      actions: nativeLedgerEntries([tool("c2"), tool("c1"), tool("c3")]),
    });
    expect(entries.map((entry) => entry.kind === "action" ? `action:${entry.entry.sourceTool?.toolCallId}` : `${entry.kind}:${entry.kind === "thought" ? entry.text : entry.text}`)).toEqual([
      "thought:first", "action:c1", "thought:second", "update:Found it", "action:c2", "thought:last", "action:c3",
    ]);
    expect(entries[0]).toMatchObject({ durationMs: 6000, visibility: "summary" });
  });

  it("aligns trimmed thinking from the end and marks hidden reasoning", () => {
    const steps = parseWorkSteps([
      { step: 0, thought_chars: 10, tool_call_ids: [] },
      { step: 1, thought_chars: 3, tool_call_ids: [] },
      { step: 2, thought_chars: 0, reasoning_tokens: 900, visibility: "hidden", tool_call_ids: [] },
    ])!;
    // Core kept only the closing part of the first thought.
    const entries = providerWorkEntriesFromSteps({ steps, reasoning: "ening\n\nend", actions: [] });
    expect(entries).toMatchObject([
      { kind: "thought", text: "ening" },
      { kind: "thought", text: "end" },
      { kind: "thought", text: undefined, visibility: "hidden", tokens: 900 },
    ]);
  });

  it("leaves thought text empty until saved thinking is loaded", () => {
    const steps = parseWorkSteps([{ step: 0, thought_chars: 5, tool_call_ids: [] }])!;
    expect(providerWorkEntriesFromSteps({ steps, actions: [] })).toMatchObject([{ kind: "thought", text: undefined }]);
  });
});

describe("live provider work", () => {
  it("interleaves streamed text with the tools that started between it", () => {
    const entries = providerWorkEntriesLive({
      segments: [
        { kind: "thought", chars: 5, afterTools: 0 },
        { kind: "update", chars: 9, afterTools: 0 },
        { kind: "thought", chars: 6, afterTools: 1 },
      ],
      reasoning: "aaaaabbbbbb",
      progress: "Looking…",
      actions: nativeLedgerEntries([tool("c1"), tool("c2", "running")]),
      active: true,
    });
    expect(entries.map((entry) => entry.kind)).toEqual(["thought", "update", "action", "thought", "action"]);
    expect(entries[3]).toMatchObject({ text: "bbbbbb", active: true });
    expect(currentWorkLabel(entries)).toBe("run c2");
  });

  it("falls back to one thought and one update for older saved turns", () => {
    const entries = providerWorkEntriesFlat({ reasoning: "", reasoningAvailable: true, progress: "Update", actions: [] });
    expect(entries).toMatchObject([{ kind: "thought", text: undefined }, { kind: "update", text: "Update" }]);
  });
});

describe("harness work", () => {
  it("orders thoughts, commentary and tools as the harness reported them", () => {
    const items = [
      item({ key: "r1", sequence: 1, kind: "reasoning", vendor: "claude_agent_sdk", status: "completed", streams: { reasoning_summary: "Plan the fix" }, payload: { reasoning_summary_state: "available" }, startedAt: "2026-11-29T10:00:00Z", occurredAt: "2026-11-29T10:00:04Z" }),
      item({ key: "t1", sequence: 2, kind: "tool", status: "completed", title: "Bash", summary: "ran tests" }),
      item({ key: "c1", sequence: 3, kind: "reasoning", vendor: "codex_app_server", status: "completed", streams: { commentary: "Found the bug." } }),
      item({ key: "r2", sequence: 4, kind: "reasoning", vendor: "codex_app_server", title: "Reasoning", status: "completed", payload: { reasoning_summary_state: "not_provided" } }),
      item({ key: "p1", sequence: 5, kind: "plan", plan: [{ id: "1", title: "Fix", status: "in_progress" }] }),
    ];
    const entries = harnessWorkEntries(items);
    expect(entries.map((entry) => entry.kind)).toEqual(["thought", "action", "update", "thought"]);
    expect(entries[0]).toMatchObject({ text: "Plan the fix", visibility: "summary", durationMs: 4000 });
    expect(entries[3]).toMatchObject({ visibility: "hidden", text: undefined });
    expect(harnessPlan(items)).toEqual([{ id: "1", title: "Fix", status: "in_progress" }]);
    const counts = workCounts(entries);
    expect(workCountsLabel(counts)).toBe("2 thoughts · 1 action · 1 update");
    expect(latestPeek(entries)).toMatchObject({ kind: "update", text: "Found the bug." });
  });
});

it("rounds a duration to whole seconds before splitting it into minutes", () => {
  expect([400, 59_400, 59_700, 61_000, 119_600].map(formatWorkDuration)).toEqual(["<1s", "59s", "1m", "1m 1s", "2m"]);
});
