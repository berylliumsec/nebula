import { useEffect, useState, type ReactNode } from "react";
import type { ApiClient } from "../api/client";
import type { ChatMessage, ChatStreamEvent, HarnessActivityEvent, PersistedChatMessage } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { activityFromSavedResults } from "../pages/butlerThreadActivity";
import { splitSavedProgress } from "../pages/chatProgressContent";
import { isTimelineActivity, reduceHarnessActivity, type HarnessActivityItem } from "../pages/harnessActivity";
import { nativeLedgerEntries, type ActivityLedgerEntry, type NativeActivitySource } from "./activityLedgerModel";
import { WorkBlock, type WorkBlockPhase } from "./WorkBlock";
import {
  harnessPlan,
  harnessWorkEntries,
  parseWorkSteps,
  providerWorkEntriesFlat,
  providerWorkEntriesFromSteps,
  providerWorkEntriesLive,
  type LiveWorkSegment,
  type WorkEntry,
} from "./workTimeline";

/** What Butler's live stream has shown so far: its thinking and harness activity, in arrival order. */
export interface ButlerLiveWork {
  reasoning: string;
  segments: LiveWorkSegment[];
  toolIds: string[];
  items: HarnessActivityItem[];
}

const HARNESS_ACTIVITY = new Set(["turn_status", "item_upsert", "output_delta", "approval", "interaction", "checkpoint", "notice"]);

/** Advance Butler's live work from one stream event; unrelated events keep it unchanged. */
export function butlerLiveWork(current: ButlerLiveWork | undefined, event: ChatStreamEvent): ButlerLiveWork | undefined {
  const base: ButlerLiveWork = current ?? { reasoning: "", segments: [], toolIds: [], items: [] };
  if (event.type === "reasoning_delta" && event.delta) {
    const afterTools = base.toolIds.length;
    const last = base.segments.at(-1);
    const segments = last && last.kind === "thought" && last.afterTools === afterTools
      ? [...base.segments.slice(0, -1), { ...last, chars: last.chars + event.delta.length }]
      : [...base.segments, { kind: "thought" as const, chars: event.delta.length, afterTools }];
    return { ...base, reasoning: base.reasoning + event.delta, segments };
  }
  if (event.type === "tool_started" && !base.toolIds.includes(event.toolCallId)) {
    return { ...base, toolIds: [...base.toolIds, event.toolCallId] };
  }
  if (HARNESS_ACTIVITY.has(event.type)) {
    const activity = event as unknown as HarnessActivityEvent;
    if (!isTimelineActivity(activity)) return current;
    return { ...base, items: reduceHarnessActivity(base.items, activity, "butler-live") };
  }
  return current;
}

function ButlerEntryDetails({ entry }: { entry: ActivityLedgerEntry }) {
  if (!entry.summary && !entry.outputs.length) return null;
  return <div className="activity-ledger-entry-body">
    {entry.summary && entry.summary !== entry.label && <p>{entry.summary}</p>}
    {entry.outputs.map((output, index) => <div className="harness-output" key={`${output.label}-${index}`}><small>{output.label}</small><pre tabIndex={0}>{output.content}</pre></div>)}
  </div>;
}

/** Butler's work while it answers: thinking, harness activity and tool steps, above the streaming answer. */
export function ButlerLiveWorkBlock({ title, work, cards, phase, elapsed, nowLabel, liveStatus }: {
  title: string;
  work?: ButlerLiveWork;
  cards: NativeActivitySource[];
  phase: WorkBlockPhase;
  elapsed?: ReactNode;
  nowLabel?: string;
  liveStatus?: ReactNode;
}) {
  const entries: WorkEntry[] = work?.items.length
    ? harnessWorkEntries(work.items)
    : providerWorkEntriesLive({ segments: work?.segments ?? [], reasoning: work?.reasoning ?? "", progress: "", actions: nativeLedgerEntries(cards), active: true });
  return <WorkBlock title={title} phase={phase} entries={entries} plan={work ? harnessPlan(work.items) : undefined}
    elapsed={elapsed} nowLabel={nowLabel} liveStatus={liveStatus} renderEntryDetails={(entry) => <ButlerEntryDetails entry={entry} />} />;
}

function persisted(message: ChatMessage): Partial<PersistedChatMessage> {
  return message as Partial<PersistedChatMessage>;
}

/** A saved Butler answer's text without the progress prose its work timeline shows. */
export function butlerAnswerText(message: ChatMessage): string {
  return message.role === "assistant" ? splitSavedProgress(message.content, message.metadata).answer : message.content;
}

/** A saved Butler answer's work: saved steps and thinking, or its harness turn's events on demand. */
export function ButlerSavedWorkBlock({ title, message, api, sessionId }: {
  title: string;
  message: ChatMessage;
  api?: ApiClient | null;
  sessionId?: string;
}) {
  const saved = persisted(message);
  const [reasoning, setReasoning] = useState<string>();
  const [items, setItems] = useState<HarnessActivityItem[]>();
  const [historyState, setHistoryState] = useState<"idle" | "loading" | "failed">("idle");
  const harnessTurnId = saved.harnessTurnId;
  useEffect(() => { setReasoning(undefined); setItems(undefined); setHistoryState("idle"); }, [message.id]);
  if (message.role !== "assistant" || !message.id) return null;
  const steps = parseWorkSteps(message.metadata?.work_steps);
  const actions = nativeLedgerEntries(activityFromSavedResults(message.id, saved.toolResults));
  const progress = splitSavedProgress(message.content, message.metadata).progress;
  const text = message.reasoning || reasoning;
  const entries: WorkEntry[] = items?.length
    ? harnessWorkEntries(items)
    : steps
      ? providerWorkEntriesFromSteps({ steps, reasoning: text, progress, actions })
      : providerWorkEntriesFlat({ reasoning: text, reasoningAvailable: message.metadata?.reasoning_available === true, progress, actions });
  const canLoadReasoning = !message.reasoning && reasoning === undefined && message.metadata?.reasoning_available === true && Boolean(api && sessionId);
  const loadHistory = async () => {
    if (!api || !harnessTurnId || items !== undefined || historyState === "loading") return;
    setHistoryState("loading");
    try {
      const page = await api.getHarnessTurnEvents(harnessTurnId, 0);
      setItems(page.events.reduce((all, event) => isTimelineActivity(event) ? reduceHarnessActivity(all, event, message.id!) : all, [] as HarnessActivityItem[]));
      setHistoryState("idle");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_work.history_failed", "Butler's saved work could not be loaded.", caught, "butler_mode");
      setHistoryState("failed");
    }
  };
  return <WorkBlock
    title={title}
    phase={saved.finishReason === "interrupted" ? "stopped" : "done"}
    entries={entries}
    plan={items ? harnessPlan(items) : undefined}
    durationMs={saved.elapsedMs}
    historyPending={Boolean(harnessTurnId && items === undefined && !steps)}
    onExpandedChange={harnessTurnId && !steps ? (open) => { if (open) void loadHistory(); } : undefined}
    emptyState={historyState === "loading" ? <p className="work-note">Loading saved work…</p>
      : historyState === "failed" ? <p className="work-note" role="alert">Saved work could not be loaded. <button className="work-link" type="button" onClick={() => { setHistoryState("idle"); void loadHistory(); }}>Retry</button></p>
        : undefined}
    loadReasoning={canLoadReasoning ? async () => { setReasoning(await api!.getChatMessageReasoning(sessionId!, message.id!)); } : undefined}
    renderEntryDetails={(entry) => <ButlerEntryDetails entry={entry} />}
  />;
}
