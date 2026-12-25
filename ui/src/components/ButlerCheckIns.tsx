import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, ChevronDown, ChevronRight } from "lucide-react";
import type { ApiClient } from "../api/client";
import { CHECK_IN_STATUSES, CHECK_IN_WINDOWS, listButlerCheckInsIfChanged, type ButlerCheckIn, type ButlerCheckInPage, type ButlerCheckInStatus, type ButlerGoalCoverage, type ButlerCheckInWindow, type ButlerRunningCheck } from "../api/butlerCheckIns";
import { butlerCaseStage } from "../butlerStage";
import { logCaughtDiagnostic } from "../diagnostics";
import { elapsedSince, formatLiveElapsed } from "../pages/turnElapsed";
import { resolvedTimeZone, useTimeZonePreference } from "../state/timeZonePreference";
import { ButlerMarkdown } from "./ButlerMarkdown";
import styles from "./ButlerCheckIns.module.css";

const POLL_MS = 20_000;
const PAGE = 50;
// Core returns at most this many check-ins per read.
const MAX_LIMIT = 100;
const FILTER_LABEL: Record<ButlerCheckInStatus, string> = { needs_attention: "Needs you", uncertain: "Uncertain", resolved: "Resolved", cancelled: "Closed" };
const WINDOW_LABEL: Record<ButlerCheckInWindow, string> = { 1: "Last 24 hours", 7: "Last 7 days", 30: "Last 30 days" };

export interface ButlerCheckInsProps {
  api: ApiClient;
  projects: ReadonlyArray<{ id: string; name: string }>;
  onOpenChat(sessionId: string, title: string, projectId: string): void;
  onAsk(checkIn: ButlerCheckIn): void;
}

function dayKey(value: string | undefined, timeZone: string | undefined): string {
  if (!value) return "";
  return new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(value));
}

function dayLabel(value: string | undefined, timeZone: string | undefined, now: Date): string {
  if (!value) return "Unknown time";
  const key = dayKey(value, timeZone);
  if (key === dayKey(now.toISOString(), timeZone)) return "Today";
  if (key === dayKey(new Date(now.getTime() - 86_400_000).toISOString(), timeZone)) return "Yesterday";
  return new Intl.DateTimeFormat(undefined, { timeZone, weekday: "short", month: "short", day: "numeric" }).format(new Date(value));
}

function timeOfDay(value: string | undefined, timeZone: string | undefined): string {
  return value ? new Intl.DateTimeFormat(undefined, { timeZone, hour: "numeric", minute: "2-digit" }).format(new Date(value)) : "";
}

