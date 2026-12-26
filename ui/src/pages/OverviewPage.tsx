import {
  ArrowUpRight,
  CheckCircle2,
  CircleAlert,
  Clock3,
  ShieldCheck,
} from "lucide-react";
import { Link } from "react-router-dom";
import { useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { ExecutionLanguage, RunEvent, SetupStatus } from "../api/types";
import { missionEventStatus, normalizeActivityStatus } from "../components/activityLedgerModel";
import { AssistantMarkdown } from "../components/AssistantMarkdown";
import { PageHeader } from "../components/PageHeader";
import { ProjectSummaryCards } from "../components/ProjectSummaryCards";
import { ProjectWorkOverview } from "../components/ProjectWorkOverview";
export { formatProjectModelCost } from "../components/ProjectSummaryCards";
import { NewMissionButton, StopMissionButton } from "../components/MissionControls";
import { useWorkspace, useWorkspaceEvents, useWorkspaceMissions } from "../state/WorkspaceContext";
import { UnreadCollection, unreadState } from "../components/UnreadCollection";
import { logCaughtDiagnostic } from "../diagnostics";
import { useChrome } from "../state/ChromeContext";
import { useTheme } from "../state/ThemeContext";
import { projectRoot, projectSurface } from "../resourceRoutes";

type EventStepState = "complete" | "running" | "waiting" | "failed" | "stopped" | "queued";

const noRunnableLanguages = new Set<ExecutionLanguage>();

/** The step an event reports. Once its mission has ended no step is still under way: `ended` says how those count. */
function eventStepState(event: RunEvent, ended: "complete" | "stopped" | undefined): EventStepState {
  const raw = missionEventStatus(event.kind, event.payload);
  if (raw === "blocked") return "failed";
  if (event.kind === "run.stop_requested") return "stopped";
  switch (normalizeActivityStatus(raw)) {
    case "complete": return "complete";
    case "failed": return "failed";
    case "cancelled": return "stopped";
    case "attention": return ended ?? "waiting";
    case "queued": return ended ?? "queued";
    default: return ended ?? "running";
  }
}

const TERMINAL_LABELS: Record<SetupStatus["terminal"]["status"], string> = {
  ready: "Ready",
  detecting_runner: "Checking…",
  needs_runner: "Docker or Podman needed",
  needs_image: "Kali image not prepared",
  preparing_image: "Preparing Kali image…",
  disabled: "Disabled",
  error: "Needs attention",
};

type TerminalSetup = { projectId: string; terminal?: SetupStatus["terminal"]; failed?: boolean };

/** The selected project's Terminal setup. Core's health answer covers the host, not a project's runner. */
function useProjectTerminal(api: ApiClient | undefined, projectId: string | undefined): TerminalSetup | undefined {
  const [setup, setSetup] = useState<TerminalSetup>();
  useEffect(() => {
    if (!api || !projectId) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const load = async () => {
      try {
        const { terminal } = await readWhenProjectReady(api.projectRuntime, () => api.setupStatus(controller.signal, projectId), controller.signal);
        if (controller.signal.aborted) return;
        setSetup({ projectId, terminal });
        if (["detecting_runner", "preparing_image"].includes(terminal.status)) timer = window.setTimeout(() => void load(), 1_000);
      } catch (error) {
        if (controller.signal.aborted) return; // diagnostic-expected: another project or page supersedes this read.
        void logCaughtDiagnostic("interface.overview_page.terminal_setup_failed", "The project's Terminal setup could not be read.", error, "overview_page");
        setSetup({ projectId, failed: true });
      }
    };
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [api, projectId]);
  return setup?.projectId === projectId ? setup : undefined;
}

export function OverviewPage() {
  const { setActivityOpen } = useChrome();
  const { resolvedTheme } = useTheme();
  const studioDark = resolvedTheme === "studio-dark";
  const { api, approvals, assets, engagement, engagements, findings, resourceStatus } = useWorkspace();
  const unreadFindings = engagement && unreadState(resourceStatus, "findings");
  const terminalSetup = useProjectTerminal(api, engagement?.id);
  const terminalStatus = terminalSetup?.terminal?.status;
  const { run } = useWorkspaceMissions();
  const events = useWorkspaceEvents();
  const parentProject = engagements?.find((project) => project.id === engagement?.parentEngagementId);
  const validatedFindings = findings.filter((finding) => ["validated", "confirmed"].includes(finding.status));
  const completedTasks = run?.completedTasks ?? 0;
  const totalTasks = run?.totalTasks ?? 0;
  const progress = totalTasks > 0 ? Math.round((completedTasks / totalTasks) * 100) : 0;
  const missionEnded = run?.status === "complete" ? "complete" : run?.status === "failed" || run?.status === "cancelled" ? "stopped" : undefined;
  const missionTitle = run?.title;
  const missionStatus = run?.status.replace("_", " ");
  const priorityFinding = findings.find((finding) => finding.severity === "critical") ?? findings[0];
  const hasCoverage = assets.length > 0 || findings.length > 0 || events.length > 0 || approvals.length > 0;
  const heroDestination = engagement?.id
    ? `${projectSurface(engagement.id, "workbench")}?view=${run ? "activity" : "chat"}`
    : "/?view=chat";
  return (
    <div className={`page overview-page${studioDark ? " studio-overview" : ""}`}>
      <PageHeader
        eyebrow={engagement?.clientName ?? "Nebula project"}
        title={engagement?.name ?? "No project available"}
        description={run
            ? `${run.title} · ${run.status.replace("_", " ")}`
            : "Project status at a glance."}
        actions={<>{parentProject && <Link className="button quiet" to={projectRoot(parentProject.id)}>{parentProject.name} <ArrowUpRight size={15} aria-hidden="true" /></Link>}<Link className="button quiet" to="/projects">All projects <ArrowUpRight size={15} aria-hidden="true" /></Link><NewMissionButton showSetupGuidance={false} /></>}
      />

      <nav className="project-overview-mobile-links" aria-label="Project hierarchy">
        {parentProject && <Link to={projectRoot(parentProject.id)}>{parentProject.name} <ArrowUpRight size={15} aria-hidden="true" /></Link>}
        <Link to="/projects">All projects <ArrowUpRight size={15} aria-hidden="true" /></Link>
      </nav>

      {approvals.length > 0 && (
        <div className="callout approval-callout" role="status">
          <Clock3 size={19} aria-hidden="true" />
          <div><strong>{approvals.length} approval{approvals.length === 1 ? "" : "s"} waiting</strong><p>Mission paused for review.</p></div>
          <button className="button primary" type="button" onClick={() => setActivityOpen(true)}>Review</button>
        </div>
      )}

      {studioDark && engagement?.id && <section className="studio-project-hero" aria-label="Project orientation">
        <div>
          <span className="studio-hero-eyebrow">YOUR WORKSPACE, IN FOCUS</span>
          <h2>{run ? "Keep the mission moving." : "A clearer view of what matters."}</h2>
          <p>{run
            ? `${run.title} is ${run.status.replace("_", " ")}. Review the latest activity and decide what needs your attention.`
            : "See your project state, follow active work, and take the next step from one quiet space."}</p>
          <Link to={heroDestination} className="studio-hero-link">
            {run ? "Explore activity" : "Open workbench"} <ArrowUpRight size={16} aria-hidden="true" />
          </Link>
        </div>
        <div className="studio-hero-orbit" aria-hidden="true"><span /><span /><span /></div>
      </section>}

      {!studioDark && engagement?.id && <ProjectWorkOverview projectId={engagement.id} />}

      {(hasCoverage || (studioDark && engagement?.id)) && <ProjectSummaryCards assets={assets} findings={findings} run={run} />}

      {studioDark && engagement?.id && <ProjectWorkOverview projectId={engagement.id} />}

      <div className="overview-grid">
        <section className={`panel mission-panel${events.length === 0 ? " is-empty" : ""}`}>
          <header className="panel-header">
            <div>
              {missionStatus && <span className="section-kicker"><span className="pulse-dot" /> {missionStatus}</span>}
              <h2>{missionTitle ?? "No active mission"}</h2>
              <p>{run?.startedAt ? `Started ${new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(run.startedAt))}` : run ? "Mission status from Core" : "Start a supervised analysis when you’re ready."}</p>
            </div>
            <div className="panel-header-actions">
              {run && <StopMissionButton className="button quiet" />}
              <Link className="button secondary" to="/?view=activity">{run ? "Open activity" : "View activity"} <ArrowUpRight size={15} /></Link>
            </div>
          </header>
          {totalTasks > 0 && <div className="progress-row">
            <div>
              <span>Mission progress</span>
              <strong>{progress}%</strong>
            </div>
            <div className="progress-track"><span style={{ width: `${progress}%` }} /></div>
            <small>{completedTasks} of {totalTasks} tasks complete</small>
          </div>}
          {events.length > 0 ? (
            <ol className="mission-steps">
              {events.slice(0, 5).map((event) => { const state = eventStepState(event, missionEnded); return (
                <li className={state} key={event.id}>
                  <span className="step-state">{state === "complete" ? <CheckCircle2 size={16} /> : state === "running" ? <span /> : state === "waiting" ? <Clock3 size={13} /> : state === "failed" || state === "stopped" ? <CircleAlert size={13} /> : null}</span>
                  <div className="mission-step-summary">
                    <AssistantMarkdown content={event.summary} durable={false} runnableLanguages={noRunnableLanguages} onRun={() => undefined} />
                    <small>{event.actor ?? "Nebula Core"}</small>
                  </div>
                  <span className="step-label">#{event.sequence}</span>
                </li>
              ); })}
            </ol>
          ) : <div className="mission-events-empty"><Clock3 size={18} aria-hidden="true" /><div><strong>No mission activity</strong><small>Events appear after Core records a transition.</small></div></div>}
        </section>

        <section className="panel assessment-panel">
          <header className="panel-header compact">
            <div><h2>Assessment posture</h2><p>Current scope, validation, and review state</p></div>
            <ShieldCheck size={20} aria-hidden="true" />
          </header>
          <dl className="policy-facts">
            <div><dt>Terminal</dt><dd title={terminalSetup?.terminal?.detail}><span className={`status-dot ${terminalStatus === "ready" ? "healthy" : !api || terminalSetup?.failed || ["needs_runner", "error"].includes(terminalStatus ?? "") ? "unavailable" : "warning"}`} /> {!api ? "Core unavailable" : terminalSetup?.failed ? "Status unavailable" : terminalStatus ? TERMINAL_LABELS[terminalStatus] : "Checking…"}</dd></div>
            <div><dt>Assets</dt><dd>{!assets.length && engagement && unreadState(resourceStatus, "assets") ? "—" : `${assets.length} loaded`}</dd></div>
            <div><dt>Validated</dt><dd>{validatedFindings.length} finding{validatedFindings.length === 1 ? "" : "s"}</dd></div>
            <div><dt>Pending</dt><dd><Clock3 size={14} /> {approvals.length} approval{approvals.length === 1 ? "" : "s"}</dd></div>
          </dl>
          {priorityFinding ? (
            <div className="priority-finding">
              <span className="risk-badge high_impact">{priorityFinding.cveIds[0] ?? priorityFinding.severity}</span>
              <strong>{priorityFinding.title}</strong>
              <p>{priorityFinding.evidenceCount} evidence record{priorityFinding.evidenceCount === 1 ? "" : "s"} · {priorityFinding.status.replace("_", " ")}</p>
              <Link to="/findings">Review finding <ArrowUpRight size={14} /></Link>
            </div>
          ) : unreadFindings ? <UnreadCollection name="findings" state={unreadFindings} /> : <div className="assessment-guidance"><strong>No findings recorded</strong><p>Start a mission or add an asset when you are ready to assess this project.</p><Link to="/findings">Open findings <ArrowUpRight size={14} /></Link></div>}
          {hasCoverage && <div className="coverage-list compact">
            {([
              ["Assets loaded", assets.length ? 100 : 0, `${assets.length} records`],
              ["Findings loaded", findings.length ? 100 : 0, `${findings.length} records`],
              ["Run ledger replay", events.length ? 100 : 0, `${events.length} events in view`],
              ["Approval review", approvals.length ? 0 : 100, `${approvals.length} pending`],
            ] as const).map(([label, value, detail]) => (
              <div className="coverage-row" key={String(label)}>
                <div><strong>{label}</strong><span>{detail}</span></div>
                <div className="progress-track small"><span style={{ width: `${value}%` }} /></div>
                <strong>{value}%</strong>
              </div>
            ))}
          </div>}
        </section>
      </div>
    </div>
  );
}
