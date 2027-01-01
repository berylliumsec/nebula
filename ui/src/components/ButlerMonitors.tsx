import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { Check, Clock3, Eye, Pencil, X } from "lucide-react";
import type { ChatMessage } from "../api/types";
import { randomId } from "../randomId";
import { ApiError } from "../api/client";
import { startVisiblePoll } from "../api/visiblePoll";
import { logDiagnostic } from "../diagnostics";
import type { useWorkspace } from "../state/WorkspaceContext";
import styles from "./ButlerMonitors.module.css";

/**
 * Butler monitors: standing instructions in one Butler thread. Core watches the
 * chosen goal (or every goal of a project) and queues a "Monitor check" into
 * the thread when it changes; Butler decides each time whether the instruction
 * is done. See docs/design/butler-monitors.md.
 */

export const MONITOR_CONTEXT_KIND = "butler_monitor";

type Api = NonNullable<ReturnType<typeof useWorkspace>["api"]>;

export interface ButlerMonitorView {
  id: string;
  revision: number;
  target_kind: "goal" | "project";
  target_label: string;
  project_label: string;
  instruction: string;
  until: "done" | "target_ends";
  status: "active" | "done" | "target_ended" | "cancelled";
  wake_count: number;
  waiting: boolean;
  last_checked_at?: string | null;
  last_note: string;
  last_error: string;
  created_at?: string | null;
  ended_at?: string | null;
  wake_on?: MonitorEvent[];
  reply_interval_minutes?: number;
}

export type MonitorEvent = "status" | "step" | "blocked" | "completion" | "evidence" | "subgoals" | "stalled" | "needs_you" | "replies";

/** The goal events that can wake a monitor, in Core's order (MONITOR_EVENTS). */
export const MONITOR_EVENTS: { id: MonitorEvent; label: string; hint: string }[] = [
  { id: "status", label: "Status changes", hint: "Started, paused, blocked, completed or cancelled" },
  { id: "step", label: "Next plan step", hint: "Moves to another step of its plan" },
  { id: "blocked", label: "Blocked", hint: "Becomes blocked or its reason changes" },
  { id: "completion", label: "Claims done", hint: "Says it is done or awaits completion review" },
  { id: "evidence", label: "New evidence", hint: "Records reports or files as completion evidence" },
  { id: "subgoals", label: "Sub-goals", hint: "Starts or ends a sub-goal" },
  { id: "stalled", label: "Stalled", hint: "No progress for 3 turns" },
  { id: "needs_you", label: "Needs you", hint: "Waits for your approval" },
  { id: "replies", label: "Every reply", hint: "Any new reply, at most once per interval" },
];
export const DEFAULT_MONITOR_EVENTS: MonitorEvent[] = MONITOR_EVENTS.map((event) => event.id).filter((id) => id !== "replies");
export interface MonitorEvents { wake_on: MonitorEvent[]; reply_interval_minutes: number }
export const DEFAULT_EVENTS: MonitorEvents = { wake_on: DEFAULT_MONITOR_EVENTS, reply_interval_minutes: 10 };
const REPLY_INTERVALS = [10, 30, 60, 240];

export function eventsSummary(events: MonitorEvent[] | undefined): string {
  const chosen = events ?? DEFAULT_MONITOR_EVENTS;
  const isDefault = chosen.length === DEFAULT_MONITOR_EVENTS.length && DEFAULT_MONITOR_EVENTS.every((id) => chosen.includes(id));
  if (isDefault) return "Wakes on key goal events";
  return "Wakes on " + MONITOR_EVENTS.filter((event) => chosen.includes(event.id)).map((event) => event.label.toLowerCase()).join(", ");
}

