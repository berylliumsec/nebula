import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { ButlerStage } from "../butlerStage";
import { ButlerStageLabel } from "../components/ButlerStageLabel";
import { WorkStageLabel } from "../components/WorkStageLabel";
import type { ChatWorkStage } from "../api/types";
import { Archive, ArrowLeft, Check, ChevronDown, ChevronRight, ChevronUp, Copy, ExternalLink, Eye, LayoutDashboard, MoreHorizontal, Trash2 } from "lucide-react";
import { GoalMonitoredBadge, GoalMonitorForm, type MonitorEvents } from "../components/ButlerMonitors";
import { BlockReason } from "../components/BlockReason";
import { ButlerMarkdown } from "../components/ButlerMarkdown";
import { copySelectionText } from "../components/selection/selectionActions";
import type { ApiClient } from "../api/client";
import { boardElapsed } from "../api/butlerBoard";
import { getButlerBriefIfChanged, getButlerBriefTurnsBefore, groupTurnsByStep, turnChips, type ButlerBrief, type ButlerBriefTurn } from "../api/butlerBrief";
import { startVisiblePoll } from "../api/visiblePoll";
import { logCaughtDiagnostic } from "../diagnostics";
import styles from "./ButlerChatBrief.module.css";

const STATE_LABEL = { waiting: "Needs you", working: "Working", failed: "Failed", idle: "Idle" } as const;
const OBJECTIVE_PREVIEW_LENGTH = 240;

function objectivePreview(objective: string): string | undefined {
  const text = objective.trim().replace(/\s+/gu, " ");
  const characters = Array.from(text);
  if (characters.length <= OBJECTIVE_PREVIEW_LENGTH) return undefined;
  const prefix = characters.slice(0, OBJECTIVE_PREVIEW_LENGTH).join("");
  const lastSpace = prefix.lastIndexOf(" ");
  return `${lastSpace > prefix.length * 0.75 ? prefix.slice(0, lastSpace) : prefix}…`;
}

function GoalInstructions({ objective }: { objective: string }) {
  const preview = objectivePreview(objective);
  const original = useRef<HTMLDetailsElement>(null);
  const [copyResult, setCopyResult] = useState<{ source: string; message: string }>();

  async function copyOriginal() {
    setCopyResult(undefined);
    try {
      await copySelectionText(objective);
      setCopyResult({ source: objective, message: "Original text copied." });
    } catch {
      // diagnostic-expected: clipboard failures open the original text for manual copy.
      if (original.current) original.current.open = true;
      setCopyResult({ source: objective, message: "Select and copy the text under Original text, or try again." });
    }
  }

  return <div className={styles.objective}>
    <details className={styles.instructions} open={preview === undefined}>
      <summary>Full goal instructions <ChevronRight size={16} aria-hidden="true" /></summary>
      <div className={styles.instructionBody}>
        <ButlerMarkdown content={objective} objective />
        <div className={styles.originalTools}>
          <details ref={original} className={styles.original}>
            <summary><ChevronRight size={14} aria-hidden="true" /> Original text</summary>
            <pre>{objective}</pre>
          </details>
          <button type="button" className={styles.secondary} aria-label="Copy original goal instructions" title="Copy original goal instructions" onClick={() => void copyOriginal()}>
            <Copy size={16} aria-hidden="true" />
          </button>
          <div className={styles.copyStatus} role="status">{copyResult?.source === objective ? copyResult.message : ""}</div>
        </div>
      </div>
    </details>
    {preview && <p className={styles.objectivePreview}><span className={styles.previewLabel}>Objective preview</span>{preview}</p>}
  </div>;
}

const GOAL_LIVE = new Set(["active", "running", "queued"]);

export function chatTurnPath(projectId: string, sessionId: string, turnId?: string): string {
  const params = new URLSearchParams({ view: "chat", session: sessionId });
  if (turnId) params.set("turn", turnId);
  return `/projects/${encodeURIComponent(projectId)}/workbench?${params}`;
}

function money(value: number | undefined): string | undefined {
  if (value === undefined) return undefined;
  return value < 0.01 ? "<$0.01" : `$${value.toFixed(2)}`;
}

