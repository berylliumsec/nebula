import type { AgentRunSummary, RunEvent, ToolArtifactReference } from "../api/types";
import type { HarnessActivityItem } from "../pages/harnessActivity";
import { formatMcpToolLabel, isConnectedMcpServer, mcpToolLabel } from "../mcpTools";
import { sshToolHost } from "../sshTools";

export type ActivityLedgerStatus =
  | "queued"
  | "active"
  | "complete"
  | "attention"
  | "failed"
  | "cancelled";

export type ActivityLedgerPhaseKey =
  | "planning"
  | "research"
  | "execution"
  | "changes"
  | "delegation"
  | "outputs"
  | "verification"
  | "activity";

export interface ActivityLedgerOutput {
  label: string;
  content: string;
}

export interface ActivityLedgerEntry {
  id: string;
  source: "harness" | "native" | "mission";
  phase: ActivityLedgerPhaseKey;
  status: ActivityLedgerStatus;
  statusLabel?: string;
  label: string;
  summary?: string;
  brief?: string;
  occurredAt?: string;
  sequence: number;
  kind?: string;
  countsAsAction: boolean;
  artifactIds: string[];
  evidenceIds: string[];
  outputs: ActivityLedgerOutput[];
  payload: Record<string, unknown>;
  usageLabel?: string;
  /** Keep this settled entry visible in the compact summary (e.g. a command cancelled before it started). */
  pinned?: boolean;
  sourceItem?: HarnessActivityItem;
  sourceTool?: NativeActivitySource;
  sourceEvent?: RunEvent;
}

export interface ActivityLedgerPhase {
  key: string;
  label: string;
  status: ActivityLedgerStatus;
  completed: number;
  total: number;
}

export interface ActivityLedgerViewModel {
  title: string;
  status: ActivityLedgerStatus;
  entries: ActivityLedgerEntry[];
  phases: ActivityLedgerPhase[];
  currentAction?: string;
  actionCount: number;
  attentionCount: number;
  artifactCount: number;
  durationMs?: number;
  completedTasks?: number;
  totalTasks?: number;
}

export interface NativeActivitySource {
  assistantId: string;
  toolCallId: string;
  capability: string;
  /** Readable identity Core sends for a brokered MCP call. */
  displayName?: string;
  arguments?: Record<string, unknown>;
  status: string;
  summary?: string;
  evidenceIds: string[];
  resultArtifactId?: string;
  artifacts: ToolArtifactReference[];
  receipt?: Record<string, unknown>;
}

const PHASE_LABELS: Record<ActivityLedgerPhaseKey, string> = {
  planning: "Planning and analysis",
  research: "Research",
  execution: "Tools and execution",
  changes: "Workspace changes",
  delegation: "Delegated work",
  outputs: "Recorded outputs",
  verification: "Verification and recovery",
  activity: "Activity",
};

const PHASE_ORDER: ActivityLedgerPhaseKey[] = [
  "planning",
  "research",
  "execution",
  "changes",
  "delegation",
  "outputs",
  "verification",
  "activity",
];

const INTERNAL_LABELS = new Set([
  "item upsert",
  "item_upsert",
  "tool",
  "notice",
  "reasoning",
  "commentary",
  "output delta",
  "output_delta",
  "tool started",
  "tool_started",
  "tool completed",
  "tool_completed",
]);

const ACTIVE_STATUSES = new Set(["running", "streaming", "in_progress", "started", "planning", "connecting", "cancelling"]);
const COMPLETE_STATUSES = new Set(["complete", "completed", "success", "succeeded", "verified", "resolved", "recorded"]);
const ATTENTION_STATUSES = new Set(["waiting_approval", "waiting_input", "blocked", "paused", "warning"]);
const FAILED_STATUSES = new Set(["failed", "error", "interrupted", "verification_failed"]);
const CANCELLED_STATUSES = new Set(["cancelled", "canceled", "declined", "denied", "expired"]);