/** Every finished Butler check across projects, newest first, each expandable to Butler's full reply. */
export function ButlerCheckIns({ api, projects, onOpenChat, onAsk }: ButlerCheckInsProps) {
  const preference = useTimeZonePreference();
  const timeZone = resolvedTimeZone(preference);
  const [projectId, setProjectId] = useState("");
  const [days, setDays] = useState<ButlerCheckInWindow>(7);
  const [statuses, setStatuses] = useState<ButlerCheckInStatus[]>([]);
  const [limit, setLimit] = useState(PAGE);
  const [page, setPage] = useState<ButlerCheckInPage>();
  const [older, setOlder] = useState<ButlerCheckIn[]>([]);
  const [error, setError] = useState("");
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [open, setOpen] = useState<string>();
  const etag = useRef<string | undefined>(undefined);
  // Reads for the current filter; a new filter drops the earlier ones.
  const reads = useRef<AbortController | undefined>(undefined);
  const statusKey = statuses.join(",");
  const query = useMemo(() => ({ projectId: projectId || undefined, statuses: statusKey ? statusKey.split(",") as ButlerCheckInStatus[] : [], days, limit }), [projectId, statusKey, days, limit]);

  const read = useCallback(async (signal?: AbortSignal) => {
    try {
      const answer = await listButlerCheckInsIfChanged(api, query, etag.current, signal);
      if (signal?.aborted) return;
      if (answer) { etag.current = answer.etag; setPage(answer.page); }
      setError("");
    } catch (caught) {
      if (signal?.aborted) return;
      void logCaughtDiagnostic("interface.butler_checkins.read_failed", "Butler check-ins could not be read.", caught, "butler_checkins");
      setError("Check-ins could not be read. Butler mode tries again shortly.");
    }
  }, [api, query]);

  // A new filter starts from the first page; the poll keeps that page current.
  useEffect(() => {
    etag.current = undefined;
    setOlder([]);
    setLoadingOlder(false);
    const controller = new AbortController();
    reads.current = controller;
    void read(controller.signal);
    const timer = window.setInterval(() => { if (document.visibilityState !== "hidden") void read(controller.signal); }, POLL_MS);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [read]);

  const choose = (change: () => void) => { change(); setLimit(PAGE); setPage(undefined); setOpen(undefined); };
  const toggleStatus = (status?: ButlerCheckInStatus) => choose(() => setStatuses((current) => !status ? [] : current.includes(status) ? current.filter((value) => value !== status) : [...current, status]));

  const items = useMemo(() => [...(page?.items ?? []), ...older.filter((item) => !page?.items.some((shown) => shown.id === item.id))], [page, older]);
  const remaining = (page?.total ?? 0) - items.length;
  const showOlder = async () => {
    if (limit < MAX_LIMIT) { setLimit(Math.min(MAX_LIMIT, limit + PAGE)); return; }
    const signal = reads.current?.signal;
    setLoadingOlder(true);
    try {
      const answer = await listButlerCheckInsIfChanged(api, { ...query, offset: items.length, limit: PAGE }, undefined, signal);
      if (signal?.aborted) return;
      if (answer) setOlder((current) => [...current, ...answer.page.items]);
    } catch (caught) {
      if (signal?.aborted) return;
      void logCaughtDiagnostic("interface.butler_checkins.older_failed", "Older Butler check-ins could not be read.", caught, "butler_checkins");
      setError("Older check-ins could not be read. Try again.");
    } finally { if (!signal?.aborted) setLoadingOlder(false); }
  };

  const now = new Date();
  const groups: Array<{ label: string; items: ButlerCheckIn[] }> = [];
  for (const item of items) {
    const label = dayLabel(item.finishedAt, timeZone, now);
    const last = groups[groups.length - 1];
    if (last?.label === label) last.items.push(item); else groups.push({ label, items: [item] });
  }
  const counts = page?.counts;

  return <div className={styles.root}>
    {!error && page?.runningCheck && (
      <RunningCheck key={page.runningCheck.id} check={page.runningCheck} onOpenChat={onOpenChat} />
    )}
    <div className={styles.filters}>
      <label className={styles.select}><span className="sr-only">Project</span>
        <select aria-label="Check-ins project" value={projectId} onChange={(event) => { const value = event.target.value; choose(() => setProjectId(value)); }}>
          <option value="">All projects</option>
          {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
        </select>
      </label>
      <label className={styles.select}><span className="sr-only">Time</span>
        <select aria-label="Check-ins time window" value={days} onChange={(event) => { const value = Number(event.target.value) as ButlerCheckInWindow; choose(() => setDays(value)); }}>
          {CHECK_IN_WINDOWS.map((value) => <option key={value} value={value}>{WINDOW_LABEL[value]}</option>)}
        </select>
      </label>
    </div>
    <div className={styles.chips} role="group" aria-label="Filter check-ins by result">
      <button type="button" className={styles.chip} aria-pressed={statuses.length === 0} onClick={() => toggleStatus()}>All{counts ? <span>{counts.all}</span> : null}</button>
      {CHECK_IN_STATUSES.map((status) => <button key={status} type="button" className={styles.chip} aria-pressed={statuses.includes(status)} onClick={() => toggleStatus(status)}>
        {FILTER_LABEL[status]}{counts ? <span>{counts[status]}</span> : null}
      </button>)}
    </div>
    {error && <p className={styles.error} role="alert">{error}<button type="button" className="button quiet" onClick={() => void read(reads.current?.signal)}>Retry</button></p>}
    {!page && !error && <p className={styles.muted} role="status">Loading check-ins…</p>}
    {page && items.length === 0 && <p className={styles.muted}>{statuses.length || projectId ? "No check-ins match these filters." : `No Butler check finished in the ${WINDOW_LABEL[days].toLowerCase()}.`}</p>}
    {groups.map((group) => <section key={group.label} className={styles.group} aria-label={group.label}>
      <h3>{group.label}<span>{group.items.length}</span></h3>
      <ul className={styles.list}>
        {group.items.map((item) => <CheckInRow key={item.id} item={item} timeZone={timeZone} open={open === item.id}
          onToggle={() => setOpen((current) => current === item.id ? undefined : item.id)}
          onOpenChat={onOpenChat} onAsk={onAsk} />)}
      </ul>
    </section>)}
    {remaining > 0 && <button type="button" className={styles.more} disabled={loadingOlder} onClick={() => void showOlder()}>{loadingOlder ? "Loading…" : `Show older check-ins (${remaining})`}</button>}
  </div>;
}

function RunningCheck({ check, onOpenChat }: { check: ButlerRunningCheck } & Pick<ButlerCheckInsProps, "onOpenChat">) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);
  const elapsed = elapsedSince(check.startedAt, now);
  const sessionId = check.checkSessionId;
  return <section className={styles.running} aria-label="Live scheduled check">
    <div className={styles.runningText}>
      <strong>{check.status === "verifying" ? "Scheduled check verifying" : "Scheduled check running"}</strong>
      {elapsed !== undefined && <span role="timer" aria-label="Elapsed time">{formatLiveElapsed(elapsed)} elapsed</span>}
    </div>
    {sessionId && <button type="button" className={styles.runningAction}
      aria-label="Open running check chat" title="Open running check chat"
      onClick={() => onOpenChat(sessionId, "Scheduled Butler check", check.projectId)}>
      <ArrowUpRight size={16} aria-hidden="true" />
    </button>}
  </section>;
}

