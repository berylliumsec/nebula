import type { HarnessPlanEntry } from "../api/types";
import { reasoningSummaryState, reasoningSummaryText, type HarnessActivityItem } from "../pages/harnessActivity";
import { harnessLedgerEntries, type ActivityLedgerEntry } from "./activityLedgerModel";

/** What a thought's text is, as the model's route reported it. */
export type ThoughtVisibility = "summary" | "raw" | "hidden";

export type WorkEntry =
  | {
    kind: "thought";
    key: string;
    text?: string;
    visibility?: ThoughtVisibility;
    durationMs?: number;
    tokens?: number;
    /** Still streaming or waiting for its text. */
    active?: boolean;
    /** Text that streamed before the harness replaced it with a different final summary. */
    earlierText?: string;
    /** Core saved a shortened copy of this thought. */
    truncated?: boolean;
  }
  | { kind: "update"; key: string; text: string; active?: boolean }
  | { kind: "action"; key: string; entry: ActivityLedgerEntry; durationMs?: number };

/** One model response of a provider turn, as Core saves it in message metadata. */
export interface ProviderWorkStep {
  step: number;
  startedAt?: string;
  endedAt?: string;
  thoughtChars: number;
  progressChars: number;
  toolCallIds: string[];
  visibility?: ThoughtVisibility;
  reasoningTokens?: number;
}

/** Text the browser saw stream for a provider turn, in arrival order. */
export interface LiveWorkSegment {
  kind: "thought" | "update";
  /** UTF-16 code units of the message's reasoning or content. */
  chars: number;
  /** How many of the turn's tool calls had started when it began. */
  afterTools: number;
}

const VISIBILITIES = new Set<string>(["summary", "raw", "hidden"]);

function finiteCount(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

export function parseWorkSteps(value: unknown): ProviderWorkStep[] | undefined {
  if (!Array.isArray(value) || !value.length) return undefined;
  const steps: ProviderWorkStep[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== "object") continue;
    const item = raw as Record<string, unknown>;
    steps.push({
      step: finiteCount(item.step),
      startedAt: typeof item.started_at === "string" ? item.started_at : undefined,
      endedAt: typeof item.ended_at === "string" ? item.ended_at : undefined,
      thoughtChars: finiteCount(item.thought_chars),
      progressChars: finiteCount(item.progress_chars),
      toolCallIds: Array.isArray(item.tool_call_ids) ? item.tool_call_ids.filter((id): id is string => typeof id === "string") : [],
      visibility: typeof item.visibility === "string" && VISIBILITIES.has(item.visibility) ? item.visibility as ThoughtVisibility : undefined,
      reasoningTokens: finiteCount(item.reasoning_tokens) || undefined,
    });
  }
  return steps.length ? steps : undefined;
}

function durationBetween(start?: string, end?: string): number | undefined {
  if (!start || !end) return undefined;
  const value = Date.parse(end) - Date.parse(start);
  return Number.isFinite(value) && value >= 0 ? value : undefined;
}

/**
 * Cut a blank-line-joined text into the pieces the steps say they wrote.
 * Core keeps a long turn's closing thoughts and drops its opening, so the
 * pieces are aligned from the end; a piece cut off at the start is marked.
 */
function slicePieces(text: string, lengths: number[]): Array<string | undefined> {
  const nonEmpty = lengths.filter((length) => length > 0);
  const expected = nonEmpty.reduce((sum, length) => sum + length, 0) + Math.max(0, nonEmpty.length - 1) * 2;
  let offset = text.length - expected;
  return lengths.map((length) => {
    if (length <= 0) return undefined;
    const start = offset;
    offset += length + 2;
    if (start + length <= 0) return undefined;
    return text.slice(Math.max(0, start), start + length);
  });
}

