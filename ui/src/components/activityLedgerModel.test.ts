import { describe, expect, it } from "vitest";
import type { AgentRunSummary, RunEvent } from "../api/types";
import type { HarnessActivityItem } from "../pages/harnessActivity";
import {
  activityLedgerFromHarness,
  activityLedgerFromMission,
  activityLedgerFromNative,
  missionLedgerEntries,
  normalizeActivityStatus,
} from "./activityLedgerModel";

function harnessItem(overrides: Partial<HarnessActivityItem>): HarnessActivityItem {
  return {
    assistantId: "assistant-1",
    key: "turn-1:item-1",
    type: "item_upsert",
    status: "running",
    title: "item upsert",
    sequence: 1,
    streams: {},
    payload: {},
    artifactIds: [],
    ...overrides,
  };
}

function run(overrides: Partial<AgentRunSummary> = {}): AgentRunSummary {
  return {
    id: "run-1",
    engagementId: "project-1",
    title: "Perimeter review",
    status: "running",
    updatedAt: "2026-08-26T12:00:00Z",
    completedTasks: 1,
    totalTasks: 3,
    ...overrides,
  };
}

describe("activity ledger presentation model", () => {
  it("normalizes lifecycle statuses and keeps attention distinct", () => {
    expect(normalizeActivityStatus("streaming")).toBe("active");
    expect(normalizeActivityStatus("waiting_approval")).toBe("attention");
    expect(normalizeActivityStatus("interrupted")).toBe("failed");
    expect(normalizeActivityStatus("completed")).toBe("complete");
  });

  it("uses explicit plan phases and meaningful current work without protocol labels", () => {
    const items = [
      harnessItem({
        key: "plan",
        kind: "plan",
        title: "Plan",
        plan: [
          { id: "inspect", title: "Inspect scope", status: "completed" },
          { id: "verify", title: "Verify findings", status: "in_progress" },
        ],
      }),
      harnessItem({
        key: "tool",
        kind: "tool",
        title: "item upsert",
        streams: { commentary: "Saving the verified finding." },
        sequence: 2,
      }),
    ];

    const model = activityLedgerFromHarness("Work summary", "streaming", items);
    expect(model.phases.map((phase) => phase.label)).toEqual(["Inspect scope", "Verify findings"]);
    expect(model.currentAction).toBe("Saving the verified finding.");
    expect(model.currentAction).not.toContain("item upsert");
    expect(model.actionCount).toBe(1);
  });

  it("advances Now to newer completed work instead of pinning stale streaming context", () => {
    const model = activityLedgerFromHarness("Work summary", "streaming", [
      harnessItem({
        key: "goal",
        kind: "goal",
        title: "AirPlay research",
        summary: "Revisit the active goal.",
        sequence: 1,
        goal: {
          objective: "Revisit AirPlay research.",
          currentStep: "Revisit the active goal.",
          status: "running",
          childAgents: 0,
        },
      }),
      harnessItem({ key: "narrative", kind: "reasoning", title: "Revisit the active goal", status: "streaming", sequence: 2 }),
      harnessItem({ key: "tool", kind: "tool", title: "Refresh AirPlay sources", status: "completed", sequence: 3 }),
    ]);

    expect(model.currentAction).toBe("Refresh AirPlay sources");
  });

  it("keeps unresolved operator attention ahead of newer routine activity", () => {
    const model = activityLedgerFromHarness("Work summary", "streaming", [
      harnessItem({ key: "approval", kind: "tool", title: "Approve network access", status: "waiting_approval", sequence: 1 }),
      harnessItem({ key: "tool", kind: "tool", title: "Refresh local index", status: "completed", sequence: 2 }),
    ]);

    expect(model.currentAction).toBe("Approve network access");
  });

  it("deduplicates replayed mission harness lifecycle updates", () => {
    const events: RunEvent[] = [
      {
        id: "started",
        sequence: 1,
        kind: "harness.tool_started",
        occurredAt: "2026-08-26T12:00:00Z",
        summary: "mission · Harness tool started",
        payload: { item_id: "tool-1", item_kind: "tool", item_status: "running", title: "Lookup advisory", payload: { query: "CVE-1" } },
      },
      {
        id: "completed",
        sequence: 2,
        kind: "harness.tool_completed",
        occurredAt: "2026-08-26T12:00:02Z",
        summary: "Advisory lookup completed.",
        payload: { item_id: "tool-1", item_kind: "tool", item_status: "completed", title: "Lookup advisory", artifact_ids: ["artifact-1"], payload: { result: "matched" } },
      },
    ];

    const entries = missionLedgerEntries(events);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ label: "Lookup advisory", status: "complete", sequence: 2 });
    expect(entries[0].payload).toEqual({ query: "CVE-1", result: "matched" });
    const model = activityLedgerFromMission(run(), events);
    expect(model.actionCount).toBe(1);
    expect(model.artifactCount).toBe(1);
  });

  it("keeps failed and waiting work individually visible", () => {
    const model = activityLedgerFromHarness("Work summary", "streaming", [
      harnessItem({ key: "approval", kind: "tool", title: "Run active scan", status: "waiting_approval" }),
      harnessItem({ key: "failure", kind: "command", title: "Verify output", status: "failed", sequence: 2 }),
    ]);
    expect(model.status).toBe("attention");
    expect(model.attentionCount).toBe(2);
    expect(model.entries.filter((entry) => entry.status === "attention" || entry.status === "failed")).toHaveLength(2);
  });

  it("creates the same compact receipt for native-provider tools", () => {
    const model = activityLedgerFromNative("Work summary", "complete", [{
      assistantId: "assistant-1",
      toolCallId: "tool-1",
      capability: "Search evidence",
      status: "complete",
      summary: "Found two relevant artifacts.",
      evidenceIds: ["evidence-1"],
      artifacts: [],
    }]);
    expect(model).toMatchObject({ status: "complete", actionCount: 1, artifactCount: 1 });
    expect(model.entries[0].label).toBe("Search evidence");
  });

  it("names an older saved subagent wait as delegated work", () => {
    const model = activityLedgerFromNative("Work summary", "streaming", [{
      assistantId: "assistant-1",
      toolCallId: "wait-1",
      capability: "wait_subagents",
      displayName: "Wait for subagents",
      status: "waiting_callback",
      summary: "Waiting for 2 subagents to report.",
      evidenceIds: [],
      artifacts: [],
    }]);
    expect(model.entries[0]).toMatchObject({
      label: "Collect delegated reports",
      phase: "delegation",
      summary: "Waiting for delegated work.",
    });
  });

  it("names a running SSH call and prioritizes it over an earlier failure", () => {
    const model = activityLedgerFromNative("Work summary", "streaming", [
      { assistantId: "assistant-1", toolCallId: "failed-load", capability: "tool_catalog.load", status: "failed", summary: "Invalid input.", evidenceIds: [], artifacts: [] },
      { assistantId: "assistant-1", toolCallId: "running-ssh", capability: "ssh.simulation-host.run_command", displayName: "Command runtime", status: "running", arguments: { command: "inspect corpus_index.json" }, evidenceIds: [], artifacts: [] },
    ]);
    expect(model.status).toBe("active");
    expect(model.currentAction).toBe("inspect corpus_index.json · simulation-host");
    expect(model.entries[0].label).toBe("inspect corpus_index.json · simulation-host");
    expect(model.entries[0].sourceTool?.arguments).toEqual({ command: "inspect corpus_index.json" });
    expect(model.entries[1].status).toBe("failed");
  });

  it("names a running harness command by what it runs", () => {
    const model = activityLedgerFromNative("Work summary", "streaming", [
      { assistantId: "a", toolCallId: "host", capability: "run_command", displayName: "Command runtime", status: "running", arguments: { command: "pytest tests/v3/test_chat_api.py\n-x" }, evidenceIds: [], artifacts: [] },
      { assistantId: "a", toolCallId: "codex", capability: "vendor:codex:commandExecution", status: "running", arguments: { command: ["bash", "-lc", "ls -la"] }, evidenceIds: [], artifacts: [] },
    ]);
    expect(model.entries.map((entry) => entry.label)).toEqual(["bash -lc ls -la", "pytest tests/v3/test_chat_api.py"]);
  });

  it("keeps a Host command cancelled while queued legible", () => {
    const model = activityLedgerFromNative("Work summary", "complete", [{
      assistantId: "assistant-1",
      toolCallId: "cmd-1",
      capability: "run_command",
      displayName: "Command runtime",
      status: "failed",
      summary: "Cancelled by the operator while queued; it never started.",
      evidenceIds: [],
      artifacts: [],
    }]);
    expect(model.entries[0]).toMatchObject({
      status: "cancelled",
      statusLabel: "Cancelled before start",
      brief: "Cancelled by the operator while queued; it never started.",
      pinned: true,
    });
  });

  it("maps a queued command execution to the queued ledger state", () => {
    const model = activityLedgerFromNative("Work summary", "streaming", [{
      assistantId: "assistant-1", toolCallId: "cmd-2", capability: "run_command", status: "queued", evidenceIds: [], artifacts: [],
    }]);
    expect(model.entries[0]).toMatchObject({ status: "queued", statusLabel: "Queued" });
  });

  it("names a brokered MCP call by its server and tool, not its routing digest", () => {
    const model = activityLedgerFromNative("Work summary", "complete", [{
      assistantId: "assistant-1",
      toolCallId: "tool-1",
      capability: "mcp.9a4c1f0b77de.create_issue",
      displayName: "GitHub · create_issue",
      status: "complete",
      evidenceIds: [],
      artifacts: [],
    }]);
    expect(model.entries[0].label).toBe("GitHub · create_issue");
  });

  it("still drops the digest for MCP calls recorded before Core sent a readable name", () => {
    const model = activityLedgerFromNative("Work summary", "complete", [{
      assistantId: "assistant-1",
      toolCallId: "tool-1",
      capability: "mcp.9a4c1f0b77de.create_issue",
      status: "complete",
      evidenceIds: [],
      artifacts: [],
    }]);
    expect(model.entries[0].label).toBe("create_issue");
  });

  it("names the MCP server a harness tool call reached", () => {
    const model = activityLedgerFromHarness("Work summary", "complete", [
      harnessItem({ key: "mcp", kind: "tool", title: "read_file", serverId: "workspace", status: "completed" }),
      harnessItem({ key: "own", kind: "tool", title: "Grep", serverId: "claude", status: "completed", sequence: 2 }),
    ]);
    expect(model.entries.map((entry) => entry.label)).toEqual(["Grep", "workspace · read_file"]);
  });

  it("keeps raw tool events in activity without promoting them as the main headline", () => {
    const model = activityLedgerFromHarness("Work summary", "streaming", [
      harnessItem({
        key: "wait",
        kind: "tool",
        title: "subagent.wait",
        status: "running",
        payload: { display_name: "chat · MCP nebula/subagent.wait tool started" },
      }),
    ]);
    expect(model.currentAction).toBe("Waiting for delegated agents");
    expect(model.entries[0].label).toBe("chat · MCP nebula/subagent.wait tool started");
  });

  it("prefers the readable name Core sends with a brokered call on a harness turn", () => {
    const model = activityLedgerFromHarness("Work summary", "complete", [
      harnessItem({
        key: "brokered",
        kind: "tool",
        title: "mcp.9a4c1f0b77de.create_issue",
        status: "completed",
        payload: { display_name: "GitHub · create_issue" },
      }),
    ]);
    expect(model.entries[0].label).toBe("GitHub · create_issue");
  });

  it("uses saved mission stages as the visible live phases", () => {
    const model = activityLedgerFromMission(run({
      stages: [
        { title: "Discover", objective: "Discover services" },
        { title: "Verify", objective: "Verify observations" },
      ],
    }), [{
      id: "stage-1-completed",
      sequence: 1,
      kind: "stage.completed",
      occurredAt: "2026-08-26T12:00:00Z",
      summary: "Discovery completed.",
      payload: { stage_id: "stage-1" },
    }]);
    expect(model.phases.map((phase) => [phase.label, phase.status])).toEqual([
      ["Discover", "complete"],
      ["Verify", "active"],
    ]);
  });
});