export function normalizeActivityStatus(status: string | undefined): ActivityLedgerStatus {
  const normalized = (status ?? "").toLowerCase().replaceAll("-", "_");
  if (COMPLETE_STATUSES.has(normalized)) return "complete";
  if (ATTENTION_STATUSES.has(normalized)) return "attention";
  if (FAILED_STATUSES.has(normalized)) return "failed";
  if (CANCELLED_STATUSES.has(normalized)) return "cancelled";
  if (normalized === "queued" || normalized === "pending") return "queued";
  return ACTIVE_STATUSES.has(normalized) || !normalized ? "active" : "active";
}

function sourceStatusLabel(status: string | undefined): string | undefined {
  if (!status) return undefined;
  switch (status.toLowerCase().replaceAll("-", "_")) {
    case "waiting_approval": return "Waiting for approval";
    case "waiting_input": return "Waiting for input";
    case "in_progress": return "In progress";
    case "streaming": return "Streaming";
    case "interrupted": return "Interrupted";
    case "verification_failed": return "Verification failed";
    case "cancelled":
    case "canceled": return "Cancelled";
    case "completed":
    case "complete":
    case "success": return "Completed";
    case "running": return "Running";
    case "blocked": return "Blocked";
    case "failed":
    case "error": return "Failed";
    default: return status.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
  }
}

function phaseForKind(kind: string | undefined, type = ""): ActivityLedgerPhaseKey {
  switch (kind) {
    case "reasoning":
    case "plan":
    case "goal":
    case "mode": return "planning";
    case "web_search":
    case "browser": return "research";
    case "command":
    case "tool":
    case "skill":
    case "image": return "execution";
    case "file_change": return "changes";
    case "subagent": return "delegation";
    case "review":
    case "hook":
    case "compaction": return "verification";
  }
  if (/^(finding|evidence)\./.test(type)) return "outputs";
  if (/^(approval)\./.test(type) || /(failed|blocked|cancelled|interrupted)/.test(type)) return "verification";
  if (/^(tool)\./.test(type)) return "execution";
  if (/^(task|stage|agent)\./.test(type)) return "execution";
  if (/^(run)\./.test(type)) return "planning";
  return "activity";
}