/** Provider turn timeline from Core's saved work steps. */
export function providerWorkEntriesFromSteps(options: {
  steps: ProviderWorkStep[];
  reasoning?: string;
  progress?: string;
  actions: ActivityLedgerEntry[];
}): WorkEntry[] {
  const { steps, actions } = options;
  const thoughts = options.reasoning !== undefined
    ? slicePieces(options.reasoning, steps.map((step) => step.thoughtChars))
    : steps.map(() => undefined);
  const updates = options.progress
    ? slicePieces(options.progress, steps.map((step) => step.progressChars))
    : steps.map(() => undefined);
  const byCallId = new Map(actions.map((entry) => [entry.sourceTool?.toolCallId, entry]));
  const used = new Set<string>();
  const entries: WorkEntry[] = [];
  steps.forEach((step, index) => {
    const durationMs = durationBetween(step.startedAt, step.endedAt);
    if (step.thoughtChars > 0 || step.visibility === "hidden" || step.reasoningTokens) {
      const text = thoughts[index]?.trim();
      entries.push({
        kind: "thought",
        key: `step:${index}:thought`,
        text: text || undefined,
        visibility: step.thoughtChars > 0 ? step.visibility : "hidden",
        durationMs,
        tokens: step.reasoningTokens,
      });
    }
    const update = updates[index]?.trim();
    if (update) entries.push({ kind: "update", key: `step:${index}:update`, text: update });
    for (const id of step.toolCallIds) {
      const entry = byCallId.get(id);
      if (!entry || used.has(entry.id)) continue;
      used.add(entry.id);
      entries.push({ kind: "action", key: entry.id, entry });
    }
  });
  // A tool call Core ran but whose step was not recorded still belongs here.
  for (const entry of actions) {
    if (!used.has(entry.id)) entries.push({ kind: "action", key: entry.id, entry });
  }
  return entries;
}

/** Provider turn timeline while it streams, from the order text and tools arrived. */
export function providerWorkEntriesLive(options: {
  segments: LiveWorkSegment[];
  reasoning: string;
  progress: string;
  actions: ActivityLedgerEntry[];
  active: boolean;
}): WorkEntry[] {
  const entries: WorkEntry[] = [];
  const offsets = { thought: 0, update: 0 };
  let toolIndex = 0;
  const pushTools = (until: number) => {
    while (toolIndex < Math.min(until, options.actions.length)) {
      const entry = options.actions[toolIndex++];
      entries.push({ kind: "action", key: entry.id, entry });
    }
  };
  options.segments.forEach((segment, index) => {
    pushTools(segment.afterTools);
    const source = segment.kind === "thought" ? options.reasoning : options.progress;
    const start = offsets[segment.kind];
    offsets[segment.kind] += segment.chars;
    const text = source.slice(start, start + segment.chars).trim();
    if (!text) return;
    const last = index === options.segments.length - 1;
    entries.push(segment.kind === "thought"
      ? { kind: "thought", key: `live:${index}`, text, active: options.active && last }
      : { kind: "update", key: `live:${index}`, text, active: options.active && last });
  });
  pushTools(options.actions.length);
  return entries;
}

/** Saved provider turn without step records (older Core): one thought, one update, then tools. */
export function providerWorkEntriesFlat(options: {
  reasoning?: string;
  reasoningAvailable?: boolean;
  progress?: string;
  actions: ActivityLedgerEntry[];
  active?: boolean;
}): WorkEntry[] {
  const entries: WorkEntry[] = [];
  const thought = options.reasoning?.trim();
  if (thought || options.reasoningAvailable) {
    entries.push({ kind: "thought", key: "flat:thought", text: thought || undefined, active: options.active && !options.progress && !options.actions.length });
  }
  const progress = options.progress?.trim();
  if (progress) entries.push({ kind: "update", key: "flat:update", text: progress, active: options.active });
  for (const entry of options.actions) entries.push({ kind: "action", key: entry.id, entry });
  return entries;
}

const HIDDEN_KINDS = new Set(["plan", "goal", "mode"]);