/** Checkboxes for what wakes a monitor; at least one stays chosen. */
export function MonitorEventsPicker({ value, onChange, name }: { value: MonitorEvents; onChange: (value: MonitorEvents) => void; name: string }) {
  const toggle = (id: MonitorEvent) => {
    const next = value.wake_on.includes(id) ? value.wake_on.filter((event) => event !== id) : [...value.wake_on, id];
    if (!next.length) return;
    onChange({ ...value, wake_on: MONITOR_EVENTS.map((event) => event.id).filter((event) => next.includes(event)) });
  };
  return <fieldset className={styles.events}>
    <legend>Wake Butler when the goal…</legend>
    <div className={styles.eventGrid}>
      {MONITOR_EVENTS.map((event) => <label key={event.id} className={styles.event} title={event.hint}>
        <input type="checkbox" name={`${name}-${event.id}`} checked={value.wake_on.includes(event.id)} disabled={value.wake_on.length === 1 && value.wake_on.includes(event.id)} onChange={() => toggle(event.id)} />
        <span>{event.label}</span>
      </label>)}
    </div>
    {value.wake_on.includes("replies") && <label className={styles.interval}><span>At most every</span>
      <select aria-label="Reply interval" value={value.reply_interval_minutes} onChange={(event) => onChange({ ...value, reply_interval_minutes: Number(event.target.value) })}>
        {REPLY_INTERVALS.map((minutes) => <option key={minutes} value={minutes}>{minutes < 60 ? `${minutes} min` : `${minutes / 60} h`}</option>)}
      </select>
    </label>}
  </fieldset>;
}

