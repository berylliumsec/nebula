import { Check, ChevronDown, CircleAlert, Square } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { HarnessPlanEntry } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import type { ActivityLedgerEntry } from "./activityLedgerModel";
import { HarnessMarkdown } from "./HarnessMarkdown";
import {
  currentWorkLabel,
  formatWorkDuration,
  latestPeek,
  workCounts,
  workCountsLabel,
  type WorkEntry,
} from "./workTimeline";

export type WorkBlockPhase = "working" | "needs_you" | "writing" | "done" | "stopped" | "failed" | "interrupted";

type Filter = "all" | "thought" | "action" | "update";

const ENTRY_WINDOW = 60;
const VISIBILITY_LABEL: Record<string, string> = { summary: "summary", raw: "raw", hidden: "hidden" };

function PlainInline({ text }: { text: string }) {
  return <ReactMarkdown
    remarkPlugins={[remarkGfm]}
    allowedElements={["p", "strong", "em", "del", "code", "br"]}
    unwrapDisallowed
    components={{ p: ({ children }) => <>{children}</> }}
  >{text}</ReactMarkdown>;
}

function ThoughtRow({ entry, onLoad, loading, loadError }: {
  entry: Extract<WorkEntry, { kind: "thought" }>;
  onLoad?: () => void;
  loading: boolean;
  loadError?: string;
}) {
  const [open, setOpen] = useState(false);
  const duration = formatWorkDuration(entry.durationMs);
  const hidden = entry.visibility === "hidden" && !entry.text;
  const long = (entry.text?.length ?? 0) > 360;
  const title = entry.active ? "Thinking" : "Thought";
  return <li className={`work-row work-thought${entry.active ? " is-active" : ""}`}>
    <span className="work-marker" aria-hidden="true" />
    <div className="work-row-body">
      <div className="work-row-title">
        <strong>{duration ? `${title} · ${duration}` : entry.active ? "Thinking…" : title}</strong>
        {entry.visibility && <span className="work-tag">{VISIBILITY_LABEL[entry.visibility]}</span>}
        {entry.tokens ? <span className="work-row-meta">{entry.tokens.toLocaleString()} thinking tokens</span> : null}
      </div>
      {entry.text
        ? <div className={`work-thought-text${long && !open ? " is-clamped" : ""}`}><HarnessMarkdown content={entry.text} /></div>
        : hidden
          ? <p className="work-note">The model did not share its thinking text for this step.</p>
          : onLoad
            ? loadError
              ? <p className="work-note" role="alert">{loadError} <button className="work-link" type="button" onClick={onLoad}>Retry</button></p>
              : <p className="work-note">{loading ? "Loading saved thinking…" : <button className="work-link" type="button" onClick={onLoad}>Show thinking</button>}</p>
            : entry.active ? <p className="work-note">Waiting for the model…</p> : null}
      {long && entry.text && <button className="work-link" type="button" aria-expanded={open} onClick={() => setOpen((value) => !value)}>{open ? "Show less" : "Show all"}</button>}
      {entry.truncated && <p className="work-note">This saved thinking text was shortened. The omitted text is unavailable.</p>}
      {entry.earlierText && <details className="work-earlier-thought"><summary>Earlier streamed summary</summary><HarnessMarkdown content={entry.earlierText} /></details>}
    </div>
  </li>;
}

function ActionRow({ entry, durationMs, renderDetails, renderActions }: {
  entry: ActivityLedgerEntry;
  durationMs?: number;
  renderDetails?: (entry: ActivityLedgerEntry) => ReactNode;
  renderActions?: (entry: ActivityLedgerEntry) => ReactNode;
}) {
  const details = renderDetails?.(entry);
  const actions = renderActions?.(entry);
  const status = entry.status;
  const meta = status === "active" ? "running" : status === "failed" ? entry.statusLabel ?? "failed" : formatWorkDuration(durationMs);
  const brief = status === "failed" && entry.brief && entry.brief !== entry.label
    ? entry.brief.startsWith(`${entry.label} failed — `) ? entry.brief.slice(`${entry.label} failed — `.length) : entry.brief
    : undefined;
  const head = <>
    <span className="work-action-label">{entry.label}</span>
    {brief && <span className="work-action-error" title={brief}>{brief}</span>}
    {meta && <span className="work-row-meta">{meta}</span>}
  </>;
  return <li className={`work-row work-action status-${status}`}>
    <span className="work-marker" aria-hidden="true" />
    <div className="work-row-body">
      {details || actions
        ? <details className="work-action-details" open={status === "attention" || undefined}>
          <summary>{head}<ChevronDown className="work-chevron" size={14} aria-hidden="true" /></summary>
          {details}
          {actions && <div className="activity-ledger-entry-actions">{actions}</div>}
        </details>
        : <div className="work-action-static">{head}</div>}
    </div>
  </li>;
}