/**
 * One chat at a glance: what it is for, what it needs right now, its plan
 * steps, and one line per turn. Core owns all of it; the brief polls while
 * visible. The full transcript stays one click away.
 */
export function ButlerChatBrief({ api, sessionId, turnId, onBack, onAsk, onMonitor, onOpenMonitorThread, threadRemovals = 0, asking = false, onOpenChat, onOpenSnapshot, onOpenTurn, onOpenFile, onDecide, deciding, note, onStop, onRemove, removing, proposalActions, position, onStep, canStep, butlerCase, workStage }: {
  api: ApiClient;
  sessionId: string;
  /** The running turn, from the board, for Stop. */
  turnId?: string;
  onBack: () => void;
  onAsk: (brief: ButlerBrief) => void;
  /** Starts a Butler monitor on this goal; resolves with the thread that keeps it. */
  onMonitor?: (brief: ButlerBrief, instruction: string, until: "done" | "target_ends", events: MonitorEvents) => Promise<{ threadId: string; threadTitle: string; open: () => void }>;
  /** Opens the Butler thread that holds a monitor on this goal. */
  onOpenMonitorThread?: (threadId: string) => void;
  /** Goes up when a Butler thread is archived or deleted here: its monitors end with it. */
  threadRemovals?: number;
  /** The chat is in the operator's unsent question to Butler: the button takes it out again. */
  asking?: boolean;
  onOpenChat: (projectId: string) => void;
  /** Opens the chat's Project Snapshot beside the brief; absent where Butler mode cannot show it. */
  onOpenSnapshot?: (project: { id: string; name: string }) => void;
  onOpenTurn: (projectId: string, turnId: string) => void;
  /** Absent where Butler mode has no file viewer (the iPhone app); files then show as plain names. */
  onOpenFile?: (path: string, projectId: string) => void;
  onDecide: (actionId: string, decision: "approve" | "reject") => void;
  deciding: boolean;
  note?: string;
  onStop?: () => void;
  /** Archive or delete the whole goal chat; Core refuses while a response runs. */
  onRemove?: (removal: "archive" | "delete") => void;
  removing?: boolean;
  /** Butler's open (or freshly resolved) case about this chat, and how to open its Butler check. */
  butlerCase?: { stage: ButlerStage; onOpen?: () => void };
  /** The project Work stage of the chat's assigned Work item, from the board. */
  workStage?: ChatWorkStage;
  /** Start / Edit / Cancel for a chat Butler proposed (the board knows it is a proposal). */
  proposalActions?: ReactNode;
  /** "2 of 5" among the board's cards, for ↑/↓. */
  position?: string;
  /** Phones have no ↑↓ keys: move to the previous (-1) or next (1) chat on the board. */
  onStep?: (step: -1 | 1) => void;
  canStep?: { previous: boolean; next: boolean };
}) {
  const [brief, setBrief] = useState<ButlerBrief>();
  const [error, setError] = useState("");
  const [older, setOlder] = useState<{ turns: ButlerBriefTurn[]; before?: number; loading: boolean; error?: string }>({ turns: [], loading: false });
  const [openSteps, setOpenSteps] = useState<Set<number | "recent">>(new Set());
  const [goalBusy, setGoalBusy] = useState(false);
  const [goalNote, setGoalNote] = useState("");
  const [monitorOpen, setMonitorOpen] = useState(false);
  const [monitorStarted, setMonitorStarted] = useState<{ threadId: string; threadTitle: string; open: () => void }>();
  // A new value makes the badge ask Core again which threads monitor this goal.
  const monitorsKey = useMemo(() => ({ monitorStarted, threadRemovals }), [monitorStarted, threadRemovals]);
  // The "is monitoring" note goes once its thread no longer does.
  const dropEndedMonitor = useCallback((threadIds: string[]) => setMonitorStarted((current) => current && !threadIds.includes(current.threadId) ? undefined : current), []);
  useEffect(() => { setMonitorOpen(false); setMonitorStarted(undefined); }, [sessionId]);
  const etag = useRef<string | undefined>(undefined);
  const poll = useRef<{ poke: () => void } | undefined>(undefined);
  const heading = useRef<HTMLHeadingElement>(null);
  const [clock, setClock] = useState(() => Date.now());

  useEffect(() => { const timer = window.setInterval(() => setClock(Date.now()), 15_000); return () => window.clearInterval(timer); }, []);

  useEffect(() => {
    setBrief(undefined);
    setError("");
    setOlder({ turns: [], loading: false });
    setOpenSteps(new Set());
    setGoalNote("");
    etag.current = undefined;
    const controller = new AbortController();
    poll.current = startVisiblePoll({
      intervalMs: 4000,
      maxIntervalMs: 20_000,
      signal: controller.signal,
      read: async (signal) => {
        try {
          const answer = await getButlerBriefIfChanged(api, sessionId, etag.current, signal);
          setError("");
          if (!answer) return "idle";
          etag.current = answer.etag;
          setBrief(answer.brief);
          return answer.brief.state === "working" || answer.brief.state === "waiting" ? "active" : "idle";
        } catch (caught) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.butler_mode.brief_failed", "Butler mode could not read a chat brief.", caught, "butler_mode");
          setError(caught instanceof Error ? caught.message : "Core could not read this chat.");
          return "idle";
        }
      },
    });
    return () => controller.abort();
  }, [api, sessionId]);

  useEffect(() => { heading.current?.focus(); }, [sessionId]);

  // The step the chat is on opens by default; the operator's choices then stand.
  const activeStep = brief?.goal?.activePlanIndex;
  useEffect(() => {
    if (activeStep !== undefined) setOpenSteps((current) => current.size ? current : new Set([activeStep]));
  }, [activeStep, sessionId]);

  const turns = useMemo(() => [...older.turns, ...(brief?.turns ?? [])], [brief, older.turns]);
  const byStep = useMemo(() => groupTurnsByStep(turns), [turns]);
  const olderBefore = older.turns.length ? older.before : brief?.olderBefore;

  const loadOlder = useCallback(async () => {
    if (olderBefore === undefined) return;
    setOlder((current) => ({ ...current, loading: true, error: undefined }));
    try {
      const page = await getButlerBriefTurnsBefore(api, sessionId, olderBefore);
      setOlder((current) => ({ turns: [...page.turns, ...current.turns], before: page.olderBefore, loading: false }));
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.brief_older_failed", "Butler mode could not read older turns.", caught, "butler_mode");
      setOlder((current) => ({ ...current, loading: false, error: caught instanceof Error ? caught.message : "Core could not read older turns." }));
    }
  }, [api, olderBefore, sessionId]);

  const changeGoal = async (action: "pause" | "resume") => {
    setGoalBusy(true);
    setGoalNote("");
    try {
      const goal = await api.getChatGoal(sessionId);
      await api.writeChatGoal(sessionId, { expectedRevision: goal.revision, action });
      setGoalNote(action === "pause" ? "Pause requested. The chat stops after its current step." : "Resume requested.");
      etag.current = undefined;
      poll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.goal_action_failed", "Butler mode could not change a goal.", caught, "butler_mode");
      setGoalNote(`${caught instanceof Error ? caught.message : "Core could not change the goal."} Retry, or open the chat.`);
    } finally {
      setGoalBusy(false);
    }
  };

  const toggleStep = (key: number | "recent") => setOpenSteps((current) => { const next = new Set(current); if (next.has(key)) next.delete(key); else next.add(key); return next; });

  const back = <div className={styles.crumbs}>
    <button type="button" className={styles.back} aria-label="Back to board" onClick={onBack}><ArrowLeft size={15} aria-hidden="true" /> Board</button>
    {position && (onStep ? <span className={styles.stepper}>
      <span className={styles.muted}>{position}</span>
      <button type="button" aria-label="Previous chat" title="Previous chat" disabled={!canStep?.previous} onClick={() => onStep(-1)}><ChevronUp size={18} aria-hidden="true" /></button>
      <button type="button" aria-label="Next chat" title="Next chat" disabled={!canStep?.next} onClick={() => onStep(1)}><ChevronDown size={18} aria-hidden="true" /></button>
    </span> : <span className={styles.muted} title="Use ↑ and ↓ to move between chats">{position} · ↑↓</span>)}
  </div>;

  if (!brief) return <section className={styles.brief} aria-label="Chat brief">
    {back}
    {error ? <div className={styles.error} role="alert">{error} The brief retries on its own.</div> : <p className={styles.muted} role="status">Reading the chat…</p>}
  </section>;

  const goal = brief.goal;
  const started = boardElapsed(brief.startedAt, clock);
  const meta = [brief.project.name, brief.model, started ? `started ${started} ago` : undefined, `${brief.turnCount} ${brief.turnCount === 1 ? "turn" : "turns"}`, money(brief.costUsd)].filter(Boolean).join(" · ");
  const attention = brief.attention;
  const goalLive = goal && GOAL_LIVE.has(goal.status);
  const unstepped = byStep.get(undefined) ?? [];

  const turnList = (list: ButlerBriefTurn[]) => <ol className={styles.turns}>{list.map((turn) => <li key={turn.turnId} className={styles.turn}>
    <div className={styles.turnHead}><span className={styles.turnLabel}>Turn {turn.index}</span><span className={styles.turnLine} data-status={turn.status}>{turn.line || "No answer yet."}</span></div>
    {(turnChips(turn).length > 0 || turn.files.length > 0) && <div className={styles.chips}>
      {turnChips(turn).map((chip) => <span key={chip} className={styles.chip}>{chip}</span>)}
      {turn.files.slice(0, 4).map((path) => onOpenFile ? <button key={path} type="button" className={styles.fileChip} title={`Open ${path} in Code & files`} onClick={() => onOpenFile(path, brief.project.id)}>{path.split("/").pop()}</button> : <span key={path} className={styles.fileChip} title={path}>{path.split("/").pop()}</span>)}
      {turn.files.length > 4 && <span className={styles.muted}>+{turn.files.length - 4}</span>}
    </div>}
    <button type="button" className={styles.link} onClick={() => onOpenTurn(brief.project.id, turn.turnId)}>Show raw turn <ExternalLink size={12} aria-hidden="true" /></button>
  </li>)}</ol>;

  const canStop = brief.state === "working" && turnId && onStop;
  const canRemove = onRemove && !proposalActions;
  const chatActions = <>
    <button type="button" className={styles.secondary} data-asking={asking ? "true" : undefined} title={asking ? "Remove from your question to Butler" : "Add to your question to Butler"} onClick={() => onAsk(brief)}>{asking ? <><Check size={13} aria-hidden="true" /> Added to question</> : "Ask Butler about this"}</button>
    {goal && onMonitor && <button type="button" className={styles.secondary} aria-expanded={monitorOpen} title="Have Butler watch this goal and act when your instruction is met" onClick={() => { setMonitorOpen((value) => !value); setMonitorStarted(undefined); }}><Eye size={13} aria-hidden="true" /> Monitor</button>}
    {goalLive && <button type="button" className={styles.secondary} disabled={goalBusy} onClick={() => void changeGoal("pause")}>Pause goal</button>}
    {goal?.status === "paused" && <button type="button" className={styles.secondary} disabled={goalBusy} onClick={() => void changeGoal("resume")}>Resume goal</button>}
    {canStop && <button type="button" className={styles.secondary} onClick={onStop}>Stop</button>}
    {canRemove && <details key={sessionId} className={styles.moreActions} onKeyDown={(event) => {
      if (event.key !== "Escape" || !event.currentTarget.open) return;
      event.stopPropagation();
      event.currentTarget.open = false;
      event.currentTarget.querySelector("summary")?.focus();
    }}>
      <summary className={styles.secondary} aria-label="More chat actions" title="More chat actions"><MoreHorizontal size={18} aria-hidden="true" /></summary>
      <div className={styles.moreActionList}>
        <button type="button" className={styles.secondary} disabled={removing || brief.state === "working"} title={brief.state === "working" ? "Stop the response first" : "Archive this chat"} onClick={(event) => { event.currentTarget.closest("details")?.removeAttribute("open"); onRemove("archive"); }}><Archive size={13} aria-hidden="true" /> Archive</button>
        <button type="button" className={styles.secondary} disabled={removing || brief.state === "working"} title={brief.state === "working" ? "Stop the response first" : "Delete this chat, its goal and transcript"} onClick={(event) => { event.currentTarget.closest("details")?.removeAttribute("open"); onRemove("delete"); }}><Trash2 size={13} aria-hidden="true" /> Delete</button>
      </div>
    </details>}
  </>;
  const plan = goal && goal.plan.length > 0 && (
    <ol className={styles.steps} aria-label="Work in order">{goal.plan.map((step, index) => {
      const status = goal.activePlanIndex === undefined ? "planned" : index < goal.activePlanIndex ? "done" : index === goal.activePlanIndex ? "active" : "todo";
      const list = byStep.get(index) ?? [];
      const open = openSteps.has(index);
      const stepStatus = status === "active" ? "Current step" : status === "todo" ? "Not started" : status === "done" ? "Done" : "";
      const turnCount = list.length ? `${list.length} ${list.length === 1 ? "turn" : "turns"}` : "";
      return <li key={index} className={styles.step} data-status={status} aria-current={status === "active" ? "step" : undefined}>
        <button type="button" className={styles.stepHead} aria-expanded={list.length ? open : undefined} disabled={!list.length} onClick={() => toggleStep(index)}>
          <span className={styles.stepMark} data-status={status} aria-hidden="true">{status === "done" ? "✓" : index + 1}</span>
          <span className={styles.stepText}><span>{step}</span>{(stepStatus || turnCount) && <small>{[stepStatus, turnCount].filter(Boolean).join(" · ")}</small>}</span>
          {list.length > 0 && (open ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />)}
        </button>
        {open && list.length > 0 && turnList(list)}
      </li>;
    })}</ol>
  );
  return <section className={styles.brief} aria-label={`Chat brief: ${brief.title}`}>
    {back}
    <header className={styles.header}>
      <div className={styles.titleRow}>
        <i className={styles.dot} data-state={brief.state} aria-hidden="true" />
        <h2 ref={heading} tabIndex={-1}>{brief.title}</h2>
        <span className={styles.statePill} data-state={proposalActions ? "waiting" : brief.state}>{attention?.kind === "approval" ? "Needs approval" : proposalActions || attention?.kind === "proposal" ? "Proposed by Butler" : STATE_LABEL[brief.state]}</span>
      </div>
      <p className={styles.muted}>{meta}</p>
      {(!goal || proposalActions || (attention?.kind === "approval" && attention.actionId)) && <div className={styles.actions}>
        {attention?.kind === "approval" && attention.actionId && <>
          <button type="button" className={styles.primary} disabled={deciding} onClick={() => onDecide(attention.actionId!, "approve")}>Approve</button>
          <button type="button" className={styles.danger} disabled={deciding} onClick={() => onDecide(attention.actionId!, "reject")}>Deny</button>
        </>}
        {proposalActions}
        {!goal && chatActions}
      </div>}
      {(note || goalNote) && <p className={styles.note} role="status">{note || goalNote}</p>}
    </header>
    {error && <div className={styles.error} role="alert">{error} Showing what Core last returned.</div>}

    {(attention || goal?.blockedReason) && <div className={styles.now} data-kind={attention?.kind ?? "blocked"}>
      <span className={styles.label}>Right now</span>
      {!attention && goal?.blockedReason
        ? <BlockReason api={api} sessionId={sessionId} recorded={goal.blockedReason} operator={goal.operatorBlockReason} editable={goal.status === "blocked" && !goal.awaitingCompletionReview} />
        : <p>{attention?.summary}</p>}
      {attention?.command && <pre className={styles.command}>{attention.command}</pre>}
    </div>}

    {goal && <section className={styles.card} aria-label="Goal overview">
      <h3 className={styles.sectionTitle}>Goal <span className={styles.goalStatus}>{goal.status.replaceAll("_", " ")}</span>
        <GoalMonitoredBadge api={api} goalSessionId={sessionId} refreshKey={monitorsKey} onWatching={dropEndedMonitor} onOpenThread={onOpenMonitorThread} /></h3>
      <GoalInstructions key={sessionId} objective={goal.objective} />
      {plan && <div className={styles.goalSection}>
        <h4>Work in order</h4>
        {plan}
      </div>}
      {goal.completionCriteria.length > 0 && <div className={styles.goalSection}>
        <h4>Done when</h4>
        <ul className={styles.completion}>{goal.completionCriteria.map((criterion, index) => <li key={index}>{criterion}</li>)}</ul>
      </div>}
      <div className={styles.actions}>{chatActions}</div>
      {monitorOpen && onMonitor && <GoalMonitorForm goalTitle={brief.title} onClose={() => setMonitorOpen(false)}
        onStart={async (instruction, until, events) => { setMonitorStarted(await onMonitor(brief, instruction, until, events)); setMonitorOpen(false); }} />}
      {monitorStarted && <p className={styles.note} role="status">Butler is monitoring this goal in “{monitorStarted.threadTitle}”. <button type="button" className={styles.link} onClick={monitorStarted.open}>Open thread</button></p>}
    </section>}

    {brief.files.length > 0 && <div className={styles.files}>
      <span className={styles.label}>Files</span>
      {brief.files.slice(0, 8).map((file) => onOpenFile ? <button key={file.path} type="button" className={styles.fileChip} title={`Open ${file.path} in Code & files`} onClick={() => onOpenFile(file.path, brief.project.id)}>{file.path.split("/").pop()}</button> : <span key={file.path} className={styles.fileChip} title={file.path}>{file.path.split("/").pop()}</span>)}
      {brief.files.length > 8 && <span className={styles.muted}>+{brief.files.length - 8} more</span>}
    </div>}

    <h3 className={styles.sectionTitle}>Progress</h3>
    {olderBefore !== undefined && <button type="button" className={styles.link} disabled={older.loading} onClick={() => void loadOlder()}>{older.loading ? "Loading earlier turns…" : "Show earlier turns"}</button>}
    {older.error && <div className={styles.error} role="alert">{older.error}</div>}
    {unstepped.length > 0 && <div className={styles.recent}>
      {goal && goal.plan.length > 0 ? <button type="button" className={styles.stepHead} aria-expanded={openSteps.has("recent") || goal.activePlanIndex === undefined} onClick={() => toggleStep("recent")}>
        <span className={styles.stepText}><span>Turns not tied to a step</span><small>{unstepped.length}</small></span>
        {openSteps.has("recent") || goal.activePlanIndex === undefined ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
      </button> : null}
      {(!goal || !goal.plan.length || openSteps.has("recent") || goal.activePlanIndex === undefined) && turnList(unstepped)}
    </div>}
    {turns.length === 0 && <p className={styles.muted}>No turns yet.</p>}

    <div className={styles.footer}>
      <span className={styles.muted}>Full transcript · {brief.turnCount} {brief.turnCount === 1 ? "turn" : "turns"}{brief.subagentCount ? ` · ${brief.subagentCount} ${brief.subagentCount === 1 ? "subagent" : "subagents"}` : ""}</span>
      {workStage && <WorkStageLabel stage={workStage} />}
      {butlerCase && <ButlerStageLabel stage={butlerCase.stage} />}
      {butlerCase?.onOpen && <button type="button" className={styles.link} onClick={butlerCase.onOpen}>Open Butler check <ExternalLink size={12} aria-hidden="true" /></button>}
      {onOpenSnapshot && <button type="button" className={styles.link} aria-haspopup="dialog" onClick={() => onOpenSnapshot(brief.project)}>Project Snapshot <LayoutDashboard size={12} aria-hidden="true" /></button>}
      <button type="button" className={styles.link} onClick={() => onOpenChat(brief.project.id)}>Open full chat <ExternalLink size={12} aria-hidden="true" /></button>
    </div>
  </section>;
}