/** How long a monitor has watched: "42m", "3h 12m", then "2d 4h". */
export function formatWatching(ms: number): string {
  const minutes = Math.max(0, Math.floor(ms / 60_000));
  if (minutes < 1) return "<1m";
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${minutes % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

/** Milliseconds a monitor watched: until it ended, or until now. */
export function watchedMs(monitor: Pick<ButlerMonitorView, "created_at" | "ended_at">, now: number): number | undefined {
  const start = monitor.created_at ? Date.parse(monitor.created_at) : NaN;
  if (!Number.isFinite(start)) return undefined;
  const end = monitor.ended_at ? Date.parse(monitor.ended_at) : now;
  return Math.max(0, (Number.isFinite(end) ? end : now) - start);
}

/** The current time, refreshed once a minute so running timers tick. */
export function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  return now;
}

function since(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const at = new Date(iso);
  const today = new Date(now);
  const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (at.toDateString() === today.toDateString()) return `today ${time}`;
  const yesterday = new Date(now - 86_400_000);
  if (at.toDateString() === yesterday.toDateString()) return `yesterday ${time}`;
  return `${at.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}

const ENDED_LABEL: Record<ButlerMonitorView["status"], string> = { active: "Active", done: "Done", target_ended: "Goal ended", cancelled: "Stopped" };

interface MonitorTargets {
  project_id: string;
  projects: { project_id: string; name: string; sub_project: boolean; goals: { goal_id: string; title: string; status: string }[] }[];
}

interface WakePacket {
  /** A follow-through check: steps Butler's last reply only promised. */
  promises?: string[];
  monitors: { monitor_id: string; target: string; project: string; instruction: string; target_ended?: boolean; new_activity?: { title?: string; status?: string; events?: string[] }[]; more_goals_changed?: boolean }[];
}

function monitorAttachment(message: ChatMessage): { text: string } | undefined {
  const raw = message.metadata?.context_attachments;
  if (message.role !== "user" || !Array.isArray(raw)) return undefined;
  const found = raw.find((item): item is { source_kind: string; text: string } =>
    typeof item === "object" && item !== null && (item as { source_kind?: unknown }).source_kind === MONITOR_CONTEXT_KIND && typeof (item as { text?: unknown }).text === "string");
  return found ? { text: found.text } : undefined;
}

/** A user message Core queued to wake Butler for its monitors. */
export function isMonitorWake(message: ChatMessage): boolean {
  return Boolean(monitorAttachment(message));
}

function readPacket(text: string): WakePacket | undefined {
  try {
    const value = JSON.parse(text) as WakePacket;
    return Array.isArray(value?.monitors) ? value : undefined;
  } catch {
    return undefined; // diagnostic-expected: a clipped packet still shows its heading
  }
}

/** The wake as a compact card instead of an operator bubble. */
export function MonitorWakeCard({ message }: { message: ChatMessage }) {
  const packet = readPacket(monitorAttachment(message)?.text ?? "");
  const promises = Array.isArray(packet?.promises) ? packet.promises.filter((step): step is string => typeof step === "string") : [];
  return <details className={styles.wake} aria-label={promises.length ? "Follow-through check" : "Monitor check"}>
    <summary><Eye size={14} aria-hidden="true" /><span>{message.content}</span></summary>
    {promises.map((step, index) => <div key={`promise-${index}`} className={styles.wakeRow}><small className={styles.instruction}>{step}</small></div>)}
    {packet?.monitors.map((monitor) => {
      const goals = monitor.new_activity ?? [];
      return <div key={monitor.monitor_id} className={styles.wakeRow}>
        <strong>{monitor.target}</strong>
        <small>{monitor.target_ended ? "Goal ended · " : ""}{goals.length} {goals.length === 1 ? "goal" : "goals"}{monitor.more_goals_changed ? " (and more)" : ""}{goals.length ? `: ${goals.map((goal) => `${goal.title ?? "goal"} (${goal.events?.length ? goal.events.join(", ") : goal.status ?? "?"})`).join(", ")}` : ""}</small>
        <small className={styles.instruction}>{monitor.instruction}</small>
      </div>;
    })}
  </details>;
}

function errorText(caught: unknown, fallback: string): string {
  if (caught instanceof ApiError) return caught.message || fallback;
  return caught instanceof Error ? caught.message : fallback;
}

export function requestKey(): string {
  return `monitor-${randomId()}`;
}

/** Active monitors above the composer, and the form that starts one. */
export function ButlerMonitorsBar({ api, sessionId, creating, onCreatingChange, disabled, action }: {
  action?: ReactNode;
  api?: Api;
  sessionId?: string;
  creating: boolean;
  onCreatingChange: (open: boolean) => void;
  disabled?: boolean;
}) {
  const [allMonitors, setMonitors] = useState<ButlerMonitorView[]>([]);
  const monitors = allMonitors.filter((monitor) => monitor.status === "active");
  const now = useMinuteClock();
  const [listOpen, setListOpen] = useState(false);
  const [error, setError] = useState<string>();
  const [busyId, setBusyId] = useState<string>();
  const [editing, setEditing] = useState<{ id: string; text: string; events: MonitorEvents }>();
  const path = sessionId ? `chat/sessions/${encodeURIComponent(sessionId)}/butler-monitors` : undefined;
  const activePath = useRef(path); activePath.current = path;

  const reload = useCallback(async () => {
    if (!api || !path) return;
    const listPath = `${path}?include_ended=true`;
    const saved = await api.request<{ monitors?: ButlerMonitorView[] }>(listPath);
    if (activePath.current === path) setMonitors(Array.isArray(saved?.monitors) ? saved.monitors : []);
  }, [api, path]);

  useEffect(() => {
    setMonitors([]); setListOpen(false); setError(undefined); setEditing(undefined);
    if (!api || !path) return;
    const controller = new AbortController();
    startVisiblePoll({
      intervalMs: 15_000,
      signal: controller.signal,
      read: async () => {
        try { await reload(); }
        catch (caught) {
          if (controller.signal.aborted) return;
          // diagnostic-expected: Core refuses this list only when the thread is gone, and its monitors went with it
          if (caught instanceof ApiError && (caught.status === 404 || caught.status === 422)) setMonitors([]);
          // diagnostic-expected: an unreachable list keeps the last one and retries on the next poll; a change reports its own failure
        }
      },
    });
    return () => controller.abort();
  }, [api, path, reload]);

  const change = async (monitor: ButlerMonitorView, body: Record<string, unknown>, submitted?: typeof editing) => {
    if (!api || !path) return;
    setBusyId(monitor.id); setError(undefined);
    try {
      await api.request(`${path}/${encodeURIComponent(monitor.id)}`, { method: "PATCH", body: JSON.stringify({ expected_revision: monitor.revision, ...body }) });
      // Another monitor's open edit, or words typed here since Save, stay.
      setEditing((current) => current?.id === monitor.id && (!submitted || current === submitted) ? undefined : current);
      await reload();
    } catch (caught) {
      if (activePath.current !== path) return; // diagnostic-expected: the operator moved to another thread; this one rereads its monitors when opened
      setError(errorText(caught, "Core did not save the monitor change."));
      await reload().catch(() => {
        // diagnostic-expected: the error above already explains the failed change; the next poll rereads the list
      });
    } finally { setBusyId((current) => current === monitor.id ? undefined : current); }
  };

  if (!sessionId) return null;
  const ended = allMonitors.filter((monitor) => monitor.status !== "active").slice(0, 3);
  const longest = monitors.reduce<number | undefined>((most, monitor) => {
    const ms = watchedMs(monitor, now);
    return ms === undefined ? most : Math.max(most ?? 0, ms);
  }, undefined);
  const timer = longest === undefined ? "" : formatWatching(longest);
  return <>
    {(monitors.length > 0 || error || action) && <div className={styles.bar}>
      {monitors.length > 0 && <button type="button" className={styles.chip} aria-expanded={listOpen} aria-label={`${monitors.length} active ${monitors.length === 1 ? "monitor" : "monitors"}${timer ? `, ${monitors.length === 1 ? "watching for" : "longest"} ${timer}` : ""}`} onClick={() => setListOpen((value) => !value)}>
        <Eye size={14} aria-hidden="true" />{monitors.length} {monitors.length === 1 ? "monitor" : "monitors"}
        {timer && <span className={styles.chipTime}>· {monitors.length === 1 ? timer : `longest ${timer}`}</span>}
      </button>}
      {action}
      {error && <span className={styles.error} role="alert">{error}</span>}
    </div>}
    {listOpen && monitors.length > 0 && <section className={styles.list} aria-label="Active monitors">
      {monitors.map((monitor) => <article key={monitor.id} className={styles.item}>
        <div className={styles.itemHeading}>
          <Eye size={14} aria-hidden="true" className={styles.accent} />
          <strong>{monitor.target_label}</strong>
          <button type="button" className="icon-button subtle" aria-label={`Edit monitor on ${monitor.target_label}`} title="Edit instruction" disabled={busyId === monitor.id} onClick={() => setEditing({ id: monitor.id, text: monitor.instruction, events: { wake_on: monitor.wake_on ?? DEFAULT_MONITOR_EVENTS, reply_interval_minutes: monitor.reply_interval_minutes ?? 10 } })}><Pencil size={14} /></button>
          <button type="button" className="icon-button subtle" aria-label={`Stop monitor on ${monitor.target_label}`} title="Stop monitor" disabled={busyId === monitor.id} onClick={() => void change(monitor, { action: "cancel" })}><X size={14} /></button>
        </div>
        <small>{monitor.project_label} · {monitor.until === "done" ? "Until done" : monitor.target_kind === "goal" ? "Until the goal ends" : "Until stopped"}</small>
        <small>{eventsSummary(monitor.wake_on)}{monitor.wake_on?.includes("replies") ? ` (replies at most every ${monitor.reply_interval_minutes ?? 10} min)` : ""}</small>
        {watchedMs(monitor, now) !== undefined && <div className={styles.timerRow}>
          <span className={styles.timer}><Clock3 size={12} aria-hidden="true" />Watching for {formatWatching(watchedMs(monitor, now) ?? 0)}</span>
          <small>since {since(monitor.created_at, now)}</small>
        </div>}
        {editing?.id === monitor.id
          // This bar sits inside the composer's form: a nested form's submit would reload the page, and Enter on a checkbox would send the composer.
          ? <div className={styles.edit} onKeyDown={(event) => { if (event.key === "Enter" && event.target instanceof HTMLInputElement) event.preventDefault(); }}>
            <textarea aria-label="Monitor instruction" value={editing.text} maxLength={4000} rows={3} onChange={(event) => setEditing({ ...editing, text: event.target.value })} />
            <MonitorEventsPicker name={`edit-${monitor.id}`} value={editing.events} onChange={(events) => setEditing({ ...editing, events })} />
            <div className={styles.actions}><button type="button" className="button quiet" onClick={() => setEditing(undefined)}>Cancel</button><button type="button" className="button primary" disabled={!editing.text.trim() || busyId === monitor.id} onClick={() => void change(monitor, { action: "edit", instruction: editing.text, ...editing.events }, editing)}>Save</button></div>
          </div>
          : <p>{monitor.instruction}</p>}
        <small>{monitor.waiting ? "Butler is checking new activity" : monitor.last_checked_at ? `Checked ${new Date(monitor.last_checked_at).toLocaleString()}` : "Waiting for goal activity"} · {monitor.wake_count} {monitor.wake_count === 1 ? "check" : "checks"}</small>
        {monitor.last_note && <small>Last: {monitor.last_note}</small>}
        {monitor.last_error && <small className={styles.error}>{monitor.last_error}</small>}
      </article>)}
      {ended.length > 0 && <>
        <span className={styles.groupLabel}>Ended</span>
        {ended.map((monitor) => {
          const ms = watchedMs(monitor, now);
          return <article key={monitor.id} className={`${styles.item} ${styles.ended}`}>
            <div className={styles.itemHeading}><Check size={14} aria-hidden="true" className={styles.done} /><strong>{monitor.target_label}</strong></div>
            <small>{[ENDED_LABEL[monitor.status], ms !== undefined ? `watched for ${formatWatching(ms)}` : "", `${monitor.wake_count} ${monitor.wake_count === 1 ? "check" : "checks"}`, monitor.ended_at ? `ended ${since(monitor.ended_at, now)}` : ""].filter(Boolean).join(" · ")}</small>
            {monitor.last_note && <small>Last: {monitor.last_note}</small>}
          </article>;
        })}
      </>}
    </section>}
    {creating && api && <MonitorCreate api={api} sessionId={sessionId} disabled={disabled} onClose={() => onCreatingChange(false)} onSaved={async () => { onCreatingChange(false); await reload(); setListOpen(true); }} />}
  </>;
}

function MonitorCreate({ api, sessionId, disabled, onClose, onSaved }: { api: Api; sessionId: string; disabled?: boolean; onClose: () => void; onSaved: () => Promise<void> }) {
  const [targets, setTargets] = useState<MonitorTargets>();
  const [loadError, setLoadError] = useState<string>();
  const [query, setQuery] = useState("");
  const [choice, setChoice] = useState<{ goal?: string; project?: string }>();
  const [instruction, setInstruction] = useState("");
  const [until, setUntil] = useState<"done" | "target_ends">("done");
  const [events, setEvents] = useState<MonitorEvents>(DEFAULT_EVENTS);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const key = useRef(requestKey());
  const base = `chat/sessions/${encodeURIComponent(sessionId)}/butler-monitors`;

  const load = useCallback(async () => {
    setLoadError(undefined);
    try { setTargets(await api.request<MonitorTargets>(`${base}/targets`)); }
    catch (caught) {
      void logDiagnostic({ level: "warning", eventCode: "interface.butler_monitors.targets_failed", message: "Could not list goals to monitor.", outcome: "failure", stage: "monitor", retryable: true, exception: caught });
      setLoadError(errorText(caught, "Could not list goals."));
    }
  }, [api, base]);
  useEffect(() => { void load(); }, [load]);

  const save = async () => {
    if (!choice) return;
    setSaving(true); setError(undefined);
    try {
      await api.request(base, { method: "POST", body: JSON.stringify({ instruction, until, request_key: key.current, ...events, ...choice }) });
      await onSaved();
    } catch (caught) {
      void logDiagnostic({ level: "error", eventCode: "interface.butler_monitors.create_failed", message: "Core did not save a Butler monitor.", outcome: "failure", stage: "monitor", retryable: true, exception: caught });
      setError(errorText(caught, "Core did not save the monitor."));
    } finally { setSaving(false); }
  };

  const needle = query.trim().toLowerCase();
  const chosen = (goal?: string, project?: string) => choice?.goal === goal && choice?.project === project;
  return <section className={styles.create} aria-label="Monitor a goal">
    <div className={styles.createHeading}><strong>Monitor a goal</strong><button type="button" className="icon-button subtle" aria-label="Close monitor form" onClick={onClose}><X size={16} /></button></div>
    <input type="search" aria-label="Search goals" placeholder="Search goals" value={query} onChange={(event) => setQuery(event.target.value)} />
    <div className={styles.targets} role="radiogroup" aria-label="What to monitor">
      {loadError && <p className={styles.error} role="alert">{loadError} <button type="button" className="button quiet" onClick={() => void load()}>Retry</button></p>}
      {!targets && !loadError && <p role="status">Loading goals…</p>}
      {targets?.projects.map((project) => {
        const goals = project.goals.filter((goal) => !needle || goal.title.toLowerCase().includes(needle));
        const anyLabel = `Any goal in ${project.name}`;
        if (needle && !goals.length && !anyLabel.toLowerCase().includes(needle)) return null;
        return <div key={project.project_id} className={styles.group}>
          <span className={styles.groupLabel}>{project.sub_project ? `› ${project.name} · sub-project` : project.name}</span>
          <label className={styles.target}><input type="radio" name="monitor-target" checked={chosen(undefined, project.project_id)} onChange={() => setChoice({ project: project.project_id })} /><span>{anyLabel}</span></label>
          {goals.map((goal) => <label key={goal.goal_id} className={styles.target}><input type="radio" name="monitor-target" checked={chosen(goal.goal_id)} onChange={() => setChoice({ goal: goal.goal_id })} /><span>{goal.title}</span><small>{goal.status}</small></label>)}
        </div>;
      })}
    </div>
    <label className={styles.field}><span>What should Butler watch for, and do?</span>
      <textarea rows={3} maxLength={4000} value={instruction} placeholder="When it writes the report, open it for review and tell me what changed." onChange={(event) => setInstruction(event.target.value)} />
    </label>
    <div className={styles.segment} role="radiogroup" aria-label="When the monitor ends">
      <label><input type="radio" name="monitor-until" checked={until === "done"} onChange={() => setUntil("done")} /><span>Until done</span></label>
      <label><input type="radio" name="monitor-until" checked={until === "target_ends"} onChange={() => setUntil("target_ends")} /><span>{choice?.goal ? "Until the goal ends" : "Until stopped"}</span></label>
    </div>
    <MonitorEventsPicker name="monitor-events" value={events} onChange={setEvents} />
    {error && <p className={styles.error} role="alert">{error}</p>}
    <div className={styles.actions}>
      <button type="button" className="button quiet" onClick={onClose}>Cancel</button>
      <button type="button" className="button primary" disabled={!choice || !instruction.trim() || saving || disabled} onClick={() => void save()}>{saving ? "Starting…" : "Start monitor"}</button>
    </div>
  </section>;
}

/** The goal card's monitor form: the goal is already chosen, so only the instruction and its end remain. */
export function GoalMonitorForm({ goalTitle, onStart, onClose }: {
  goalTitle: string;
  onStart: (instruction: string, until: "done" | "target_ends", events: MonitorEvents) => Promise<void>;
  onClose: () => void;
}) {
  const [instruction, setInstruction] = useState("");
  const [until, setUntil] = useState<"done" | "target_ends">("done");
  const [events, setEvents] = useState<MonitorEvents>(DEFAULT_EVENTS);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const start = async () => {
    setSaving(true); setError(undefined);
    try { await onStart(instruction.trim(), until, events); }
    catch (caught) {
      void logDiagnostic({ level: "error", eventCode: "interface.butler_monitors.goal_create_failed", message: "Core did not start a Butler monitor from a goal card.", outcome: "failure", stage: "monitor", retryable: true, exception: caught });
      setError(errorText(caught, "Core did not start the monitor."));
    } finally { setSaving(false); }
  };
  return <section className={styles.create} aria-label={`Monitor ${goalTitle}`}>
    <div className={styles.createHeading}><strong>Monitor this goal</strong><button type="button" className="icon-button subtle" aria-label="Close monitor form" onClick={onClose}><X size={16} /></button></div>
    <label className={styles.field}><span>What should Butler watch for, and do?</span>
      <textarea autoFocus rows={3} maxLength={4000} value={instruction} placeholder="When it writes the report, open it for review and tell me what changed." onChange={(event) => setInstruction(event.target.value)} />
    </label>
    <div className={styles.segment} role="radiogroup" aria-label="When the monitor ends">
      <label><input type="radio" name="goal-monitor-until" checked={until === "done"} onChange={() => setUntil("done")} /><span>Until done</span></label>
      <label><input type="radio" name="goal-monitor-until" checked={until === "target_ends"} onChange={() => setUntil("target_ends")} /><span>Until the goal ends</span></label>
    </div>
    <MonitorEventsPicker name="goal-monitor-events" value={events} onChange={setEvents} />
    <small>Butler checks it when one of these happens, in a Butler thread for this project.</small>
    {error && <p className={styles.error} role="alert">{error}</p>}
    <div className={styles.actions}>
      <button type="button" className="button quiet" onClick={onClose}>Cancel</button>
      <button type="button" className="button primary" disabled={!instruction.trim() || saving} onClick={() => void start()}>{saving ? "Starting…" : "Start monitor"}</button>
    </div>
  </section>;
}

type WatchingMonitor = ButlerMonitorView & { session_id: string; thread_title: string };

/**
 * The goal card's "Monitored · 3h 12m" badge: the Butler monitors watching this
 * goal, timed from the earliest. It opens the thread that holds that monitor.
 */
export function GoalMonitoredBadge({ api, goalSessionId, refreshKey, onWatching, onOpenThread }: {
  api: { request: Api["request"] };
  goalSessionId: string;
  /** Changes when the card starts a monitor or a thread is removed, so the badge rereads at once. */
  refreshKey?: unknown;
  /** The threads Core says monitor this goal, after each read; pass a stable function. */
  onWatching?: (threadIds: string[]) => void;
  onOpenThread?: (threadId: string) => void;
}) {
  const [watching, setWatching] = useState<WatchingMonitor[]>([]);
  const now = useMinuteClock();
  useEffect(() => { setWatching([]); }, [api, goalSessionId]);
  useEffect(() => {
    const controller = new AbortController();
    startVisiblePoll({
      intervalMs: 30_000,
      signal: controller.signal,
      read: async () => {
        try {
          const saved = await api.request<{ monitors?: WatchingMonitor[] }>(`chat/sessions/${encodeURIComponent(goalSessionId)}/monitored-by`);
          if (controller.signal.aborted) return;
          const next = Array.isArray(saved?.monitors) ? saved.monitors : [];
          setWatching(next);
          onWatching?.(next.map((monitor) => monitor.session_id));
        } catch {
          // diagnostic-expected: the badge is a hint; an unreachable read keeps the last answer and retries on the next poll
        }
      },
    });
    return () => controller.abort();
  }, [api, goalSessionId, refreshKey, onWatching]);
  if (!watching.length) return null;
  const first = watching[0];
  const ms = watchedMs(first, now);
  const label = `Monitored${ms !== undefined ? ` · ${formatWatching(ms)}` : ""}`;
  const threads = watching.map((monitor) => `“${monitor.thread_title}”`).join(", ");
  return <button type="button" className={styles.badge} title={`Butler monitors this goal in ${threads}. Open the thread.`}
    aria-label={`${label}. ${watching.length === 1 ? "Open the Butler thread that monitors it" : `${watching.length} monitors; open the first thread`}`}
    disabled={!onOpenThread} onClick={() => onOpenThread?.(first.session_id)}>
    <Eye size={12} aria-hidden="true" />{label}{watching.length > 1 && <span>· {watching.length}</span>}
  </button>;
}