function PlanStrip({ plan }: { plan: HarnessPlanEntry[] }) {
  const done = plan.filter((step) => step.status === "completed").length;
  return <div className="work-plan" aria-label="Plan">
    <span className="work-plan-count">Plan {done}/{plan.length}</span>
    <ol>{plan.map((step) => <li className={`work-plan-step status-${step.status}`} key={step.id}>
      <span aria-hidden="true">{step.status === "completed" ? "✓" : step.status === "in_progress" ? "●" : step.status === "blocked" ? "!" : "○"}</span>
      {step.title}
      <span className="sr-only"> ({step.status.replace("_", " ")})</span>
    </li>)}</ol>
  </div>;
}

/**
 * One assistant turn's work: thoughts, progress updates, actions and plan in
 * the order they happened. It stays above the answer in every state, shows
 * what is running now while the turn works, and settles into a one-line
 * receipt when the turn ends.
 */
export function WorkBlock({
  title,
  phase,
  entries,
  plan,
  elapsed,
  durationMs,
  nowLabel,
  waitingLabel,
  liveStatus,
  historyPending = false,
  emptyState,
  onExpandedChange,
  loadReasoning,
  renderEntryDetails,
  renderEntryActions,
  statusDetail,
}: {
  /** Accessible name of the region. */
  title: string;
  phase: WorkBlockPhase;
  entries: WorkEntry[];
  plan?: HarnessPlanEntry[];
  /** Live timer node while the turn runs. */
  elapsed?: ReactNode;
  durationMs?: number;
  /** What the turn says it is doing when no entry is active (waiting for a provider, a callback…). */
  nowLabel?: string;
  /**
   * What a turn parked on a callback or subagent wait is waiting for. It
   * outranks the parked call's label, which a restored turn may only know
   * generically ("Command runtime" for a subagent wait).
   */
  waitingLabel?: string;
  liveStatus?: ReactNode;
  historyPending?: boolean;
  emptyState?: ReactNode;
  onExpandedChange?: (expanded: boolean) => void;
  /** Saved thinking that is fetched on demand. */
  loadReasoning?: () => Promise<void>;
  renderEntryDetails?: (entry: ActivityLedgerEntry) => ReactNode;
  renderEntryActions?: (entry: ActivityLedgerEntry) => ReactNode;
  /** Why the turn stopped, for stopped, failed or interrupted turns. */
  statusDetail?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [filter, setFilter] = useState<Filter>("all");
  const [showEarlier, setShowEarlier] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string>();
  const listRef = useRef<HTMLOListElement>(null);
  const followRef = useRef(true);
  const bodyId = useId();
  const live = phase === "working" || phase === "needs_you" || phase === "writing";
  const counts = useMemo(() => workCounts(entries), [entries]);
  const countsLabel = workCountsLabel(counts);
  const now = waitingLabel ?? currentWorkLabel(entries) ?? nowLabel ?? (entries.length ? "Working" : "Starting");
  const peek = live ? latestPeek(entries) : undefined;
  // The peek clamps to two lines from the top, so show the newest paragraph,
  // not the start of a long multi-paragraph update.
  const peekText = peek ? (peek.text.trim().split(/\r?\n\s*\r?\n/).filter(Boolean).at(-1) ?? peek.text) : "";
  const failures = entries.filter((entry): entry is Extract<WorkEntry, { kind: "action" }> => entry.kind === "action" && entry.entry.status === "failed");
  const needsLoad = Boolean(loadReasoning) && entries.some((entry) => entry.kind === "thought" && !entry.text && entry.visibility !== "hidden");

  const load = async () => {
    if (!loadReasoning || loading) return;
    setLoading(true); setLoadError(undefined);
    try { await loadReasoning(); }
    catch (caught) {
      void logCaughtDiagnostic("interface.assistant_chat.reasoning_failed", "Saved thinking could not be loaded.", caught, "assistant_chat");
      setLoadError(caught instanceof Error ? caught.message : "Could not load saved thinking.");
    } finally { setLoading(false); }
  };

  useEffect(() => {
    if (expanded && needsLoad && !loading && !loadError) void load();
    // load reads current state; run only when the block opens or needs text.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expanded, needsLoad]);

  useLayoutEffect(() => {
    if (expanded && live && followRef.current && listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [expanded, live, entries]);

  const toggle = () => setExpanded((value) => {
    const next = !value;
    if (next) followRef.current = true;
    onExpandedChange?.(next);
    return next;
  });

  // A saved harness turn whose activity was never loaded, or a finished turn
  // that did nothing worth showing, needs no block.
  if (!live && !entries.length && !historyPending && !plan?.length && phase === "done") return null;

  const filtered = filter === "all" ? entries : entries.filter((entry) => entry.kind === filter);
  const windowed = !showEarlier && filtered.length > ENTRY_WINDOW ? filtered.slice(-ENTRY_WINDOW) : filtered;
  const thinkingOnly = !counts.actions && !counts.updates && counts.thoughts > 0;
  const duration = formatWorkDuration(durationMs);

  let header: ReactNode;
  if (live) {
    const word = phase === "needs_you" ? "Needs you" : phase === "writing" ? "Writing answer" : "Running";
    header = <>
      <span className={`work-state-dot phase-${phase}`} aria-hidden="true" />
      <span className={`work-state-word phase-${phase}`}>{word}</span>
      {phase !== "writing" && <span className="work-now" aria-live="polite">{now}</span>}
      {phase === "writing" && countsLabel && <span className="work-counts">after {countsLabel}</span>}
    </>;
  } else if (phase === "done") {
    header = <>
      <Check className="work-state-icon phase-done" size={14} aria-hidden="true" />
      <strong>{thinkingOnly ? `Thought${duration ? ` for ${duration}` : ""}` : `Worked${duration ? ` for ${duration}` : ""}`}</strong>
      {countsLabel && <span className="work-counts">{countsLabel}</span>}
    </>;
  } else {
    const word = phase === "interrupted" ? "Interrupted" : phase === "failed" ? "Failed" : "Stopped";
    header = <>
      {phase === "stopped" ? <Square className="work-state-icon" size={12} aria-hidden="true" /> : <CircleAlert className={`work-state-icon phase-${phase}`} size={14} aria-hidden="true" />}
      <strong>{duration ? `${word} after ${duration}` : word}</strong>
      {countsLabel && <span className="work-counts">{countsLabel}</span>}
    </>;
  }

  return <section className={`work-block phase-${phase}${live ? " is-live" : ""}${expanded ? " is-open" : ""}`} aria-label={title}>
    <button className="work-header" type="button" aria-expanded={expanded} aria-controls={bodyId} onClick={toggle}>
      <span className="work-header-main">{header}</span>
      {live && elapsed && <span className="work-elapsed">{elapsed}</span>}
      <span className="work-toggle">{expanded ? "Hide work" : historyPending ? "Inspect saved work" : "Show work"}</span>
      <ChevronDown className="work-chevron" size={15} aria-hidden="true" />
    </button>
    {!live && statusDetail && <p className="work-status-detail">{statusDetail}</p>}
    {!expanded && peek && <div className={`work-peek kind-${peek.kind}`} aria-live="polite">
      <small>{peek.kind === "thought" ? (peek.active ? "Thinking" : "Thought") : "Update"}</small>
      <p><PlainInline text={peekText.length > 600 ? `…${peekText.slice(-600)}` : peekText} /></p>
    </div>}
    {!expanded && failures.length > 0 && <ul className="work-failures" aria-label="Failed actions">
      {failures.slice(-3).map((entry) => <li key={entry.key}><span className="work-marker" aria-hidden="true" /><span className="work-action-label">{entry.entry.label}</span>{entry.entry.brief && <span className="work-action-error">{entry.entry.brief}</span>}</li>)}
    </ul>}
    {live && !expanded && countsLabel && <p className="work-counts-line">{countsLabel}</p>}
    {live && liveStatus && <div className="activity-ledger-live-status">{liveStatus}</div>}
    {expanded && <div className="work-body" id={bodyId}>
      {plan && plan.length > 0 && <PlanStrip plan={plan} />}
      {!live && entries.length > 6 && <div className="work-filters" role="group" aria-label="Show">
        {([["all", "All", entries.length], ["thought", "Thoughts", counts.thoughts], ["action", "Actions", entries.filter((entry) => entry.kind === "action").length], ["update", "Updates", counts.updates]] as const)
          .filter(([key, , count]) => key === "all" || count > 0)
          .map(([key, label, count]) => <button key={key} type="button" className="work-filter" aria-pressed={filter === key} onClick={() => setFilter(key)}>{label} {count}</button>)}
      </div>}
      {filtered.length > windowed.length && <button className="work-link work-earlier" type="button" onClick={() => setShowEarlier(true)}>Show {filtered.length - windowed.length} earlier</button>}
      {windowed.length > 0
        ? <ol className="work-timeline" ref={listRef} tabIndex={0} aria-label="Work, oldest first" onScroll={(event) => {
          const element = event.currentTarget;
          followRef.current = element.scrollHeight - element.scrollTop - element.clientHeight < 48;
        }}>
          {windowed.map((entry) => entry.kind === "thought"
            ? <ThoughtRow key={entry.key} entry={entry} onLoad={loadReasoning ? () => void load() : undefined} loading={loading} loadError={loadError} />
            : entry.kind === "update"
              ? <li key={entry.key} className={`work-row work-update${entry.active ? " is-active" : ""}`}>
                <span className="work-marker" aria-hidden="true" />
                <div className="work-row-body"><HarnessMarkdown content={entry.text} /></div>
              </li>
              : <ActionRow key={entry.key} entry={entry.entry} durationMs={entry.durationMs} renderDetails={renderEntryDetails} renderActions={renderEntryActions} />)}
        </ol>
        : emptyState ?? <p className="work-note">{live ? "Nothing to show yet." : "No work was recorded for this response."}</p>}
    </div>}
  </section>;
}