function firstSentence(value: string | undefined): string | undefined {
  const line = value?.split(/\r?\n/)
    .map((part) => part.trim())
    .filter((part) => part && !part.startsWith("```") && !/^(summary|result|activity):?$/i.test(part.replaceAll(/[*_#`]/g, "")))
    .map((part) => part.replace(/^[-*+]\s+/, "").replace(/^#+\s*/, "").replaceAll(/[*_`]/g, ""))
    .find(Boolean);
  const compact = line?.replaceAll(/\s+/g, " ").trim();
  if (!compact) return undefined;
  const match = compact.match(/^.*?(?:[.!?](?:\s|$)|$)/);
  return (match?.[0] ?? compact).trim().slice(0, 240);
}

function meaningfulLabel(title: string | undefined, summary: string | undefined, phase: ActivityLedgerPhaseKey): string {
  if (title === "wait_subagents" || title === "subagent.wait") return "Collect delegated reports";
  const sshHost = sshToolHost(title);
  if (sshHost) return `Command on ${sshHost}`;
  // An MCP tool keeps its exact upstream name, which is what the server's own
  // documentation calls it; only the runtime's routing prefix is dropped.
  const mcp = mcpToolLabel(title);
  if (mcp) return mcp;
  const cleanTitle = title?.replaceAll("_", " ").trim();
  if (cleanTitle && !INTERNAL_LABELS.has(cleanTitle.toLowerCase())) return cleanTitle;
  return firstSentence(summary) ?? PHASE_LABELS[phase];
}

/** Keep protocol lifecycle labels in the audit, not in the main progress line. */
function currentActionLabel(entry: ActivityLedgerEntry | undefined, goalStep: string | undefined): string | undefined {
  if (!entry) return goalStep;
  if (entry.status === "attention") return entry.label;
  const identity = [entry.label, entry.sourceItem?.title].filter(Boolean).join(" ");
  if (/(?:subagent[./_-]wait|wait[_-]?subagents)/i.test(identity)) return "Waiting for delegated agents";
  if (/\b(?:MCP|Harness)\b.*\btool (?:started|completed)\b/i.test(entry.label)
    || /\b(?:item upsert|output delta)\b/i.test(entry.label)) {
    return goalStep || PHASE_LABELS[entry.phase];
  }
  return entry.label || goalStep;
}

function harnessUsageLabel(item: HarnessActivityItem): string | undefined {
  if (!item.usage?.totalTokens) return undefined;
  const parts = [`${item.usage.totalTokens.toLocaleString()} tokens`];
  if (item.usage.durationMs) parts.push(`${(item.usage.durationMs / 1000).toFixed(1)}s`);
  return parts.join(" · ");
}

export function harnessLedgerEntries(items: HarnessActivityItem[]): ActivityLedgerEntry[] {
  return items.map((item) => {
    const phase = phaseForKind(item.kind, item.type);
    const commentary = item.streams.commentary;
    const reasoningSummary = item.streams.reasoning_summary;
    const summary = commentary || reasoningSummary || item.summary;
    // Core sends the readable identity for a call it brokers; a harness names
    // the server separately from the tool it reached.
    const displayName = typeof item.payload.display_name === "string" ? item.payload.display_name.trim() : "";
    const label = displayName
      || (item.kind === "tool" && item.title && isConnectedMcpServer(item.serverId)
        ? formatMcpToolLabel(item.serverId, item.title)
        : meaningfulLabel(item.title, summary, phase));
    return {
      id: item.key,
      source: "harness" as const,
      phase,
      status: normalizeActivityStatus(item.status),
      statusLabel: sourceStatusLabel(item.status),
      label,
      summary,
      brief: firstSentence(summary),
      occurredAt: item.occurredAt,
      sequence: item.sequence,
      kind: item.kind,
      countsAsAction: Boolean(item.kind && !["reasoning", "plan", "goal", "mode", "hook", "compaction"].includes(item.kind)),
      artifactIds: item.artifactIds,
      evidenceIds: [],
      outputs: Object.entries(item.streams)
        .filter(([stream]) => stream !== "reasoning_summary" && stream !== "commentary")
        .map(([label, content]) => ({ label, content })),
      payload: item.payload,
      usageLabel: harnessUsageLabel(item),
      sourceItem: item,
    };
  });
}

/** The command a call runs, as one short line: what the operator wants to see while it runs. */
function commandText(args: Record<string, unknown> | undefined): string | undefined {
  const raw = args?.command ?? args?.cmd;
  const text = Array.isArray(raw) ? raw.filter((part) => typeof part === "string").join(" ") : typeof raw === "string" ? raw : "";
  const line = text.split(/\r?\n/).map((part) => part.trim()).find(Boolean);
  if (!line) return undefined;
  return line.length > 120 ? `${line.slice(0, 119)}…` : line;
}

function nativeToolLabel(item: NativeActivitySource): string {
  if (item.capability === "wait_subagents") return "Collect delegated reports";
  if (item.capability === "web.search") return "Web search";
  const command = commandText(item.arguments);
  if (command) {
    const host = sshToolHost(item.capability);
    return host ? `${command} · ${host}` : command;
  }
  const displayName = item.displayName?.trim();
  if (sshToolHost(item.capability) || !displayName || displayName.toLowerCase() === "command runtime") {
    return meaningfulLabel(item.capability, item.summary, "execution");
  }
  return displayName;
}

/** Keep older saved provider waits readable without changing their receipts. */
export function delegatedWaitSummary(summary: string): string {
  return /^Waiting for (?:\d+ )?subagents? to report\.?$/.test(summary.trim())
    ? "Waiting for delegated work."
    : summary;
}

/** Core's result text for a Host command the operator cancelled while it waited in line. */
export const HOST_COMMAND_CANCELLED_WHILE_QUEUED = /cancelled by the operator while queued/i;

export function nativeLedgerEntries(items: NativeActivitySource[]): ActivityLedgerEntry[] {
  return items.map((item, index) => {
    const summary = item.capability === "wait_subagents" && item.summary
      ? delegatedWaitSummary(item.summary)
      : item.summary;
    const cancelledWhileQueued = Boolean(summary && HOST_COMMAND_CANCELLED_WHILE_QUEUED.test(summary))
      && !ACTIVE_STATUSES.has((item.status ?? "").toLowerCase()) && item.status !== "queued";
    return {
      id: `native:${item.toolCallId}`,
      source: "native" as const,
      // Research reads next to harness web search, which already files here.
      phase: item.capability === "web.search" ? "research" : item.capability === "wait_subagents" ? "delegation" : "execution",
      status: cancelledWhileQueued ? "cancelled" : normalizeActivityStatus(item.status),
      statusLabel: cancelledWhileQueued ? "Cancelled before start" : sourceStatusLabel(item.status),
      label: nativeToolLabel(item),
      summary,
      brief: cancelledWhileQueued ? "Cancelled by the operator while queued; it never started." : firstSentence(summary),
      ...(cancelledWhileQueued ? { pinned: true } : {}),
      sequence: index,
      kind: "tool",
      countsAsAction: true,
      artifactIds: [...new Set([
        ...item.artifacts.map((artifact) => artifact.artifactId),
        ...(item.resultArtifactId ? [item.resultArtifactId] : []),
      ])],
      evidenceIds: item.evidenceIds,
      outputs: [],
      payload: item.receipt ?? {},
      sourceTool: item,
    };
  });
}

function missionHarnessFields(event: RunEvent): Record<string, unknown> {
  const payload = event.payload;
  const nested = payload.payload;
  return {
    ...payload,
    payload: nested && typeof nested === "object" && !Array.isArray(nested) ? nested : {},
  };
}

/** Harness events that record one moment. The turn's own state is in `harness.turn_status` and its end. */
const HARNESS_RECORDS = new Set(["checkpoint", "message_delta", "notice", "status", "steered", "usage"]);
/** Harness events about the turn as a whole: each new one replaces the state the last one gave. */
const HARNESS_TURN_KINDS = new Set(["started", "turn_status", "completed", "interrupted", "error"]);

/** The status a Core mission event kind states by itself; undefined while its work continues. */
function missionKindStatus(kind: string): string | undefined {
  const name = kind.slice(kind.lastIndexOf(".") + 1);
  if (kind.startsWith("harness.") && HARNESS_RECORDS.has(name)) return "recorded";
  switch (name) {
    case "queued":
    case "recovery_queued":
    case "approval_resume_queued":
    case "retry_scheduled":
    case "scheduled_start_deferred": return "queued";
    case "stop_requested": return "cancelling";
    case "created":
    case "updated":
    case "notice": return "recorded";
    case "complete":
    case "completed":
    case "compacted":
    case "item_completed":
    case "tool_completed":
    case "verified":
    case "resolved":
    case "effect_reconciled":
    case "recovery_finished":
    case "recurrence_scheduled": return "completed";
    case "verification_failed": return "verification_failed";
    case "failed":
    case "error":
    case "compaction_failed":
    case "recurrence_failed": return "failed";
    case "interrupted": return "interrupted";
    case "blocked": return "blocked";
    case "cancelled": return "cancelled";
    case "denied": return "denied";
    case "expired": return "expired";
    default: return undefined;
  }
}

const WAITING_APPROVAL_KIND = /^approval\.requested$|\.waiting_approval$|^harness\.approval/;

/** The status one Core mission event reports. */
export function missionEventStatus(kind: string, fields: Record<string, unknown>): string {
  if (typeof fields.item_status === "string") return fields.item_status;
  // Harness notices carry their severity in the nested payload.
  const nested = fields.payload && typeof fields.payload === "object" ? fields.payload as Record<string, unknown> : {};
  const severity = [fields.severity, nested.severity].find((value): value is string => typeof value === "string")?.toLowerCase();
  const own = missionKindStatus(kind);
  if (own && own !== "recorded") return own;
  if (severity === "error" || severity === "critical") return "failed";
  // A past warning needs no decision, so it does not count as waiting for the operator.
  if (severity === "warning" && !own) return "warning";
  return own ?? (WAITING_APPROVAL_KIND.test(kind) ? "waiting_approval" : "running");
}

/** Core nests the new record in `approval.requested` and `tool.proposed`; later events name only its id. */
function missionRecordFields(event: RunEvent, fields: Record<string, unknown>): Record<string, unknown> {
  const [key, idKey] = event.kind.startsWith("approval.") ? ["approval", "approval_id"] : ["tool_call", "tool_call_id"];
  const record = fields[key];
  if (!record || typeof record !== "object") return fields;
  const { id, task_id: taskId } = record as Record<string, unknown>;
  return { [idKey]: id, ...(event.kind.startsWith("approval.") ? { task_id: taskId } : {}), ...fields };
}

function missionEventIdentity(event: RunEvent, fields: Record<string, unknown>, harnessTurnId: string, itemId: string | undefined): string {
  if (event.kind.startsWith("harness.") && itemId) return `mission:harness:${harnessTurnId}:${itemId}`;
  if (event.kind.startsWith("harness.") && HARNESS_TURN_KINDS.has(event.kind.slice("harness.".length))) return `mission:harness-turn:${harnessTurnId}`;
  const prefix = event.kind.split(".")[0] ?? "activity";
  // An approval names its task too, and one task can ask more than once.
  if (prefix === "approval" && typeof fields.approval_id === "string") return `mission:approval:${fields.approval_id}`;
  for (const key of ["task_id", "tool_call_id", "approval_id", "finding_id", "evidence_id", "stage_id"]) {
    const value = fields[key];
    if (typeof value === "string" && value) return `mission:${prefix}:${value}`;
  }
  return `mission:${event.id}`;
}

export function missionLedgerEntries(events: RunEvent[]): ActivityLedgerEntry[] {
  const byIdentity = new Map<string, ActivityLedgerEntry>();
  const approvalByTask = new Map<unknown, unknown>();
  const settle = (rawStatus: string, matches: (entry: ActivityLedgerEntry) => boolean) => {
    for (const [identity, entry] of byIdentity) {
      if (["queued", "active", "attention"].includes(entry.status) && matches(entry)) {
        byIdentity.set(identity, { ...entry, status: normalizeActivityStatus(rawStatus), statusLabel: sourceStatusLabel(rawStatus) });
      }
    }
  };
  for (const event of [...events].sort((left, right) => left.sequence - right.sequence)) {
    const fields = missionRecordFields(event, missionHarnessFields(event));
    if (event.kind === "approval.requested") approvalByTask.set(fields.task_id, fields.approval_id);
    // The mission graph confirms a decision with the task id alone.
    else if (event.kind === "approval.resolved") fields.approval_id ??= approvalByTask.get(fields.task_id);
    if (event.kind.startsWith("run.")) {
      // A run is in one state at a time, so its next event ends the last one.
      settle("completed", (entry) => Boolean(entry.sourceEvent?.kind.startsWith("run.")));
      // Core retires the open approvals of an ended run without an event each.
      if (/^run\.(completed|failed|cancelled)$/.test(event.kind)) {
        settle("cancelled", (entry) => WAITING_APPROVAL_KIND.test(entry.sourceEvent?.kind ?? ""));
      }
    }
    if ((event.kind === "approval.resolved" || event.kind === "approval.expired") && fields.approval_id) {
      // A harness shows the same request as its own item.
      settle(event.kind === "approval.expired" ? "expired" : "completed", (entry) => entry.status === "attention" && entry.sourceEvent?.payload.approval_id === fields.approval_id);
    }
    const harness = event.kind.startsWith("harness.");
    const kind = typeof fields.item_kind === "string" ? fields.item_kind : undefined;
    const itemId = typeof fields.item_id === "string" ? fields.item_id : undefined;
    const harnessTurnId = typeof fields.harness_turn_id === "string" ? fields.harness_turn_id : "turn";
    const phase = phaseForKind(kind, event.kind);
    const rawTitle = typeof fields.title === "string" ? fields.title : undefined;
    const rawSummary = typeof fields.summary === "string" ? fields.summary : event.summary;
    const delta = typeof fields.delta === "string" ? fields.delta : undefined;
    const stream = typeof fields.stream === "string" ? fields.stream : "output";
    const rawStatus = missionEventStatus(event.kind, fields);
    const status = normalizeActivityStatus(rawStatus);
    const identity = missionEventIdentity(event, fields, harnessTurnId, itemId);
    const existing = byIdentity.get(identity);
    const nestedPayload = fields.payload && typeof fields.payload === "object" && !Array.isArray(fields.payload)
      ? fields.payload as Record<string, unknown>
      : {};
    const artifactIds = Array.isArray(fields.artifact_ids)
      ? fields.artifact_ids.filter((id): id is string => typeof id === "string")
      : [];
    const next: ActivityLedgerEntry = {
      id: identity,
      source: "mission",
      phase,
      status,
      statusLabel: sourceStatusLabel(rawStatus),
      label: meaningfulLabel(rawTitle, rawSummary, phase),
      summary: rawSummary,
      brief: firstSentence(rawSummary),
      occurredAt: event.occurredAt,
      sequence: event.sequence,
      kind,
      countsAsAction: harness
        ? Boolean(kind && !["reasoning", "plan", "goal", "mode", "hook", "compaction"].includes(kind))
        : !event.kind.startsWith("run.") && event.kind !== "system.notice",
      artifactIds: [...new Set([...(existing?.artifactIds ?? []), ...artifactIds])],
      evidenceIds: [],
      outputs: [
        ...(existing?.outputs ?? []),
        ...(delta ? [{ label: stream, content: delta }] : []),
      ],
      payload: { ...(existing?.payload ?? {}), ...nestedPayload },
      sourceEvent: event,
    };
    byIdentity.set(identity, next);
  }
  return [...byIdentity.values()].sort((left, right) => left.sequence - right.sequence);
}

function overallStatus(value: string, entries: ActivityLedgerEntry[]): ActivityLedgerStatus {
  const normalized = normalizeActivityStatus(value);
  if (["complete", "failed", "cancelled"].includes(normalized)) return normalized;
  if (entries.some((entry) => entry.status === "attention")) return "attention";
  if (entries.some((entry) => entry.status === "active")) return "active";
  if (entries.some((entry) => entry.status === "failed")) return "attention";
  return normalized;
}

function phaseStatus(entries: ActivityLedgerEntry[]): ActivityLedgerStatus {
  if (entries.some((entry) => entry.status === "failed")) return "failed";
  if (entries.some((entry) => entry.status === "attention")) return "attention";
  if (entries.some((entry) => entry.status === "active")) return "active";
  if (entries.some((entry) => entry.status === "queued")) return "queued";
  if (entries.some((entry) => entry.status === "cancelled")) return "cancelled";
  return "complete";
}

function explicitPlanPhases(items: HarnessActivityItem[]): ActivityLedgerPhase[] {
  const latest = [...items].reverse().find((item) => item.plan?.length)?.plan;
  if (!latest?.length) return [];
  return latest.map((entry) => ({
    key: `plan:${entry.id}`,
    label: entry.title,
    status: normalizeActivityStatus(entry.status),
    completed: entry.status === "completed" ? 1 : 0,
    total: 1,
  }));
}

function missionStagePhases(run: AgentRunSummary | undefined, entries: ActivityLedgerEntry[]): ActivityLedgerPhase[] {
  if (!run?.stages?.length) return [];
  const completedStages = entries.filter((entry) => entry.sourceEvent?.kind === "stage.completed").length;
  const allComplete = run.status === "complete";
  return run.stages.map((stage, index) => {
    const completed = allComplete || index < completedStages;
    const active = !completed && run.status === "running" && index === Math.min(completedStages, run.stages!.length - 1);
    return {
      key: `stage:${index}`,
      label: stage.title,
      status: completed ? "complete" : active ? "active" : run.status === "failed" && index === completedStages ? "failed" : "queued",
      completed: completed ? 1 : 0,
      total: 1,
    };
  });
}

export function buildActivityLedger(options: {
  title: string;
  status: string;
  entries: ActivityLedgerEntry[];
  harnessItems?: HarnessActivityItem[];
  run?: AgentRunSummary;
}): ActivityLedgerViewModel {
  const uniqueEntries = [...new Map(options.entries.map((entry) => [entry.id, entry])).values()]
    .sort((left, right) => left.sequence - right.sequence);
  const explicitPhases = options.harnessItems ? explicitPlanPhases(options.harnessItems) : missionStagePhases(options.run, uniqueEntries);
  const phases = explicitPhases.length ? explicitPhases : PHASE_ORDER.flatMap((key) => {
    const entries = uniqueEntries.filter((entry) => entry.phase === key && (entry.countsAsAction || key === "planning" || entry.status !== "complete"));
    if (!entries.length) return [];
    return [{
      key,
      label: PHASE_LABELS[key],
      status: phaseStatus(entries),
      completed: entries.filter((entry) => entry.status === "complete").length,
      total: entries.length,
    }];
  });
  const newestFirst = [...uniqueEntries].reverse();
  const current = newestFirst.find((entry) => entry.status === "attention")
    ?? newestFirst.find((entry) => entry.status === "active" || entry.status === "failed" || entry.countsAsAction || entry.summary);
  const goal = options.harnessItems
    ? [...options.harnessItems].reverse().find((item) => item.goal?.currentStep || item.goal?.objective)?.goal
    : undefined;
  const artifacts = new Set(uniqueEntries.flatMap((entry) => [...entry.artifactIds, ...entry.evidenceIds]));
  const occurred = uniqueEntries.map((entry) => entry.occurredAt ? Date.parse(entry.occurredAt) : Number.NaN).filter(Number.isFinite);
  const usageDuration = options.harnessItems?.reduce((maximum, item) => Math.max(maximum, item.usage?.durationMs ?? 0), 0) ?? 0;
  const timestampDuration = occurred.length > 1 ? Math.max(...occurred) - Math.min(...occurred) : 0;
  return {
    title: options.title,
    status: overallStatus(options.status, uniqueEntries),
    entries: [...uniqueEntries].reverse(),
    phases,
    currentAction: currentActionLabel(current, goal?.currentStep || goal?.objective),
    actionCount: uniqueEntries.filter((entry) => entry.countsAsAction).length,
    attentionCount: uniqueEntries.filter((entry) => ["attention", "failed"].includes(entry.status)).length,
    artifactCount: artifacts.size,
    durationMs: usageDuration || timestampDuration || undefined,
    completedTasks: options.run?.completedTasks,
    totalTasks: options.run?.totalTasks,
  };
}

export function activityLedgerFromHarness(title: string, status: string, items: HarnessActivityItem[]): ActivityLedgerViewModel {
  return buildActivityLedger({ title, status, entries: harnessLedgerEntries(items), harnessItems: items });
}

export function activityLedgerFromNative(title: string, status: string, items: NativeActivitySource[]): ActivityLedgerViewModel {
  return buildActivityLedger({ title, status, entries: nativeLedgerEntries(items) });
}

/** Nothing runs or waits in line once the mission has ended, even where Core records no end for that step. */
function settledEntries(run: AgentRunSummary, entries: ActivityLedgerEntry[]): ActivityLedgerEntry[] {
  const end = run.status === "complete" ? "completed" : run.status === "failed" ? "interrupted" : run.status === "cancelled" ? "cancelled" : undefined;
  if (!end) return entries;
  return entries.map((entry) => entry.status === "active" || entry.status === "queued"
    ? { ...entry, status: normalizeActivityStatus(end), statusLabel: sourceStatusLabel(end) } : entry);
}

export function activityLedgerFromMission(run: AgentRunSummary, events: RunEvent[]): ActivityLedgerViewModel {
  return buildActivityLedger({ title: "Mission activity", status: run.status, entries: settledEntries(run, missionLedgerEntries(events)), run });
}

export function activityLedgerStatusLabel(status: ActivityLedgerStatus): string {
  switch (status) {
    case "active": return "Running";
    case "complete": return "Completed";
    case "attention": return "Attention needed";
    case "failed": return "Failed";
    case "cancelled": return "Cancelled";
    case "queued": return "Queued";
  }
}