function CheckInRow({ item, timeZone, open, onToggle, onOpenChat, onAsk }: { item: ButlerCheckIn; timeZone: string | undefined; open: boolean; onToggle(): void } & Pick<ButlerCheckInsProps, "onOpenChat" | "onAsk">) {
  const stage = butlerCaseStage(item.status);
  const where = item.scope === "nebula" ? "Nebula-wide" : item.project.name;
  const detailId = `check-in-${item.id}`;
  return <li className={styles.row} data-open={open ? "true" : undefined}>
    <button type="button" className={styles.rowHead} aria-expanded={open} aria-controls={detailId} onClick={onToggle}>
      <time className={styles.time} dateTime={item.finishedAt}>{timeOfDay(item.finishedAt, timeZone)}</time>
      <span className={styles.main}>
        <strong>{where} · {item.title}</strong>
        {!open && item.result && <span>{item.result}</span>}
      </span>
      <span className="butler-stage" data-stage={stage.key} title={stage.description}>
        <span className="butler-stage-mark" aria-hidden="true" />
        <span className="butler-stage-text">{stage.label}</span>
      </span>
      {open ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
    </button>
    {open && <div id={detailId} className={styles.detail}>
      <p className={styles.meta}>{item.trigger === "periodic" ? "Periodic check" : "Event check"} · {item.signal}{item.scope === "nebula" ? ` · run from ${item.project.name}` : ""}</p>
      {item.outcome && !item.summary.startsWith(item.outcome.slice(0, 200)) && <p className={styles.meta}>Core: {item.outcome}</p>}
      {item.summary ? <div className={styles.summary}><ButlerMarkdown content={item.summary} /></div> : <p className={styles.meta}>Butler saved no reply for this check.</p>}
      {item.goalCoverage ? <CheckInCoverage coverage={item.goalCoverage} onOpenChat={onOpenChat} />
        : item.scope === "nebula" ? <p className={styles.meta}>No project roster or goal assessments were saved for this check.</p> : null}
      <div className={styles.actions}>
        {item.checkSessionId && <button type="button" className="button primary" onClick={() => onOpenChat(item.checkSessionId!, `Butler check · ${item.title}`, item.project.id)}>Open check chat</button>}
        {item.sourceSession && <button type="button" className="button secondary" onClick={() => onOpenChat(item.sourceSession!.id, item.sourceSession!.title, item.project.id)}>Open {item.sourceSession.title || "chat"}</button>}
        <button type="button" className="button secondary" onClick={() => onAsk(item)}>Ask Butler about this</button>
      </div>
    </div>}
  </li>;
}

function CheckInCoverage({ coverage, onOpenChat }: { coverage: ButlerGoalCoverage } & Pick<ButlerCheckInsProps, "onOpenChat">) {
  const roster = coverage.projects;
  const projects = new Map((roster ?? []).map(project => [project.id, { ...project, goals: [] as ButlerGoalCoverage["goals"] }]));
  for (const goal of coverage.goals) {
    let project = projects.get(goal.projectId);
    if (!project) {
      project = { id: goal.projectId, name: goal.projectName || goal.projectId, goals: [] };
      projects.set(project.id, project);
    }
    project.goals.push(goal);
  }
  const grouped = Array.from(projects.values());
  const withGoals = grouped.filter(project => project.goals.length > 0);
  const withoutGoals = grouped.filter(project => project.goals.length === 0);
  // If a previous version supplied goals without a roster, show that evidence
  // without treating the goal-derived project count as the complete roster.
  const hasRoster = roster !== undefined && projects.size === roster.length;

  return <section className={styles.coverage} aria-label={hasRoster ? "Project roster" : "Goal coverage"}>
    {hasRoster && <h4 className={styles.coverageTitle}>Project roster</h4>}
    <p className={styles.coverageCount}>
      {hasRoster ? `${roster.length} ${roster.length === 1 ? "project" : "projects"} on roster · ` : "Goal coverage: "}
      {coverage.reviewed} of {coverage.total} {hasRoster ? "goals assessed" : "assessed"}
      {coverage.heldExcluded ? ` · ${coverage.heldExcluded} held excluded` : ""}
      {coverage.unprioritizedExcluded ? ` · ${coverage.unprioritizedExcluded} not high priority, skipped` : ""}
      {coverage.missingGoalIds.length ? ` · ${coverage.missingGoalIds.length} missing` : ""}
    </p>
    {withGoals.map(({ id, name, goals }) => (
      <details key={id} className={styles.coverageProject}>
        <summary>
          <ChevronRight size={14} aria-hidden="true" className={styles.coverageChevron} />
          <span className={styles.coverageName}>{name}</span>
          <span className={styles.coverageMeta}>{hasRoster
            ? `${goals.filter(goal => goal.review).length} of ${goals.length} assessed`
            : `${goals.length} ${goals.length === 1 ? "goal" : "goals"}`}</span>
        </summary>
        <ul className={styles.coverageGoals}>{goals.map((goal) => <li key={goal.goalId}>
          <div className={styles.coverageGoalTitle}>
            <strong>{goal.title || goal.objective}</strong>
            <span>{goal.exempted ? "Held during check" : goal.review?.verdict.replaceAll("_", " ") || "Missing assessment"}</span>
          </div>
          <p className={styles.meta}>Goal ID: {goal.goalId} · {goal.status} at snapshot</p>
          {goal.review && <>
            <p>{goal.review.evidence}</p>
            <p className={styles.meta}>Next: {goal.review.nextStep}</p>
          </>}
          <button type="button" className="button secondary" onClick={() => onOpenChat(goal.sessionId, goal.title || goal.objective, goal.projectId)}>Open goal chat</button>
        </li>)}</ul>
      </details>
    ))}
    {withoutGoals.length > 0 && <details className={styles.coverageProject}>
      <summary>
        <ChevronRight size={14} aria-hidden="true" className={styles.coverageChevron} />
        <span className={styles.coverageName}>No eligible goals</span>
        <span className={styles.coverageMeta}>{withoutGoals.length} {withoutGoals.length === 1 ? "project" : "projects"}</span>
      </summary>
      <ul className={styles.coverageIdle}>
        {withoutGoals.map(project => <li key={project.id}>{project.name}</li>)}
      </ul>
    </details>}
  </section>;
}