/** Harness turn timeline from its ordered activity items. */
export function harnessWorkEntries(items: HarnessActivityItem[]): WorkEntry[] {
  const ledger = new Map(harnessLedgerEntries(items).map((entry) => [entry.id, entry]));
  const entries: WorkEntry[] = [];
  for (const item of items) {
    if (item.kind && HIDDEN_KINDS.has(item.kind)) continue;
    const commentary = item.streams.commentary?.trim();
    const active = ["running", "streaming", "pending", "in_progress", "started"].includes(item.status ?? "");
    if (commentary) {
      entries.push({ kind: "update", key: item.key, text: commentary, active });
      continue;
    }
    const state = reasoningSummaryState(item);
    if (item.kind === "reasoning" || state !== undefined) {
      const text = reasoningSummaryText(item)?.trim();
      const earlier = item.payload.reasoning_streamed_text;
      entries.push({
        kind: "thought",
        key: item.key,
        text: text || undefined,
        visibility: state === "not_provided" || (!text && !active) ? "hidden" : item.vendor === "grok_acp" ? "raw" : "summary",
        durationMs: active ? undefined : durationBetween(item.startedAt, item.occurredAt),
        tokens: item.usage?.reasoningTokens || undefined,
        active: active || state === "pending",
        earlierText: typeof earlier === "string" && earlier.trim() && earlier.trim() !== text ? earlier : undefined,
        truncated: item.payload.reasoning_summary_truncated === true || Boolean(text?.includes("…[truncated]")) || undefined,
      });
      continue;
    }
    const entry = ledger.get(item.key);
    if (entry) entries.push({ kind: "action", key: item.key, entry, durationMs: active ? undefined : durationBetween(item.startedAt, item.occurredAt) });
  }
  return entries;
}

/** The newest plan a harness reported for the turn. */
export function harnessPlan(items: HarnessActivityItem[]): HarnessPlanEntry[] | undefined {
  for (let index = items.length - 1; index >= 0; index--) {
    const plan = items[index].plan;
    if (plan?.length) return plan;
  }
  return undefined;
}

export interface WorkCounts {
  thoughts: number;
  updates: number;
  actions: number;
  files: number;
  failed: number;
  thinkingTokens: number;
  thinkingMs: number;
}

export function workCounts(entries: WorkEntry[]): WorkCounts {
  const counts: WorkCounts = { thoughts: 0, updates: 0, actions: 0, files: 0, failed: 0, thinkingTokens: 0, thinkingMs: 0 };
  for (const entry of entries) {
    if (entry.kind === "thought") {
      counts.thoughts++;
      counts.thinkingTokens += entry.tokens ?? 0;
      counts.thinkingMs += entry.durationMs ?? 0;
    } else if (entry.kind === "update") counts.updates++;
    else {
      if (entry.entry.countsAsAction) counts.actions++;
      if (entry.entry.kind === "file_change") counts.files++;
      if (entry.entry.status === "failed") counts.failed++;
    }
  }
  return counts;
}

function plural(count: number, word: string): string {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

export function workCountsLabel(counts: WorkCounts): string {
  return [
    counts.thoughts ? plural(counts.thoughts, "thought") : "",
    counts.actions ? plural(counts.actions, "action") : "",
    counts.updates ? plural(counts.updates, "update") : "",
    counts.files ? `${plural(counts.files, "file")} changed` : "",
  ].filter(Boolean).join(" · ");
}

/** The line that says what the turn is doing right now. */
export function currentWorkLabel(entries: WorkEntry[]): string | undefined {
  for (let index = entries.length - 1; index >= 0; index--) {
    const entry = entries[index];
    if (entry.kind === "action" && entry.entry.status === "active") return entry.entry.label;
    if (entry.kind === "thought" && entry.active) return "Thinking";
    if (entry.kind === "update" && entry.active) return "Writing an update";
  }
  return undefined;
}

/** The newest thought or update to preview under the live header. */
export function latestPeek(entries: WorkEntry[]): { kind: "thought" | "update"; text: string; active: boolean; durationMs?: number } | undefined {
  for (let index = entries.length - 1; index >= 0; index--) {
    const entry = entries[index];
    if ((entry.kind === "thought" || entry.kind === "update") && entry.text) {
      return { kind: entry.kind, text: entry.text, active: Boolean(entry.active), durationMs: entry.kind === "thought" ? entry.durationMs : undefined };
    }
  }
  return undefined;
}

export function formatWorkDuration(ms: number | undefined): string | undefined {
  if (ms === undefined || !Number.isFinite(ms)) return undefined;
  if (ms < 1_000) return "<1s";
  if (ms < 60_000) return `${Math.round(ms / 1_000)}s`;
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1_000);
  return seconds ? `${minutes}m ${seconds}s` : `${minutes}m`;
}
