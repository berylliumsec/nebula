import { useCallback, useEffect, useRef, useState } from "react";
import { Eye, Pencil, X } from "lucide-react";
import type { ChatMessage } from "../api/types";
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
}

interface MonitorTargets {
  project_id: string;
  projects: { project_id: string; name: string; sub_project: boolean; goals: { goal_id: string; title: string; status: string }[] }[];
}

interface WakePacket {
  monitors: { monitor_id: string; target: string; project: string; instruction: string; target_ended?: boolean; new_activity?: { title?: string; status?: string }[]; more_goals_changed?: boolean }[];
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
  return <details className={styles.wake} aria-label="Monitor check">
    <summary><Eye size={14} aria-hidden="true" /><span>{message.content}</span></summary>
    {packet?.monitors.map((monitor) => {
      const goals = monitor.new_activity ?? [];
      return <div key={monitor.monitor_id} className={styles.wakeRow}>
        <strong>{monitor.target}</strong>
        <small>{monitor.target_ended ? "Goal ended · " : ""}{goals.length} {goals.length === 1 ? "goal changed" : "goals changed"}{monitor.more_goals_changed ? " (and more)" : ""}{goals.length ? `: ${goals.map((goal) => `${goal.title ?? "goal"} (${goal.status ?? "?"})`).join(", ")}` : ""}</small>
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
  return `monitor-${crypto.randomUUID()}`;
}

/** Active monitors above the composer, and the form that starts one. */
export function ButlerMonitorsBar({ api, sessionId, creating, onCreatingChange, disabled }: {
  api?: Api;
  sessionId?: string;
  creating: boolean;
  onCreatingChange: (open: boolean) => void;
  disabled?: boolean;
}) {
  const [monitors, setMonitors] = useState<ButlerMonitorView[]>([]);
  const [listOpen, setListOpen] = useState(false);
  const [error, setError] = useState<string>();
  const [busyId, setBusyId] = useState<string>();
  const [editing, setEditing] = useState<{ id: string; text: string }>();
  const path = sessionId ? `chat/sessions/${encodeURIComponent(sessionId)}/butler-monitors` : undefined;
  const activePath = useRef(path); activePath.current = path;

  const reload = useCallback(async () => {
    if (!api || !path) return;
    const saved = await api.request<{ monitors?: ButlerMonitorView[] }>(path);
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
        catch {
          // diagnostic-expected: an unreachable list keeps the last one and retries on the next poll; a change reports its own failure
        }
      },
    });
    return () => controller.abort();
  }, [api, path, reload]);

  const change = async (monitor: ButlerMonitorView, body: Record<string, unknown>) => {
    if (!api || !path) return;
    setBusyId(monitor.id); setError(undefined);
    try {
      await api.request(`${path}/${encodeURIComponent(monitor.id)}`, { method: "PATCH", body: JSON.stringify({ expected_revision: monitor.revision, ...body }) });
      setEditing(undefined);
      await reload();
    } catch (caught) {
      setError(errorText(caught, "Core did not save the monitor change."));
      await reload().catch(() => {
        // diagnostic-expected: the error above already explains the failed change; the next poll rereads the list
      });
    } finally { setBusyId(undefined); }
  };

  if (!sessionId) return null;
  return <>
    {(monitors.length > 0 || error) && <div className={styles.bar}>
      {monitors.length > 0 && <button type="button" className={styles.chip} aria-expanded={listOpen} aria-label={`${monitors.length} active ${monitors.length === 1 ? "monitor" : "monitors"}`} onClick={() => setListOpen((value) => !value)}>
        <Eye size={14} aria-hidden="true" />{monitors.length} {monitors.length === 1 ? "monitor" : "monitors"}
      </button>}
      {error && <span className={styles.error} role="alert">{error}</span>}
    </div>}
    {listOpen && monitors.length > 0 && <section className={styles.list} aria-label="Active monitors">
      {monitors.map((monitor) => <article key={monitor.id} className={styles.item}>
        <div className={styles.itemHeading}>
          <Eye size={14} aria-hidden="true" className={styles.accent} />
          <strong>{monitor.target_label}</strong>
          <button type="button" className="icon-button subtle" aria-label={`Edit monitor on ${monitor.target_label}`} title="Edit instruction" disabled={busyId === monitor.id} onClick={() => setEditing({ id: monitor.id, text: monitor.instruction })}><Pencil size={14} /></button>
          <button type="button" className="icon-button subtle" aria-label={`Stop monitor on ${monitor.target_label}`} title="Stop monitor" disabled={busyId === monitor.id} onClick={() => void change(monitor, { action: "cancel" })}><X size={14} /></button>
        </div>
        <small>{monitor.project_label} · {monitor.until === "done" ? "Until done" : monitor.target_kind === "goal" ? "Until the goal ends" : "Until stopped"}</small>
        {editing?.id === monitor.id
          ? <form className={styles.edit} onSubmit={(event) => { event.preventDefault(); void change(monitor, { action: "edit", instruction: editing.text }); }}>
            <textarea aria-label="Monitor instruction" value={editing.text} maxLength={4000} rows={3} onChange={(event) => setEditing({ id: monitor.id, text: event.target.value })} />
            <div className={styles.actions}><button type="button" className="button quiet" onClick={() => setEditing(undefined)}>Cancel</button><button type="submit" className="button primary" disabled={!editing.text.trim() || busyId === monitor.id}>Save</button></div>
          </form>
          : <p>{monitor.instruction}</p>}
        <small>{monitor.waiting ? "Butler is checking new activity" : monitor.last_checked_at ? `Checked ${new Date(monitor.last_checked_at).toLocaleString()}` : "Waiting for goal activity"} · {monitor.wake_count} {monitor.wake_count === 1 ? "check" : "checks"}</small>
        {monitor.last_note && <small>Last: {monitor.last_note}</small>}
        {monitor.last_error && <small className={styles.error}>{monitor.last_error}</small>}
      </article>)}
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
      await api.request(base, { method: "POST", body: JSON.stringify({ instruction, until, request_key: key.current, ...choice }) });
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
  onStart: (instruction: string, until: "done" | "target_ends") => Promise<void>;
  onClose: () => void;
}) {
  const [instruction, setInstruction] = useState("");
  const [until, setUntil] = useState<"done" | "target_ends">("done");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const start = async () => {
    setSaving(true); setError(undefined);
    try { await onStart(instruction.trim(), until); }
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
    <small>Butler checks it each time the goal changes, in a Butler thread for this project.</small>
    {error && <p className={styles.error} role="alert">{error}</p>}
    <div className={styles.actions}>
      <button type="button" className="button quiet" onClick={onClose}>Cancel</button>
      <button type="button" className="button primary" disabled={!instruction.trim() || saving} onClick={() => void start()}>{saving ? "Starting…" : "Start monitor"}</button>
    </div>
  </section>;
}