describe("mission events as Core records them", () => {
  const event = (sequence: number, kind: RunEvent["kind"], payload: Record<string, unknown> = {}): RunEvent => ({
    sequence, id: `event-${sequence}`, kind, runId: "run-1", occurredAt: `2026-12-25T00:00:${String(sequence).padStart(2, "0")}Z`, summary: kind.replace(/[._]/g, " "), payload,
  });
  const statuses = (events: RunEvent[]) => activityLedgerFromMission(run(), events).entries.map((entry) => [entry.label, entry.statusLabel]).reverse();

  it("follows one tool call from its proposal to its end", () => {
    const call = (status: string) => ({ tool_call_id: "call-1", status });
    const events = [
      event(1, "tool.proposed", { tool_call: { id: "call-1", task_id: "task-1", status: "proposed" } }),
      event(2, "tool.waiting_approval", call("waiting_approval")),
      event(3, "tool.running", call("running")),
      event(4, "tool.complete", call("complete")),
    ];
    expect(statuses(events.slice(0, 2))).toEqual([["tool waiting approval", "Waiting for approval"]]);
    expect(statuses(events.slice(0, 3))).toEqual([["tool running", "Running"]]);
    expect(statuses(events)).toEqual([["tool complete", "Completed"]]);
  });

  it("stops waiting once an approval is decided and the mission resumes", () => {
    const events = [
      event(1, "approval.requested", { approval: { id: "approval-1", task_id: "task-1", status: "pending" } }),
      event(2, "run.waiting_approval", { reason: "mission requires an operator decision" }),
      event(3, "approval.resolved", { approval_id: "approval-1", status: "approved", decided_by: "operator" }),
      event(4, "run.approval_resume_queued", { approval_id: "approval-1" }),
      event(5, "approval.resolved", { task_id: "task-1", status: "approved" }),
      event(6, "task.started", { task_id: "task-1" }),
    ];
    expect(activityLedgerFromMission(run(), events.slice(0, 2))).toMatchObject({ status: "attention", attentionCount: 2 });
    const resumed = activityLedgerFromMission(run(), events);
    expect(resumed).toMatchObject({ status: "active", attentionCount: 0, currentAction: "task started" });
    expect(resumed.entries.filter((entry) => entry.sourceEvent?.kind.startsWith("approval."))).toHaveLength(1);
  });

  it("keeps a second approval of the same task waiting", () => {
    const model = activityLedgerFromMission(run(), [
      event(1, "approval.requested", { approval: { id: "approval-1", task_id: "task-1" } }),
      event(2, "approval.resolved", { approval_id: "approval-1", status: "approved" }),
      event(3, "approval.requested", { approval: { id: "approval-2", task_id: "task-1" } }),
    ]);
    expect(model).toMatchObject({ status: "attention", attentionCount: 1 });
    expect(model.entries).toHaveLength(2);
  });

  it("settles a harness request when its approval is decided", () => {
    const model = activityLedgerFromMission(run(), [
      event(1, "harness.approval_required", { item_id: "call-1", item_kind: "command", item_status: "waiting_approval", approval_id: "approval-1", title: "Command approval required" }),
      event(2, "approval.resolved", { approval_id: "approval-1", status: "approved" }),
    ]);
    expect(model.attentionCount).toBe(0);
  });

  it("names denied, expired, blocked and unverified work", () => {
    expect(statuses([
      event(1, "tool.denied", { tool_call_id: "call-1", status: "denied" }),
      event(2, "approval.expired", { approval_id: "approval-1", status: "expired" }),
      event(3, "task.blocked", { task_id: "task-1", reason: "mission budget exhausted" }),
      event(4, "task.verification_failed", { task_id: "task-2" }),
      event(5, "task.complete", { task_id: "task-3" }),
    ])).toEqual([
      ["tool denied", "Denied"], ["approval expired", "Expired"], ["task blocked", "Blocked"],
      ["task verification failed", "Verification failed"], ["task complete", "Completed"],
    ]);
  });

  it("does not leave an ended mission waiting for approval", () => {
    const model = activityLedgerFromMission(run({ status: "cancelled" }), [
      event(1, "run.started"),
      event(2, "approval.requested", { approval: { id: "approval-1", task_id: "task-1" } }),
      event(3, "run.cancelled", { reason: "Stopped" }),
    ]);
    expect(model).toMatchObject({ status: "cancelled", attentionCount: 0 });
    expect(model.entries.filter((entry) => entry.status === "active")).toHaveLength(0);
  });

  const states = (events: RunEvent[], status: "running" | "complete" | "failed" = "running") =>
    Object.fromEntries(activityLedgerFromMission(run({ status }), events).entries.map((entry) => [entry.sourceEvent!.kind, entry.statusLabel]));

  it("ends a context compaction with its result", () => {
    const attempt = { task_id: "task-1", attempt: 1 };
    const started = event(1, "context.compaction_started", attempt);
    expect(states([started])).toEqual({ "context.compaction_started": "Running" });
    expect(states([started, event(2, "context.compacted", attempt)])).toEqual({ "context.compacted": "Completed" });
    expect(states([started, event(2, "context.compaction_failed", attempt)])).toEqual({ "context.compaction_failed": "Failed" });
  });

  it("follows one harness turn from its start to its end, and records what only happened once", () => {
    const turn = { harness_turn_id: "turn-1" };
    const events = [
      event(1, "harness.started", turn),
      event(2, "harness.turn_status", { ...turn, item_status: "running", title: "Turn status" }),
      event(3, "harness.status", { ...turn, payload: { phase: "running" } }),
      event(4, "harness.message_delta", { ...turn, delta: "Hi" }),
      event(5, "harness.usage", turn), event(6, "harness.checkpoint", turn), event(7, "harness.steered", turn),
      event(8, "harness.notice", { ...turn, title: "Codex request declined", payload: { severity: "warning" } }),
    ];
    const records = {
      "harness.status": "Recorded", "harness.message_delta": "Recorded", "harness.usage": "Recorded",
      "harness.checkpoint": "Recorded", "harness.steered": "Recorded", "harness.notice": "Recorded",
    };
    expect(states(events)).toEqual({ ...records, "harness.turn_status": "Running" });
    expect(states([...events, event(9, "harness.completed", turn)])).toEqual({ ...records, "harness.completed": "Completed" });
    expect(states([...events, event(9, "harness.interrupted", turn)])["harness.interrupted"]).toBe("Interrupted");
    expect(states([...events, event(9, "harness.error", turn)])["harness.error"]).toBe("Failed");
  });

  it("shows waiting work as queued and leaves nothing running once the mission has ended", () => {
    const events = [event(1, "run.queued"), event(2, "task.retry_scheduled", { task_id: "task-1" }), event(3, "harness.started", { harness_turn_id: "turn-1" })];
    expect(states(events)).toEqual({ "run.queued": "Queued", "task.retry_scheduled": "Queued", "harness.started": "Running" });
    expect(new Set(Object.values(states(events, "complete")))).toEqual(new Set(["Completed"]));
    expect(new Set(Object.values(states(events, "failed")))).toEqual(new Set(["Interrupted"]));
  });
});
