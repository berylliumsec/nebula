import { Fragment, lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowDown, ArrowLeft, ArrowUp, Cpu, Check, ChevronDown, ChevronUp, Columns3, Eye, Square, ChevronRight, ExternalLink, Archive, Trash2, ListChecks, ListTodo, LockKeyhole, MessageSquare, MoreHorizontal, NotebookPen, PanelLeft, PanelRight, Pause, Pencil, Play, Plus, GitBranch, Search, SlidersHorizontal, Workflow, Send, X } from "lucide-react";
import { ButlerMonitorsBar, isMonitorWake, MonitorWakeCard, requestKey as monitorRequestKey, type MonitorEvents } from "../components/ButlerMonitors";
import { ApiError, type ApiClient } from "../api/client";
import { butlerCaseStage } from "../butlerStage";
import { chatStageName } from "./workStages";
import { Timestamp } from "../components/Timestamp";
import { ButlerStageLabel } from "../components/ButlerStageLabel";
import { WorkStageLabel } from "../components/WorkStageLabel";
import { GoalPeekPanel, useGoalPeek } from "../components/ButlerGoalPeek";
import { ALL_PROJECTS, NO_STAGE_FILTER, parseStageFilter, stageFilterActive, stageFilterOptions, stageFilterSummary, toggleStageFilter, type BoardStageFilter, SECTION_LABEL, VIEW_SECTION_LABEL, holdAllActive, holdBoardChats, isHoldable, releaseBoardHolds, releaseSummary, type BoardViewSection, type PlacedHold, boardElapsed, boardSectionOpen, boardStatusLabel, cancelProposedGoalChat, removeBoardChats, type BoardChatRemoval, isResumableIdle, listActiveGoals, listResumableIdle, resumeIdleGoals, goalChatProposalFromReceipt, parseBoardSectionState, sectionOfGoalStatus, startProposedGoalChat, toggleBoardSection, type BoardSectionOpenState, type GoalChatProposal, getButlerBoardIfChanged, groupButlerBoard, operatorActionCheckLabel, resolveOperatorAction, type OperatorActionOutcome, type OperatorActionRequest, listButlerThreadsIfChanged, type ButlerBoard, type ButlerBoardGroup, type ButlerBoardGrouping, type ButlerBoardItem, type ButlerBoardSectionGroup, type ButlerThread } from "../api/butlerBoard";
import { startBoardCoordination, stopBoardCoordination, type BoardCoordinationGroup } from "../api/butlerBoard";
import type { ChatSessionSummary, ChatStreamEvent, PersistedChatMessage } from "../api/types";
import { ButlerLiveWorkBlock, ButlerSavedWorkBlock, butlerAnswerText, butlerLiveWork, type ButlerLiveWork } from "../components/ButlerWork";
import { activityFromEvent, activityFromPendingTurn, type ThreadActivity } from "./butlerThreadActivity";
import { withFreshSessionRevision } from "../api/sessionRevision";
import { startVisiblePoll } from "../api/visiblePoll";
import { useConfirmation } from "../components/DialogSystem";
import { logCaughtDiagnostic } from "../diagnostics";
import { ButlerNightToggle } from "../components/ButlerNightToggle";
import { listButlerCheckInsIfChanged, type ButlerCheckIn } from "../api/butlerCheckIns";
import { ShellPushSettings } from "../components/ShellPushNotifications";
import { isNebulaShell, useCompactLayout } from "../hooks/useCompactLayout";
import { useProjectViewLease } from "../hooks/useProjectViewLease";
import { usePhoneKeyboard } from "../hooks/usePhoneKeyboard";
import { readStorage, removeStorage, writeStorage } from "../state/browserStorage";
import { useWorkspace } from "../state/WorkspaceContext";
import { askAboutTarget, askTrayProjects, askTraySummary, butlerQuestionAboutGoals, butlerThreadRequest, parseButlerExcerpts, parseButlerQuestion, readAskTray, withButlerExcerpts, butlerSideChatTabs, butlerRailOrder, writeAskTray, butlerThreadReservation, butlerThreadRuntime, butlerThreadTitle, butlerTitleSeed, filterBoardItems, projectPickerGroups } from "./butlerThreads";
import { ButlerCombinedAnswer, ButlerQuestionGoals } from "./ButlerCombinedAnswer";
import { ButlerProjectPicker } from "./ButlerProjectPicker";
import { ButlerRuntimePanel } from "./ButlerRuntimePanel";
import { routeGoalRuntime } from "../api/butlerGoalModels";
import { applyBulkRuntime, bulkRuntimeTally, runtimeLabel, subagentLabel, undoPlans, type BulkRuntimeOutcome, type BulkRuntimePlan } from "./butlerBulkRuntime";
import { useComposerAutosize } from "./useComposerAutosize";
import styles from "./ButlerModePage.module.css";
import { ButlerMarkdown } from "../components/ButlerMarkdown";
import { useButlerColumns } from "./useButlerColumns";
import { useChatQueue } from "./useChatQueue";
import { QueuedMessages } from "../components/QueuedMessages";
import { isSendNowShortcut, queuedDraftPlaceholder, sendNowShortcutLabel } from "../components/composerShortcuts";
import { useComposerHistory } from "../components/composerHistory";
import { CopyMessageButton } from "../components/CopyMessageButton";
import { SELECTION_NOTE_LIMIT } from "../components/selection/selectionActions";
// Already in the main bundle with the Butler panel.
import { MicrophoneIcon } from "../components/NebulaVoice";
import { ButlerOversight } from "../components/ButlerOversight";
import { ButlerMemory } from "../components/ButlerMemory";
import { useButlerPanelBridge } from "../state/ButlerPanelBridge";
import { butlerUnsavedSettingsMessage } from "../components/butlerSettingsDraft";
import { useOptionalWorkbenchDrafts } from "../state/WorkbenchDraftContext";
import type { ButlerBrief } from "../api/butlerBrief";
// Loaded when first opened, so the board itself stays as light as before.
const ProjectSnapshotPanel = lazy(() => import("../components/structured-result/ProjectSnapshotPanel").then((module) => ({ default: module.ProjectSnapshotPanel })));
const ButlerChatBrief = lazy(() => import("./ButlerChatBrief").then((module) => ({ default: module.ButlerChatBrief })));
const ButlerCodeSection = lazy(() => import("./ButlerCodeSection").then((module) => ({ default: module.ButlerCodeSection })));
const ButlerPhoneFiles = lazy(() => import("./ButlerPhoneFiles").then((module) => ({ default: module.ButlerPhoneFiles })));
const ButlerProjectsList = lazy(() => import("./ButlerProjectsList").then((module) => ({ default: module.ButlerProjectsList })));
const ButlerCheckIns = lazy(() => import("../components/ButlerCheckIns").then((module) => ({ default: module.ButlerCheckIns })));
const ReportWorkspace = lazy(() => import("../components/reports/ReportWorkspace").then((module) => ({ default: module.ReportWorkspace })));
const NotesPanel = lazy(() => import("../components/NotesPanel").then((module) => ({ default: module.NotesPanel })));
const ButlerChatPopup = lazy(() => import("./ButlerChatPopup").then((module) => ({ default: module.ButlerChatPopup })));

type Approval = Awaited<ReturnType<ApiClient["getApproval"]>>;
type ThreadMessageEdit = {
  message: PersistedChatMessage;
  originalIds: string[];
  text: string;
  prefix: string;
  request?: ReturnType<typeof butlerThreadRequest>;
  busy: boolean;
  error?: string;
};
type LiveTurn = { prompt: string; text: string; batchQuestion?: string; browserAction?: boolean; error?: string; done?: boolean };

const GROUPING_KEY = "nebula.butler-mode.grouping";
// Which board sections are open on this device ("<project or all>:<section>").
const SECTIONS_KEY = "nebula.butler-mode.sections";
// A phone's unsent question: iOS may close the app or reload its page at any time in the background.
const PHONE_DRAFT_KEY = "nebula.butler-mode.phone-draft";
// Threads a phone lists before it offers a search box.
const THREAD_SEARCH_FROM = 8;
type StateFilter = "waiting" | "working" | "failed";
const STATE_FILTER_TEXT: Record<StateFilter, { some: string; none: string }> = {
  waiting: { some: "that need you", none: "No goal chats need you right now." },
  working: { some: "that are working", none: "No goal chats are working right now." },
  failed: { some: "that failed", none: "No goal chats have failed." },
};
const STAGE_FILTER_KEY = "nebula.butler-mode.stage-filter";
// Which desktop side columns the operator hid, leaving the Butler thread on its own.
const HIDDEN_PANELS_KEY = "nebula.butler-mode.hidden-panels";
type HiddenPanels = { rail: boolean; board: boolean };
function parseHiddenPanels(value: string | null): HiddenPanels {
  try {
    const parsed = JSON.parse(value ?? "{}") as Partial<HiddenPanels>;
    return { rail: parsed.rail === true, board: parsed.board === true };
  } catch {
    // diagnostic-expected: an unreadable saved layout shows both columns.
    return { rail: false, board: false };
  }
}
// How far above the newest message the thread may sit before Jump to latest appears.
const LATEST_SLACK_PX = 80;
const THREAD_STATE_LABEL = { waiting: "Needs you", working: "Working", idle: "Answered", unanswered: "Not answered" } as const;
/** An idle thread is answered only when Core says Butler's answer is its newest message. */
const threadRailState = (state: ButlerThread["state"], answered: boolean | undefined) => state === "idle" && answered === false ? "unanswered" : state;

type Section = "board" | "checkins" | "code" | "oversight" | "memory" | "settings" | "projects" | "notes" | "reports";
const SECTIONS: Array<{ id: Section; label: string }> = [
  { id: "board", label: "Board" },
  { id: "checkins", label: "Check-ins" },
  { id: "code", label: "Code & files" },
  { id: "oversight", label: "Oversight" },
  { id: "memory", label: "Memory" },
  { id: "notes", label: "Notes" },
  { id: "reports", label: "Reports" },
  { id: "settings", label: "Settings" },
  { id: "projects", label: "All projects" },
];

function isSection(value: string | null): value is Section {
  return SECTIONS.some((item) => item.id === value);
}

/** A board item for a chat known only from its brief (an idle chat, say). */
function itemFromBrief(brief: ButlerBrief): ButlerBoardItem {
  return { sessionId: brief.sessionId, title: brief.title, project: brief.project, section: sectionOfGoalStatus(brief.goal?.status), state: brief.state, backend: brief.backend, model: brief.model, isSubagent: Boolean(brief.parentSessionId), updatedAt: brief.updatedAt, now: brief.attention?.summary };
}

/** Selected text added to Butler, with the operator's notes, sent ahead of their words. */
function withSelectedContext(prompt: string, drafts: Array<{ text: string; source: { label: string }; truncated?: boolean; note?: string }>): string {
  return withButlerExcerpts(prompt, drafts.map((draft) => ({ label: draft.source.label, text: draft.text, truncated: draft.truncated, note: draft.note })));
}

function chatPath(projectId: string, sessionId: string, turnId?: string): string {
  return `/projects/${encodeURIComponent(projectId)}/workbench?view=chat&session=${encodeURIComponent(sessionId)}${turnId ? `&turn=${encodeURIComponent(turnId)}` : ""}`;
}

function approvalDetail(approval: Approval | undefined): string | undefined {
  if (!approval) return undefined;
  const request = approval.exact_request as { tool_name?: unknown; arguments?: unknown };
  const tool = typeof request.tool_name === "string" ? request.tool_name : "Tool request";
  const args = request.arguments && typeof request.arguments === "object" ? JSON.stringify(request.arguments, null, 2) : "";
  const text = `${tool}${approval.target ? ` · ${approval.target}` : ""}${args ? `\n${args}` : ""}`;
  return text.length > 1200 ? `${text.slice(0, 1199)}…` : text;
}

function ButlerNotes({ projectId, compact }: { projectId: string; compact: boolean }) {
  const { api, providers, harnesses, observations, assets, evidence, resourceStatus, createObservation, updateObservation, deleteObservation } = useWorkspace();
  const evidenceOptions = useMemo(() => evidence.map((item) => ({ id: item.id, label: item.title })), [evidence]);
  const assetOptions = useMemo(() => assets.map((item) => ({ id: item.id, label: item.displayName })), [assets]);
  if (!api) return null;
  return <NotesPanel key={projectId} panelSessionKey={`butler:${projectId}`}
    api={api} engagementId={projectId} compactEditor={compact} providers={providers} harnesses={harnesses}
    initialNotes={observations} initialNotesReady={resourceStatus.notes.state === "ready" || resourceStatus.notes.state === "empty"}
    initialNotesLoading={resourceStatus.notes.state === "loading"} evidenceOptions={evidenceOptions} assetOptions={assetOptions}
    linksLoading={resourceStatus.assets.state === "loading" || resourceStatus.evidence.state === "loading"}
    createObservation={createObservation} updateObservation={updateObservation} deleteObservation={deleteObservation}
  />;
}

/**
 * Butler mode: talk to Butler in parallel threads beside a status board of
 * every project's chats. Core owns the board, threads and transcripts; the
 * URL owns the open thread and phone tab; this device remembers only how the
 * board is grouped.
 */
export function ButlerModePage() {
  const { api, coreState, engagement, engagements, providers, harnesses, resourceStatus, retryResource, selectEngagement, reconnect } = useWorkspace();
  const bridge = useButlerPanelBridge();
  const drafts = useOptionalWorkbenchDrafts();
  const butlerDrafts = drafts?.butlerDrafts ?? [];
  const [nightError, setNightError] = useState<string>();
  // The excerpt whose note is being written in the composer.
  const [noteEdit, setNoteEdit] = useState<{ index: number; text: string }>();
  // Annotations stay folded above the composer until opened; the next set starts folded again.
  const [annotationsOpen, setAnnotationsOpen] = useState(false);
  const hasAnnotations = butlerDrafts.length > 0;
  useEffect(() => { if (!hasAnnotations) setAnnotationsOpen(false); }, [hasAnnotations]);
  const navigate = useNavigate();
  const confirm = useConfirmation();
  // The iPhone app has no full Nebula behind Butler mode: nothing to exit to, and chats open as popups.
  const nativeShell = isNebulaShell();
  const compact = useCompactLayout();
  const keyboard = usePhoneKeyboard(compact);
  const [composerFocused, setComposerFocused] = useState(false);
  // Phone only: the status counts filter the board, and secondary controls fold away.
  const [phoneStateFilter, setPhoneStateFilter] = useState<StateFilter>();
  const stateFilter = compact ? phoneStateFilter : undefined;
  const [boardToolsOpen, setBoardToolsOpen] = useState(false);
  const [selectionMore, setSelectionMore] = useState(false);
  const [threadSearch, setThreadSearch] = useState("");
  const columns = useButlerColumns(!compact, styles.columnHandle);
  const [hidden, setHiddenState] = useState<HiddenPanels>(() => parseHiddenPanels(readStorage(HIDDEN_PANELS_KEY)));
  const setHidden = useCallback((update: (prior: HiddenPanels) => HiddenPanels) => setHiddenState((prior) => {
    const next = update(prior);
    writeStorage(HIDDEN_PANELS_KEY, JSON.stringify(next));
    return next;
  }), []);
  const railHidden = !compact && hidden.rail;
  const boardHidden = !compact && hidden.board;
  const messagesRef = useRef<HTMLDivElement | null>(null);
  // An opened thread starts at its latest message and follows Butler's
  // answer until the reader scrolls up to read; reaching the end resumes it.
  const followLatest = useRef(true);
  const [awayFromLatest, setAwayFromLatest] = useState(false);
  const measureLatest = useCallback(() => {
    const element = messagesRef.current;
    setAwayFromLatest(Boolean(element && element.scrollHeight - element.scrollTop - element.clientHeight > LATEST_SLACK_PX));
  }, []);
  const readerScrolled = useCallback(() => {
    const element = messagesRef.current;
    if (element) followLatest.current = element.scrollHeight - element.scrollTop - element.clientHeight <= LATEST_SLACK_PX;
    measureLatest();
  }, [measureLatest]);
  const jumpToLatest = () => {
    const element = messagesRef.current;
    followLatest.current = true;
    if (element) element.scrollTo({ top: element.scrollHeight });
  };
  const [params, setParams] = useSearchParams();
  const openThreadId = params.get("thread") ?? undefined;
  const openThreadIdRef = useRef(openThreadId);
  openThreadIdRef.current = openThreadId;
  const phoneTab = params.get("tab") === "threads" ? "threads" : "board";
  const sectionParam = params.get("section");
  const section: Section = isSection(sectionParam) ? sectionParam : "board";
  const sectionLabel = (item: typeof SECTIONS[number]) => item.id === "projects" && !nativeShell ? "Project snapshots" : item.label;
  // The chat whose brief is open, a project's ongoing Butler thread, and a file to open in Code & files.
  const briefId = params.get("chat") ?? undefined;
  const projectThreadId = params.get("pthread") ?? undefined;
  const openFilePath = params.get("file") ?? undefined;
  const openReportId = params.get("report") ?? undefined;
  // Reports keep their own address inside Butler mode: the section and the report.
  const reportRoute = useCallback((reportId?: string) => {
    const next = new URLSearchParams(window.location.search);
    next.set("section", "reports");
    if (reportId) next.set("report", reportId); else next.delete("report");
    return `${window.location.pathname}?${next.toString()}`;
  }, []);
  const [moreOpen, setMoreOpen] = useState(false);
  // The project Butler mode was opened from: new threads start there and Exit returns there.
  const originProject = params.get("project") ?? engagement?.id;

  const [board, setBoard] = useState<ButlerBoard>();
  const [boardError, setBoardError] = useState("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [grouping, setGrouping] = useState<ButlerBoardGrouping>(() => readStorage(GROUPING_KEY) === "attention" ? "attention" : "project");
  const [organizeOpen, setOrganizeOpen] = useState(false);
  const [stageFilter, setStageFilterState] = useState<BoardStageFilter>(() => parseStageFilter(readStorage(STAGE_FILTER_KEY)));
  const [stageOpen, setStageOpen] = useState(false);
  const setStageFilter = (next: BoardStageFilter) => { setStageFilterState(next); writeStorage(STAGE_FILTER_KEY, JSON.stringify(next)); };
  const filteringStages = stageFilterActive(stageFilter);
  // One key for effects: the poll and pages restart when the filter changes.
  const stageKey = JSON.stringify(stageFilter);
  const stages = useMemo(() => JSON.parse(stageKey) as BoardStageFilter, [stageKey]);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [sectionOpen, setSectionOpen] = useState<BoardSectionOpenState>(() => parseBoardSectionState(readStorage(SECTIONS_KEY)));
  // Completed goal chats load on request, by project ID or ALL_PROJECTS; ``count`` is Core's count they were read at.
  const [completed, setCompleted] = useState<Record<string, { items: ButlerBoardItem[]; nextOffset?: number; loading: boolean; error?: string; count: number }>>({});
  // Cards open the chat brief; the inline expansion stays for its approval controls.
  const [expanded] = useState<string>();
  const [approval] = useState<{ id: string; value?: Approval; error?: string }>();
  const [deciding, setDeciding] = useState<string>();
  const [actionNote, setActionNote] = useState<Record<string, string>>({});
  // Board selections live in this view. Idle Select all remembers what it ticked per group.
  const [selected, setSelected] = useState<Map<string, ButlerBoardItem>>(new Map());
  const [selectedAll, setSelectedAll] = useState<Record<string, string[]>>({});
  useEffect(() => { if (!selected.size) setSelectionMore(false); }, [selected.size]);
  const [selecting, setSelecting] = useState<string>();
  const [selectingActive, setSelectingActive] = useState(false);
  const [activeSelectionNote, setActiveSelectionNote] = useState<{ text: string; failed: boolean }>();
  const activeSelectionRequest = useRef<AbortController | undefined>(undefined);
  useLayoutEffect(() => () => activeSelectionRequest.current?.abort(), [search, stageKey, section, phoneTab, briefId]);
  const [resumeRun, setResumeRun] = useState<{ done: number; total: number }>();
  const [resumeSummary, setResumeSummary] = useState<{ text: string; failed: boolean }>();
  // Bulk runtime change: the panel, the running batch and its last result.
  const coordinationWrite = useRef(0);
  const [coordinationBusy, setCoordinationBusy] = useState(false);
  const [coordinationError, setCoordinationError] = useState("");
  const [collapsedCoordination, setCollapsedCoordination] = useState<Set<string>>(new Set());
  const [runtimeOpen, setRuntimeOpen] = useState(false);
  const [runtimeRun, setRuntimeRun] = useState<{ done: number; total: number; undo: boolean }>();
  const runtimeStop = useRef(false);
  const [runtimeResult, setRuntimeResult] = useState<{ plans: BulkRuntimePlan[]; outcomes: BulkRuntimeOutcome[]; undo: boolean; stopped: number }>();
  // Chats just held, for Undo; holding never asks first because release restores exactly what was held.
  const [heldUndo, setHeldUndo] = useState<{ placed: PlacedHold[]; count: number }>();
  const [holdBusy, setHoldBusy] = useState(false);
  // Each request being answered; the others stay answerable meanwhile.
  const [resolvingRequests, setResolvingRequests] = useState<ReadonlySet<string>>(new Set());
  const [requestError, setRequestError] = useState("");

  const [threads, setThreads] = useState<ButlerThread[]>([]);
  const [threadsError, setThreadsError] = useState("");
  const [messages, setMessages] = useState<Record<string, PersistedChatMessage[]>>({});
  // Each thread's live steps: the same Activity card a normal chat shows.
  const [activity, setActivity] = useState<Record<string, ThreadActivity>>({});
  // Butler's thinking and harness activity as this device's stream showed them.
  const [liveWork, setLiveWork] = useState<Record<string, ButlerLiveWork>>({});
  const [threadError, setThreadError] = useState<Record<string, string>>({});
  const [live, setLive] = useState<Record<string, LiveTurn>>({});
  // Goal chats Butler proposed or started in a thread on this device; the board keeps them durably.
  const [threadProposals, setThreadProposals] = useState<Record<string, GoalChatProposal[]>>({});
  const [draft, setDraft] = useState(() => compact ? readStorage(PHONE_DRAFT_KEY) ?? "" : "");
  useEffect(() => {
    if (!compact) return;
    if (draft) writeStorage(PHONE_DRAFT_KEY, draft); else removeStorage(PHONE_DRAFT_KEY);
  }, [compact, draft]);
  const [messageEdit, setMessageEdit] = useState<ThreadMessageEdit>();
  const messageReads = useRef(new Map<string, object>());
  const editTrigger = useRef<HTMLButtonElement>(null);
  const [target, setTarget] = useState<"new" | "reply">("new");
  const [creatingMonitor, setCreatingMonitor] = useState(false);
  useEffect(() => { setCreatingMonitor(false); }, [openThreadId]);
  // The goals attached to the unsent question, in the order they were added; this tab keeps them across a reload.
  const [about, setAbout] = useState<ButlerBoardItem[]>(readAskTray);
  // After four chips the rest fold into "+N more" until the operator expands them.
  const [trayExpanded, setTrayExpanded] = useState(false);
  // Goals the operator just cleared (or a project change dropped), for Undo.
  const [trayUndo, setTrayUndo] = useState<{ items: ButlerBoardItem[]; message: string }>();
  // The thread whose composer target was last chosen; a different ?thread=
  // (reload, deep link, Back/Forward) opens in Reply.
  const targetThread = useRef<string | undefined>(undefined);
  // The operator's pick for new threads; until then they start in the origin project.
  const [projectChoice, setNewThreadProject] = useState<string>();
  const newThreadProject = projectChoice ?? originProject;
  const [composerError, setComposerError] = useState("");
  const [starting, setStarting] = useState(false);
  // The message being sent while Core reads Butler's settings and reserves its thread: shown at once.
  const [pendingSend, setPendingSend] = useState<{ prompt: string; threadId?: string }>();
  const [stopping, setStopping] = useState(false);

  const boardEtag = useRef<string | undefined>(undefined);
  const threadsEtag = useRef<string | undefined>(undefined);
  const boardPoll = useRef<{ poke: () => void } | undefined>(undefined);
  const threadsPoll = useRef<{ poke: () => void } | undefined>(undefined);
  const streams = useRef(new Map<string, AbortController>());
  const previousThreadState = useRef(new Map<string, string>());
  const composerRef = useRef<HTMLTextAreaElement>(null);
  useComposerAutosize(composerRef, draft, 200, `${compact}:${phoneTab}:${openThreadId ?? projectThreadId ?? "new"}`);
  const focusSelectedQuestion = useRef(false);
  useLayoutEffect(() => {
    const composer = composerRef.current;
    if (!focusSelectedQuestion.current || !composer) return;
    focusSelectedQuestion.current = false;
    composer.focus();
  }, [about, compact, phoneTab, projectThreadId]);
  // The open thread's follow-ups: replies typed while Butler answers it. Core
  // sends them in order, even after this page closes.
  const threadQueue = useChatQueue(api, openThreadId && typeof api?.requestIfChanged === "function" ? openThreadId : "");
  const [clock, setClock] = useState(() => Date.now());

  useEffect(() => { const timer = window.setTimeout(() => setQuery(search), 300); return () => window.clearTimeout(timer); }, [search]);
  useEffect(() => { const timer = window.setInterval(() => setClock(Date.now()), 15_000); return () => window.clearInterval(timer); }, []);
  // The Check-ins badge: finished checks from the last 24 hours that need the operator, so an old backlog does not inflate it.
  const [checkInsNeedingYou, setCheckInsNeedingYou] = useState(0);
  useEffect(() => {
    if (!api) return undefined;
    const controller = new AbortController();
    let etag: string | undefined;
    const read = async () => {
      try {
        const answer = await listButlerCheckInsIfChanged(api, { days: 1, limit: 1 }, etag, controller.signal);
        if (answer) { etag = answer.etag; setCheckInsNeedingYou(answer.page.counts.needs_attention); }
      } catch (caught) {
        if (!controller.signal.aborted) void logCaughtDiagnostic("interface.butler_checkins.count_failed", "Butler check-in counts could not be read.", caught, "butler_checkins");
      }
    };
    void read();
    const timer = window.setInterval(() => { if (document.visibilityState !== "hidden") void read(); }, 30_000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [api]);
  useEffect(() => () => { for (const controller of streams.current.values()) controller.abort(); }, []);

  // The board: Core's cross-project read, polled while visible.
  useEffect(() => {
    if (!api || coreState !== "online") return;
    const controller = new AbortController();
    boardEtag.current = undefined;
    const poll = startVisiblePoll({
      intervalMs: 4000,
      maxIntervalMs: 20_000,
      signal: controller.signal,
      read: async (signal) => {
        try {
          const write = coordinationWrite.current;
          const answer = await getButlerBoardIfChanged(api, { q: query, stages }, boardEtag.current, signal);
          if (signal.aborted || write !== coordinationWrite.current) return "idle";
          setBoardError("");
          if (!answer) return "idle";
          boardEtag.current = answer.etag;
          setBoard(answer.board);
          return answer.board.states?.working || answer.board.states?.waiting ? "active" : "idle";
        } catch (caught) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.butler_mode.board_failed", "Butler mode could not read the status board.", caught, "butler_mode");
          setBoardError(caught instanceof Error ? caught.message : "Core could not read the status board.");
          return "idle";
        }
      },
    });
    boardPoll.current = poll;
    return () => controller.abort();
  }, [api, coreState, query, stages]);
  // A new stage filter drops the old board, so no card or bulk action from
  // the previous filter is shown or acted on until Core answers.
  const firstStageKey = useRef(stageKey);
  useEffect(() => { if (firstStageKey.current !== stageKey) { firstStageKey.current = stageKey; setBoard(undefined); } }, [stageKey]);

  // Threads: every project's Butler mode threads, newest first.
  useEffect(() => {
    if (!api || coreState !== "online") return;
    const controller = new AbortController();
    threadsEtag.current = undefined;
    const poll = startVisiblePoll({
      intervalMs: 3000,
      maxIntervalMs: 15_000,
      signal: controller.signal,
      read: async (signal) => {
        try {
          const answer = await listButlerThreadsIfChanged(api, threadsEtag.current, signal);
          setThreadsError("");
          if (!answer) return "idle";
          threadsEtag.current = answer.etag;
          setThreads(answer.threads);
          return answer.threads.some((item) => item.state === "working") ? "active" : "idle";
        } catch (caught) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.butler_mode.threads_failed", "Butler mode could not read its threads.", caught, "butler_mode");
          setThreadsError(caught instanceof Error ? caught.message : "Core could not read Butler's threads.");
          return "idle";
        }
      },
    });
    threadsPoll.current = poll;
    return () => controller.abort();
  }, [api, coreState]);

  const loadMessages = useCallback(async (sessionId: string, signal?: AbortSignal) => {
    if (!api) return;
    const read = {};
    messageReads.current.set(sessionId, read);
    try {
      const saved = (await api.listChatMessages(sessionId, signal)).filter((item) => item.role === "user" || item.role === "assistant");
      if (signal?.aborted || messageReads.current.get(sessionId) !== read) return;
      setMessages((current) => ({ ...current, [sessionId]: saved }));
      setThreadError((current) => { const next = { ...current }; delete next[sessionId]; return next; });
      return saved;
    } catch (caught) {
      if (signal?.aborted || messageReads.current.get(sessionId) !== read) return;
      void logCaughtDiagnostic("interface.butler_mode.thread_read_failed", "Butler mode could not read a thread.", caught, "butler_mode");
      setThreadError((current) => ({ ...current, [sessionId]: caught instanceof Error ? caught.message : "Core could not read this thread." }));
    } finally {
      if (messageReads.current.get(sessionId) === read) messageReads.current.delete(sessionId);
    }
  }, [api]);

  useEffect(() => { if (openThreadId) void loadMessages(openThreadId); }, [openThreadId, loadMessages]);
  useLayoutEffect(() => { followLatest.current = true; }, [openThreadId]);

  // A thread working without this device's stream (a reload, another device,
  // or a turn Core resumed after a restart): read its steps from Core.
  const openThreadWorking = threads.some((item) => item.sessionId === openThreadId && item.state !== "idle");
  useEffect(() => {
    if (!api || !openThreadId || !openThreadWorking) return;
    const sessionId = openThreadId;
    const controller = new AbortController();
    let seenTurn: string | undefined;
    startVisiblePoll({
      intervalMs: 3000,
      maxIntervalMs: 15_000,
      signal: controller.signal,
      read: async (signal) => {
        if (streams.current.has(sessionId)) return "idle";
        try {
          const turn = await api.getPendingChatTurn(sessionId, signal);
          // Core started another response, such as a queued reply: show the
          // message it answers.
          if (turn && seenTurn !== undefined && turn.id !== seenTurn) void loadMessages(sessionId);
          if (turn) seenTurn = turn.id;
          setActivity((current) => {
            if (!turn) { if (!current[sessionId]) return current; const next = { ...current }; delete next[sessionId]; return next; }
            return { ...current, [sessionId]: activityFromPendingTurn(turn) };
          });
          return turn ? "active" : "stop";
        } catch (caught) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.butler_mode.thread_activity_failed", "Butler mode could not read a thread's steps.", caught, "butler_mode");
          return "idle";
        }
      },
    });
    return () => controller.abort();
  }, [api, openThreadId, openThreadWorking, loadMessages]);

  // Core moved one of the open thread's queued replies (sent it, or settled
  // it): read the thread again. A quick answer can start and finish between
  // two reads of the thread list, so its state alone may never change.
  const queueSignature = threadQueue.queue?.items.map((item) => `${item.id}:${item.status}:${item.turn_id ?? ""}`).join("|") ?? "";
  const seenQueue = useRef({ sessionId: "", signature: "" });
  useEffect(() => {
    if (!openThreadId || !threadQueue.queue) return;
    const seen = seenQueue.current;
    seenQueue.current = { sessionId: openThreadId, signature: queueSignature };
    if (seen.sessionId !== openThreadId || seen.signature === queueSignature || streams.current.has(openThreadId)) return;
    void loadMessages(openThreadId);
    threadsEtag.current = undefined;
    threadsPoll.current?.poke();
  }, [openThreadId, queueSignature, threadQueue.queue, loadMessages]);

  // A thread Core finished (on this device or another) shows its saved answer.
  useEffect(() => {
    for (const thread of threads) {
      const before = previousThreadState.current.get(thread.sessionId);
      previousThreadState.current.set(thread.sessionId, thread.state);
      if (before && before !== thread.state && thread.sessionId === openThreadId && !streams.current.has(thread.sessionId)) void loadMessages(thread.sessionId);
    }
  }, [threads, openThreadId, loadMessages]);

  const openThread = useCallback((sessionId: string | undefined, projectOnly = false) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      if (sessionId) { next.set("thread", sessionId); next.set("tab", "threads"); } else next.delete("thread");
      if (projectOnly && sessionId) next.set("reply", "project"); else next.delete("reply");
      next.delete("pthread");
      return next;
    }, { replace: false });
    targetThread.current = sessionId;
    setTarget(sessionId ? "reply" : "new");
  }, [setParams]);

  useEffect(() => {
    if (openThreadId === targetThread.current) return;
    targetThread.current = openThreadId;
    setTarget(openThreadId ? "reply" : "new");
  }, [openThreadId]);

  const setPhoneTab = (tab: "board" | "threads") => setParams((current) => { const next = new URLSearchParams(current); next.set("tab", tab); if (tab === "board") { next.delete("thread"); next.delete("reply"); } return next; });

  const updateParams = useCallback((change: (next: URLSearchParams) => void) => setParams((current) => { const next = new URLSearchParams(current); change(next); return next; }), [setParams]);
  const setSection = (value: Section) => { setMoreOpen(false); if (value !== "code") setHidden((prior) => prior.board ? { ...prior, board: false } : prior); updateParams((next) => {
    if (value === "board") next.delete("section"); else next.set("section", value);
    next.delete("chat");
    if (value !== "code") next.delete("file");
    if (value !== "reports") next.delete("report");
    // Settings borrows the Butler panel, which can show one place at a time.
    if (value === "settings") next.delete("pthread");
    next.set("tab", "board");
  }); };
  const openBrief = useCallback((sessionId: string) => updateParams((next) => { next.set("chat", sessionId); next.delete("section"); next.delete("file"); next.set("tab", "board"); }), [updateParams]);
  const closeBrief = useCallback(() => updateParams((next) => next.delete("chat")), [updateParams]);
  const openProjectThread = (projectId: string) => {
    selectEngagement(projectId);
    updateParams((next) => { next.set("pthread", projectId); next.delete("thread"); if (next.get("section") === "settings") next.delete("section"); next.set("tab", "threads"); });
  };
  const openFile = (path: string, projectId: string) => {
    selectEngagement(projectId);
    updateParams((next) => { next.set("section", "code"); next.set("file", path); next.delete("chat"); next.set("tab", "board"); });
  };

  // A project thread and Butler's settings belong to the selected project.
  useEffect(() => { if (projectThreadId && engagement?.id !== projectThreadId && engagements.some((item) => item.id === projectThreadId)) selectEngagement(projectThreadId); }, [projectThreadId, engagement?.id, engagements, selectEngagement]);

  // Lend the Butler panel a place: Settings shows Butler's own settings; a project thread shows its conversation.
  const [chatHost, setChatHost] = useState<HTMLElement | null>(null);
  const [settingsHost, setSettingsHost] = useState<HTMLElement | null>(null);
  const embedPanel = bridge?.embed;
  useLayoutEffect(() => {
    if (!embedPanel) return;
    if (section === "settings" && settingsHost) embedPanel({ host: settingsHost, view: "more" });
    else if (projectThreadId && chatHost) embedPanel({ host: chatHost, view: "chat" });
    else embedPanel(undefined);
  }, [embedPanel, section, settingsHost, projectThreadId, chatHost]);
  useEffect(() => () => embedPanel?.(undefined), [embedPanel]);

  const exit = () => navigate(originProject ? `/projects/${encodeURIComponent(originProject)}/workbench` : "/");

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (organizeOpen) { setOrganizeOpen(false); return; }
      if (stageOpen) { setStageOpen(false); return; }
      if (moreOpen) { setMoreOpen(false); return; }
      const active = document.activeElement;
      if (active instanceof HTMLElement && active.closest("[role=dialog]")) return;
      if (briefId) { closeBrief(); return; }
      if (!nativeShell) exit();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  // The search filters loaded cards as the operator types; Core's search (debounced) then fills in the rest.
  const searchedItems = useMemo(() => filterBoardItems(board?.items ?? [], search).filter((item) => !stateFilter || item.state === stateFilter), [board, search, stateFilter]);
  const searchedCompleted = useMemo(() => stateFilter ? {} : Object.fromEntries(Object.entries(completed).map(([key, page]) => [key, filterBoardItems(page.items, search)])), [completed, search, stateFilter]);
  // Core's counts hold once its search caught up with the box; until then the matched cards count.
  const coreCounts = !stateFilter && search.trim() === query.trim();
  const groups = useMemo(() => groupButlerBoard(searchedItems, grouping, { projects: coreCounts ? board?.projects : [], completed: searchedCompleted, coreCounts }), [searchedItems, grouping, board, searchedCompleted, coreCounts]);
  const searching = search.trim().length > 0;
  const matchedChats = groups.reduce((sum, group) => sum + group.total, 0);
  const matchedProjects = coreCounts && board ? board.projects.length : new Set(searchedItems.map((item) => item.project.id)).size;
  const stageOptions = useMemo(() => stageFilterOptions(board, stageFilter), [board, stageFilter]);
  const stageTotal = board ? board.counts.active + board.counts.idle + board.counts.completed : 0;
  const openThreadSummary = threads.find((item) => item.sessionId === openThreadId);
  const sideTabs = useMemo(() => butlerSideChatTabs(threads, openThreadId ?? undefined), [threads, openThreadId]);
  // The thread or side chat this open side chat branched from.
  const openSideParent = openThreadSummary?.sideOf ? threads.find((item) => item.sessionId === (openThreadSummary.forkedFromSessionId ?? openThreadSummary.sideOf)) ?? threads.find((item) => item.sessionId === openThreadSummary.sideOf) : undefined;
  const inheritedCount = openThreadSummary?.sideOf ? openThreadSummary.inheritedMessageCount ?? 0 : 0;
  const [sideStarting, setSideStarting] = useState(false);
  const [sideError, setSideError] = useState<string>();
  /** Branches ``thread`` into a side chat after ``messageId``, or after Butler's latest reply, and opens it. */
  const startSideChat = async (thread: ButlerThread, messageId?: string) => {
    if (!api || sideStarting) return;
    setSideStarting(true);
    setSideError(undefined);
    try {
      const created = await api.startButlerSideChat(thread.sessionId, messageId);
      const now = new Date().toISOString();
      setThreads((existing) => [{ sessionId: created.id, title: created.title, project: thread.project, state: "idle", updatedAt: now, createdAt: now, sideOf: thread.sideOf ?? thread.sessionId, forkedFromSessionId: thread.sessionId, forkedFromMessageId: messageId }, ...existing.filter((item) => item.sessionId !== created.id)]);
      threadsEtag.current = undefined;
      threadsPoll.current?.poke();
      openThread(created.id);
      window.setTimeout(() => composerRef.current?.focus(), 0);
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.side_chat_failed", "Butler mode could not start a side chat.", caught, "butler_mode");
      setSideError(`${caught instanceof Error ? caught.message : "Core could not start the side chat."} The thread is unchanged.`);
    } finally {
      setSideStarting(false);
    }
  };
  // Archive or delete the open thread. Core keeps an archived thread in the
  // project's archived chats; Butler mode lists only unarchived threads.
  const [confirmDelete, setConfirmDelete] = useState<string>();
  const [threadAction, setThreadAction] = useState<{ sessionId: string; busy?: "archive" | "delete"; error?: string }>();
  // Threads ticked in the list for Archive or Delete together.
  const [threadPicks, setThreadPicks] = useState<Set<string>>(() => new Set());
  const [bulkBusy, setBulkBusy] = useState<"archive" | "delete">();
  const [bulkConfirm, setBulkConfirm] = useState(false);
  const [bulkNote, setBulkNote] = useState<{ text: string; failed: boolean }>();
  // The open thread's name while the operator edits it.
  const [rename, setRename] = useState<{ sessionId: string; draft: string; busy?: boolean; error?: string }>();
  useEffect(() => { setConfirmDelete(undefined); setThreadAction(undefined); setRename(undefined); }, [openThreadId]);
  // Renames a thread in Core; Butler then leaves the operator's name alone.
  const renameThread = async (sessionId: string) => {
    if (!api || !rename || rename.sessionId !== sessionId || rename.busy) return;
    const title = rename.draft.replace(/\s+/g, " ").trim();
    const current = threads.find((item) => item.sessionId === sessionId);
    if (!title || title === current?.title) { setRename(undefined); return; }
    setRename({ ...rename, busy: true, error: undefined });
    try {
      const write = async () => api.renameChatSession(sessionId, { title, expectedRevision: (await api.getChatSession(sessionId)).revision });
      let updated: ChatSessionSummary;
      try {
        updated = await write();
      } catch (caught) {
        // Butler naming the thread at the same moment moves its revision; the operator's name still wins.
        if (!(caught instanceof ApiError) || caught.status !== 409) throw caught;
        updated = await write();
      }
      setThreads((items) => items.map((item) => item.sessionId === sessionId ? { ...item, title: updated.title } : item));
      // Close only the field this save came from, not one opened since.
      setRename((prior) => prior?.sessionId === sessionId && prior.busy ? undefined : prior);
      threadsEtag.current = undefined;
      threadsPoll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.thread_rename_failed", "Butler mode could not rename a thread.", caught, "butler_mode");
      setRename((prior) => prior?.sessionId === sessionId && prior.busy ? { ...prior, busy: false, error: `${caught instanceof Error ? caught.message : "Core could not rename this thread."} The name is unchanged.` } : prior);
    }
  };
  // Tells the open goal card to reread its monitors: a removed thread's end with it.
  const [threadRemovals, setThreadRemovals] = useState(0);
  // Archives or deletes one thread in Core and drops it from Butler mode; throws when Core refuses.
  const applyThreadRemoval = async (client: ApiClient, sessionId: string, action: "archive" | "delete", then?: string) => {
    if (action === "archive") await client.setChatSessionArchived(sessionId, true);
    else await client.deleteChatSession(sessionId);
    setThreadRemovals((count) => count + 1);
    setThreads((current) => current.filter((item) => item.sessionId !== sessionId));
    setMessages((current) => { const next = { ...current }; delete next[sessionId]; return next; });
    setThreadPicks((current) => { if (!current.has(sessionId)) return current; const next = new Set(current); next.delete(sessionId); return next; });
    // The operator may have opened another thread while Core answered; that one stays open.
    if (openThreadIdRef.current === sessionId) openThread(then);
  };
  const removeThread = async (sessionId: string, action: "archive" | "delete", then?: string) => {
    if (!api) return;
    setThreadAction({ sessionId, busy: action });
    const sides = threads.filter((item) => item.sideOf === sessionId);
    let removedSides = 0;
    try {
      // A thread's side chats go with it: they branch from it and are listed under it.
      for (const side of sides) { await applyThreadRemoval(api, side.sessionId, action); removedSides += 1; }
      await applyThreadRemoval(api, sessionId, action, then);
      setConfirmDelete((current) => current === sessionId ? undefined : current);
      setThreadAction((current) => current?.sessionId === sessionId ? undefined : current);
      threadsEtag.current = undefined;
      threadsPoll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic(action === "archive" ? "interface.butler_mode.thread_archive_failed" : "interface.butler_mode.thread_delete_failed", action === "archive" ? "Butler mode could not archive a thread." : "Butler mode could not delete a thread.", caught, "butler_mode");
      setThreadAction({ sessionId, error: `${caught instanceof Error ? caught.message : `Core could not ${action} this thread.`} ${removedSides ? `The thread is unchanged, but ${removedSides} of its side ${removedSides === 1 ? "chat was" : "chats were"} already ${action === "archive" ? "archived" : "deleted"}.` : "The thread is unchanged."}` });
    }
  };
  /** Archives a side chat from its tab and returns to the thread it belongs to. */
  const closeSideChat = async (side: ButlerThread) => {
    await removeThread(side.sessionId, "archive", side.sideOf);
  };
  const runningThreads = threads.filter((item) => item.state === "working").length;
  const threadRunning = (thread: ButlerThread) => (messageEdit?.busy && messageEdit.message.sessionId === thread.sessionId) || thread.state === "working" || streams.current.has(thread.sessionId) || Boolean(live[thread.sessionId] && !live[thread.sessionId].error);
  const pickableThreads = threads.filter((thread) => !threadRunning(thread));
  const pickedThreads = pickableThreads.filter((thread) => threadPicks.has(thread.sessionId));
  const allThreadsPicked = pickableThreads.length > 0 && pickedThreads.length === pickableThreads.length;
  const toggleThreadPick = (sessionId: string) => {
    setBulkNote(undefined);
    setBulkConfirm(false);
    setThreadPicks((current) => { const next = new Set(current); if (next.has(sessionId)) next.delete(sessionId); else next.add(sessionId); return next; });
  };
  // One request at a time so each thread reports its own result; the rest still run when one fails.
  const removePickedThreads = async (action: "archive" | "delete") => {
    if (!api || bulkBusy || pickedThreads.length === 0) return;
    setBulkBusy(action);
    setBulkNote(undefined);
    let done = 0;
    const failures: string[] = [];
    // A picked thread's side chats go first, then the thread itself.
    const pickedIds = new Set(pickedThreads.map((thread) => thread.sessionId));
    const withSides = pickedThreads.flatMap((thread) => [...threads.filter((item) => item.sideOf === thread.sessionId && !pickedIds.has(item.sessionId)), thread]);
    for (const thread of withSides) {
      try {
        await applyThreadRemoval(api, thread.sessionId, action);
        done += 1;
      } catch (caught) {
        void logCaughtDiagnostic(action === "archive" ? "interface.butler_mode.thread_archive_failed" : "interface.butler_mode.thread_delete_failed", action === "archive" ? "Butler mode could not archive a selected thread." : "Butler mode could not delete a selected thread.", caught, "butler_mode");
        failures.push(`${thread.title}: ${caught instanceof Error ? caught.message : "Core refused"}`);
      }
    }
    const verb = action === "archive" ? "Archived" : "Deleted";
    setBulkNote(failures.length
      ? { failed: true, text: `${verb} ${done} of ${done + failures.length}. Unchanged — ${failures.join("; ")}` }
      : { failed: false, text: `${verb} ${done} ${done === 1 ? "thread" : "threads"}.` });
    setBulkConfirm(false);
    setBulkBusy(undefined);
    threadsEtag.current = undefined;
    threadsPoll.current?.poke();
  };
  const visibleProjects = useMemo(() => engagements.filter((item) => item.status !== "archived"), [engagements]);
  // These sections read from the project's own worker, which stops when the project is idle.
  // Butler mode has no project in its address, so it tells Core itself that one is on screen.
  const sectionProject = engagement?.id ?? originProject;
  const readsProject = (section === "oversight" || section === "notes" || section === "reports" || section === "code") && !(compact && phoneTab === "threads");
  useProjectViewLease(api, readsProject && visibleProjects.some((item) => item.id === sectionProject) ? sectionProject : undefined);

  const toggleGroup = (key: string) => setCollapsed((current) => { const next = new Set(current); if (next.has(key)) next.delete(key); else next.add(key); return next; });

  const toggleSection = (groupKey: string, value: BoardViewSection) => {
    const next = toggleBoardSection(sectionOpen, groupKey, value);
    setSectionOpen(next);
    writeStorage(SECTIONS_KEY, JSON.stringify(next));
  };

  // Core's exact Completed count for a project, or across projects.
  const coreCompleted = useCallback((scope: string) => scope === ALL_PROJECTS ? board?.counts.completed ?? 0 : board?.projects.find((item) => item.id === scope)?.counts.completed ?? 0, [board]);
  // Completed pages belong to one search and stage filter; a page for another is dropped.
  const readKey = `${query}\u0000${stageKey}`;
  const queryRef = useRef(readKey);
  queryRef.current = readKey;
  const loadCompleted = useCallback(async (scope: string, offset: number, count: number) => {
    if (!api) return;
    const asked = readKey;
    setCompleted((current) => ({ ...current, [scope]: { items: current[scope]?.items ?? [], nextOffset: current[scope]?.nextOffset, loading: true, count } }));
    try {
      const answer = await getButlerBoardIfChanged(api, { q: query, stages, section: "completed", projectId: scope === ALL_PROJECTS ? undefined : scope, offset, limit: 50 }, undefined);
      if (queryRef.current !== asked) return;
      const page = answer?.board;
      setCompleted((current) => ({ ...current, [scope]: { loading: false, count, items: offset ? [...(current[scope]?.items ?? []), ...(page?.items ?? [])] : page?.items ?? [], nextOffset: page?.nextOffset } }));
    } catch (caught) {
      if (queryRef.current !== asked) return;
      void logCaughtDiagnostic("interface.butler_mode.completed_failed", "Butler mode could not list completed goal chats.", caught, "butler_mode");
      setCompleted((current) => ({ ...current, [scope]: { items: current[scope]?.items ?? [], nextOffset: current[scope]?.nextOffset, loading: false, count, error: caught instanceof Error ? caught.message : "Core could not list completed goal chats." } }));
    }
  }, [api, query, stages, readKey]);
  useEffect(() => { setCompleted({}); }, [readKey]);
  // An open Completed section reads its first page, and again when Core's count changes.
  useEffect(() => {
    for (const group of groups) {
      if (!boardSectionOpen(sectionOpen, group.key, "completed")) continue;
      const count = coreCompleted(group.key);
      const page = completed[group.key];
      if (!count || page?.loading || page?.count === count) continue;
      void loadCompleted(group.key, 0, count);
    }
  }, [groups, sectionOpen, completed, coreCompleted, loadCompleted]);

  const decide = async (item: ButlerBoardItem, decision: "approve" | "reject") => {
    if (!api || !item.attention?.actionId) return;
    setDeciding(item.sessionId);
    try {
      await api.decideApproval(item.attention.actionId, { decision });
      // Core reports the chat's new state on the next board read.
      setActionNote((current) => ({ ...current, [item.sessionId]: decision === "approve" ? "Approval sent. Waiting for Core to resume the chat…" : "Denied. Waiting for Core to update the chat…" }));
      boardEtag.current = undefined;
      boardPoll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.approval_failed", "Butler mode could not record an approval decision.", caught, "butler_mode");
      setActionNote((current) => ({ ...current, [item.sessionId]: `${caught instanceof Error ? caught.message : "Core could not record the decision."} Retry, or open the chat.` }));
    } finally {
      setDeciding(undefined);
    }
  };

  const stopChat = async (item: ButlerBoardItem) => {
    if (!api || !item.turnId) return;
    const approved = await confirm({ title: `Stop "${item.title}"?`, message: "The chat's current response stops. Work it already did is kept, and you can send it a new message later.", confirmLabel: "Stop response", tone: "danger" });
    if (!approved) return;
    try {
      await api.cancelChatTurn(item.turnId);
      setActionNote((current) => ({ ...current, [item.sessionId]: "Stop requested. Waiting for Core to confirm…" }));
      boardEtag.current = undefined;
      boardPoll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.stop_failed", "Butler mode could not stop a chat.", caught, "butler_mode");
      setActionNote((current) => ({ ...current, [item.sessionId]: `${caught instanceof Error ? caught.message : "Core could not stop the response."} Retry, or open the chat.` }));
    }
  };

  // Archive hides whole goal chats from the board (restorable from the chat list); Delete removes them for good.
  // Core refuses both while a response runs; a refused card keeps Core's reason.
  const [removeRun, setRemoveRun] = useState<{ removal: BoardChatRemoval; done: number; total: number }>();
  const removeChats = async (items: ButlerBoardItem[], removal: BoardChatRemoval) => {
    if (!api || !items.length || removeRun) return;
    const one = items.length === 1;
    const noun = one ? `"${items[0].title}"` : `${items.length} goal chats`;
    const approved = await confirm(removal === "delete"
      ? { title: `Delete ${noun}?`, message: `Core deletes ${one ? "this chat" : "these chats"} with ${one ? "its" : "their"} goal and transcript. This cannot be undone.`, confirmLabel: one ? "Delete chat" : `Delete ${items.length}`, tone: "danger" }
      : { title: `Archive ${noun}?`, message: `${one ? "The chat leaves" : "The chats leave"} the board. Restore ${one ? "it" : "them"} from the chat list's Archived view.`, confirmLabel: one ? "Archive chat" : `Archive ${items.length}` });
    if (!approved) return;
    setRemoveRun({ removal, done: 0, total: items.length }); setResumeSummary(undefined);
    try {
      const { removed, failed } = await removeBoardChats(api, items, removal, (done) => setRemoveRun({ removal, done, total: items.length }));
      setBoard((current) => current && { ...current, items: current.items.filter((entry) => !removed.has(entry.sessionId)) });
      setSelected((current) => new Map([...current].filter(([id]) => !removed.has(id))));
      for (const entry of failed) if (entry.current) amendSelected(entry.sessionId, entry.current);
      if (briefIdRef.current && removed.has(briefIdRef.current)) closeBrief();
      setActionNote((current) => {
        const next = { ...current };
        for (const id of removed) delete next[id];
        for (const entry of failed) next[entry.sessionId] = `Not ${removal === "delete" ? "deleted" : "archived"}: ${entry.error}`;
        return next;
      });
      const verb = removal === "delete" ? "Deleted" : "Archived";
      if (failed.length) void logCaughtDiagnostic(`interface.butler_mode.${removal}_refused`, `Core did not ${removal} some goal chats.`, new Error(`${failed.length} of ${items.length} not removed: ${failed[0].error}`), "butler_mode");
      if (!one || failed.length) setResumeSummary(failed.length
        ? { text: `${verb} ${removed.size} of ${items.length}. ${failed.length} ${failed.length === 1 ? "stayed; its card says" : "stayed; their cards say"} why.`, failed: true }
        : { text: `${verb} ${removed.size} ${removed.size === 1 ? "chat" : "chats"}.`, failed: false });
    } finally {
      setRemoveRun(undefined);
      refreshBoard();
    }
  };

  // A chat's transcript opens over Butler mode; clicking outside returns to the board.
  const [popup, setPopup] = useState<{ sessionId: string; title: string; projectId: string }>();
  const [snapshot, setSnapshot] = useState<{ projectId: string; projectName: string; sessionId?: string; minimized: boolean }>();
  const openPopup = (sessionId: string, title: string, projectId: string) => setPopup({ sessionId, title, projectId });

  const decideAction = async (sessionId: string, actionId: string, decision: "approve" | "reject") => {
    if (!api) return;
    setDeciding(sessionId);
    try {
      await api.decideApproval(actionId, { decision });
      setActionNote((current) => ({ ...current, [sessionId]: decision === "approve" ? "Approval sent. Waiting for Core to resume the chat…" : "Denied. Waiting for Core to update the chat…" }));
      boardEtag.current = undefined;
      boardPoll.current?.poke();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.approval_failed", "Butler mode could not record an approval decision.", caught, "butler_mode");
      setActionNote((current) => ({ ...current, [sessionId]: `${caught instanceof Error ? caught.message : "Core could not record the decision."} Retry, or open the chat.` }));
    } finally {
      setDeciding(undefined);
    }
  };

  const toggleSelected = (item: ButlerBoardItem) => setSelected((current) => {
    const next = new Map(current);
    if (next.has(item.sessionId)) next.delete(item.sessionId); else next.set(item.sessionId, item);
    return next;
  });
  // Select or clear every card a section shows (Active, Held): the cards the poll returned.
  const toggleLoaded = (items: ButlerBoardItem[], on: boolean) => setSelected((current) => {
    const next = new Map(current);
    for (const item of items) { if (on) next.set(item.sessionId, item); else next.delete(item.sessionId); }
    return next;
  });
  const clearSelected = () => { setSelected(new Map()); setSelectedAll({}); };
  /** Records what Core accepted on a ticked chat, for one the board does not list and so never refreshes. */
  const amendSelected = (sessionId: string, change: Partial<ButlerBoardItem>) => setSelected((current) => {
    const item = current.get(sessionId);
    return item ? new Map(current).set(sessionId, { ...item, ...change }) : current;
  });
  const selectAllActive = async () => {
    if (!api || activeSelectionRequest.current) return;
    const request = new AbortController();
    activeSelectionRequest.current = request;
    setSelectingActive(true);
    setActiveSelectionNote(undefined);
    try {
      const items = await listActiveGoals(api, { q: search.trim(), stages }, request.signal);
      if (request.signal.aborted) return;
      if (!items.length) {
        setActiveSelectionNote({ text: "No active goals match the board.", failed: false });
        return;
      }
      setSelected(new Map(items.map((item) => [item.sessionId, item])));
      setSelectedAll({});
      setRuntimeOpen(false);
    } catch (caught) {
      if (request.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.active_list_failed", "Butler mode could not list active goal chats to select.", caught, "butler_mode");
      const message = caught instanceof Error ? caught.message : "Core could not list active goals.";
      setActiveSelectionNote({ text: `${message} Retry Select all active.`, failed: true });
    } finally {
      activeSelectionRequest.current = undefined;
      setSelectingActive(false);
    }
  };
  const allSelectedIn = (groupKey: string) => (selectedAll[groupKey]?.length ?? 0) > 0 && selectedAll[groupKey].every((id) => selected.has(id));
  // Select all reads Core's full idle list for the group, not only the cards the poll returned.
  const toggleSelectAll = async (groupKey: string) => {
    if (!api) return;
    if (allSelectedIn(groupKey)) {
      const ids = new Set(selectedAll[groupKey]);
      setSelected((current) => new Map([...current].filter(([id]) => !ids.has(id))));
      setSelectedAll((current) => { const next = { ...current }; delete next[groupKey]; return next; });
      return;
    }
    setSelecting(groupKey);
    try {
      const items = await listResumableIdle(api, { q: query, stages, projectId: groupKey === ALL_PROJECTS ? undefined : groupKey });
      setSelected((current) => { const next = new Map(current); for (const item of items) next.set(item.sessionId, item); return next; });
      setSelectedAll((current) => ({ ...current, [groupKey]: items.map((item) => item.sessionId) }));
      if (!items.length) setResumeSummary({ text: "No paused or blocked goals to select here.", failed: false });
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.resume_list_failed", "Butler mode could not list idle goal chats to select.", caught, "butler_mode");
      setResumeSummary({ text: `${caught instanceof Error ? caught.message : "Core could not list idle goal chats."} Retry Select all.`, failed: true });
    } finally {
      setSelecting(undefined);
    }
  };
  const runtimeCatalog = useMemo(() => ({ providers, harnesses }), [providers, harnesses]);
  const runtimeCatalogStatus = { providers: resourceStatus.providers.state, harnesses: resourceStatus.harnesses.state };
  // Read again whichever list is not loaded; the workspace records each failure.
  const retryRuntimeCatalog = useCallback(async () => {
    const lists = (["providers", "harnesses"] as const).filter((resource) => resourceStatus[resource].state !== "ready");
    await Promise.allSettled(lists.map((resource) => retryResource(resource)));
  }, [resourceStatus, retryResource]);
  // Switch the runtime one Core write per chat; each card keeps its own outcome.
  const runRuntime = async (plans: BulkRuntimePlan[], undo = false) => {
    if (!api || runtimeRun) return;
    const work = plans.filter((plan) => !plan.skip);
    setRuntimeOpen(false);
    setRuntimeResult(undefined);
    runtimeStop.current = false;
    setRuntimeRun({ done: 0, total: work.length, undo });
    const byId = new Map(plans.map((plan) => [plan.item.sessionId, plan]));
    setActionNote((current) => {
      const next = { ...current };
      for (const plan of plans) {
        if (plan.skip) next[plan.item.sessionId] = plan.skip === "Already on this runtime" ? plan.skip : `Not switched: ${plan.skip}`;
        else next[plan.item.sessionId] = "Switching runtime…";
      }
      return next;
    });
    const outcomes = await applyBulkRuntime(api, plans, (done, outcome) => {
      setRuntimeRun({ done, total: work.length, undo });
      const plan = byId.get(outcome.sessionId);
      const label = [
        plan?.to ? runtimeLabel(runtimeCatalog, plan.to, plan.effort?.value) : plan?.effort ? `${plan.effort.value} effort` : "",
        plan?.subagents ? subagentLabel(runtimeCatalog, plan.subagents) : "",
      ].filter(Boolean).join(" · ") || "the new runtime";
      setActionNote((current) => ({
        ...current,
        [outcome.sessionId]: outcome.error
          ? `Not switched: ${outcome.error}`
          : outcome.queued
            ? `Switches to ${label} when this turn ends`
            : undo ? `Back on ${label}` : `Switched to ${label}`,
      }));
    }, () => runtimeStop.current);
    const finished = new Set(outcomes.map((outcome) => outcome.sessionId));
    const stopped = work.filter((plan) => !finished.has(plan.item.sessionId));
    if (stopped.length) setActionNote((current) => {
      const next = { ...current };
      for (const plan of stopped) next[plan.item.sessionId] = "Not switched: stopped before this chat";
      return next;
    });
    const failed = new Set(outcomes.filter((outcome) => outcome.error).map((outcome) => outcome.sessionId));
    if (failed.size) void logCaughtDiagnostic("interface.butler_mode.runtime_switch_refused", "Core did not switch the runtime of some goal chats.", new Error(`${failed.size} of ${work.length} runtime switches refused: ${outcomes.find((outcome) => outcome.error)?.error}`), "butler_mode");
    // Failures stay selected, so Retry acts only on them.
    setSelected((current) => new Map([...current].filter(([id]) => failed.has(id))));
    setSelectedAll({});
    setRuntimeResult({ plans, outcomes, undo, stopped: stopped.length });
    setRuntimeRun(undefined);
    boardEtag.current = undefined;
    boardPoll.current?.poke();
  };
  const retryRuntime = () => {
    if (!runtimeResult) return;
    const failed = new Set(runtimeResult.outcomes.filter((outcome) => outcome.error).map((outcome) => outcome.sessionId));
    void runRuntime(runtimeResult.plans.filter((plan) => failed.has(plan.item.sessionId)), runtimeResult.undo);
  };
  const undoRuntime = () => {
    if (!runtimeResult) return;
    void runRuntime(undoPlans(runtimeResult.plans.map((plan) => plan.item), runtimeResult.outcomes), true);
  };
  // Resume goals one Core action each; a goal Core refuses keeps its reason on its card.
  const runResume = async (items: ButlerBoardItem[]) => {
    if (!api || !items.length || resumeRun) return;
    setResumeSummary(undefined);
    setResumeRun({ done: 0, total: items.length });
    const outcomes = await resumeIdleGoals(api, items, (done) => setResumeRun({ done, total: items.length }));
    const failed = outcomes.filter((outcome) => outcome.error);
    const resumed = new Set(outcomes.filter((outcome) => !outcome.error).map((outcome) => outcome.sessionId));
    setActionNote((current) => {
      const next = { ...current };
      for (const id of resumed) delete next[id];
      for (const outcome of failed) next[outcome.sessionId] = `Not resumed: ${outcome.error}`;
      return next;
    });
    setSelected((current) => new Map([...current].filter(([id]) => !resumed.has(id))));
    if (failed.length) void logCaughtDiagnostic("interface.butler_mode.resume_refused", "Core did not resume some idle goal chats.", new Error(`${failed.length} of ${items.length} goals not resumed: ${failed[0].error}`), "butler_mode");
    setResumeSummary(failed.length
      ? { text: `Resumed ${resumed.size} of ${items.length}. ${failed.length} stayed idle; ${failed.length === 1 ? "its card says" : "their cards say"} why.`, failed: true }
      : { text: `Resumed ${resumed.size} ${resumed.size === 1 ? "goal" : "goals"}.`, failed: false });
    setResumeRun(undefined);
    boardEtag.current = undefined;
    boardPoll.current?.poke();
  };
  const resumeAllIdle = async () => {
    if (!api || resumeRun) return;
    setSelecting(ALL_PROJECTS);
    let items: ButlerBoardItem[];
    try {
      items = await listResumableIdle(api, { q: query, stages });
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.resume_list_failed", "Butler mode could not list idle goal chats to resume.", caught, "butler_mode");
      setResumeSummary({ text: `${caught instanceof Error ? caught.message : "Core could not list idle goal chats."} Retry Resume all idle.`, failed: true });
      return;
    } finally {
      setSelecting(undefined);
    }
    if (!items.length) { setResumeSummary({ text: query.trim() || filteringStages ? `No paused or blocked goals match the ${query.trim() ? "search" : ""}${query.trim() && filteringStages ? " and " : ""}${filteringStages ? "stage filter" : ""}.` : "No paused or blocked goals to resume.", failed: false }); return; }
    const projectCount = new Set(items.map((item) => item.project.id)).size;
    const goals = `${items.length} paused or blocked ${items.length === 1 ? "goal" : "goals"}`;
    const approved = await confirm({
      title: `Resume ${items.length} idle ${items.length === 1 ? "goal" : "goals"}?`,
      message: `${goals}${query.trim() ? ` matching “${query.trim()}”` : ""}${filteringStages ? ` in stage ${stageFilterSummary(stageFilter)}` : ""}${projectCount > 1 ? ` in ${projectCount} projects` : ""} start working again and use their budgets.${filteringStages ? " Goals in other stages are not resumed." : ""} Proposed goals are not started.`,
      confirmLabel: `Resume ${items.length}`,
    });
    if (approved) await runResume(items);
  };
  const refreshBoard = () => { boardEtag.current = undefined; boardPoll.current?.poke(); };
  const resolveRequest = async (request: OperatorActionRequest, outcome: OperatorActionOutcome) => {
    if (!api || resolvingRequests.has(request.id)) return;
    setResolvingRequests((current) => new Set(current).add(request.id));
    setRequestError("");
    try {
      await resolveOperatorAction(api, request, outcome);
      // Leave the card at once; the next poll confirms it.
      setBoard((current) => current && { ...current, operatorActions: current.operatorActions.filter((item) => item.id !== request.id) });
      refreshBoard();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.operator_action_failed", "Butler mode could not close an operator action request.", caught, "butler_mode");
      setRequestError(`${request.title}: ${caught instanceof Error ? caught.message : "Core could not save that."} The request is still open.`);
    } finally {
      setResolvingRequests((current) => new Set([...current].filter((id) => id !== request.id)));
    }
  };
  const heldCount = (placed: PlacedHold[]) => placed.reduce((sum, entry) => sum + entry.sessionIds.length, 0);
  const finishHold = (placed: PlacedHold[], failed: Array<{ error: string }>) => {
    const count = heldCount(placed);
    const held = new Set(placed.flatMap((entry) => entry.sessionIds));
    setSelected((current) => new Map([...current].filter(([id]) => !held.has(id))));
    setHeldUndo(count ? { placed, count } : undefined);
    if (failed.length) {
      void logCaughtDiagnostic("interface.butler_mode.hold_refused", "Core did not hold some goal chats.", new Error(failed[0].error), "butler_mode");
      setResumeSummary({ text: `${count ? `Held ${count}. ` : ""}${failed[0].error}`, failed: true });
    } else if (!count) setResumeSummary({ text: "Nothing was running to hold.", failed: false });
    refreshBoard();
  };
  // Hold acts at once: Undo or Release resumes exactly the goals each hold paused.
  const runHold = async (items: ButlerBoardItem[]) => {
    const chosen = items.filter(isHoldable);
    if (!api || !chosen.length || holdBusy) return;
    setHoldBusy(true); setResumeSummary(undefined);
    try {
      const { placed, failed } = await holdBoardChats(api, chosen);
      finishHold(placed, failed);
    } finally { setHoldBusy(false); }
  };
  // With a stage filter, Hold acts only on the filtered Active chats Core
  // listed, named one by one; otherwise each project holds all its running work.
  const holdEveryActive = async () => {
    if (!api || !board || holdBusy) return;
    if (filteringStages) {
      const chosen = board.items.filter((item) => item.section === "active" && isHoldable(item));
      if (!chosen.length) { setResumeSummary({ text: "Nothing running in this stage filter to hold.", failed: false }); return; }
      setHoldBusy(true); setResumeSummary(undefined);
      try {
        const { placed, failed } = await holdBoardChats(api, chosen);
        finishHold(placed, failed);
      } finally { setHoldBusy(false); }
      return;
    }
    const projects = board.projects.filter((project) => project.counts.active > 0).map((project) => project.id);
    if (!projects.length) return;
    setHoldBusy(true); setResumeSummary(undefined);
    try {
      const { placed, failed } = await holdAllActive(api, projects);
      finishHold(placed, failed);
    } finally { setHoldBusy(false); }
  };
  const release = async (releases: Array<{ projectId: string; batchId?: string; sessionIds?: string[]; resumePaused?: boolean }>, count: number) => {
    if (!api || holdBusy || !releases.length) return;
    setHoldBusy(true); setResumeSummary(undefined);
    try {
      const outcomes = await releaseBoardHolds(api, releases);
      setHeldUndo(undefined);
      setResumeSummary(releaseSummary(count, outcomes));
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.release_failed", "Butler mode could not release held goal chats.", caught, "butler_mode");
      setResumeSummary({ text: `${caught instanceof Error ? caught.message : "Core could not release the chats."} Retry Release.`, failed: true });
    } finally { setHoldBusy(false); refreshBoard(); }
  };
  // Release names the chats shown, never their hold batch: chats held together
  // share a batch, and releasing one card must not release the others. It
  // also resumes each chat's goal that was paused before the hold. Undo alone
  // releases the whole batch it placed and restores only what that paused.
  const releaseItems = (items: ButlerBoardItem[]) => {
    const byProject = new Map<string, string[]>();
    for (const item of items) byProject.set(item.project.id, [...new Set([...(byProject.get(item.project.id) ?? []), item.sessionId])]);
    void release([...byProject].map(([projectId, sessionIds]) => ({ projectId, sessionIds, resumePaused: true })), items.length);
  };
  const undoHold = () => heldUndo && void release(heldUndo.placed.map((entry) => ({ projectId: entry.projectId, batchId: entry.batchId, sessionIds: entry.batchId ? undefined : entry.sessionIds })), heldUndo.count);
  useEffect(() => {
    if (!heldUndo) return;
    const timer = window.setTimeout(() => setHeldUndo(undefined), 15_000);
    return () => window.clearTimeout(timer);
  }, [heldUndo]);
  // Priority the operator just chose, shown at once until the board reports it.
  // Once Core accepts, the next board it sends is the authority either way.
  const [pendingPriority, setPendingPriority] = useState<Record<string, boolean>>({});
  const acceptedPriority = useRef(new Set<string>());
  const showPending = (items: ButlerBoardItem[], high: boolean | undefined) => setPendingPriority((current) => {
    const next = { ...current };
    for (const item of items) { if (high === undefined) delete next[item.sessionId]; else next[item.sessionId] = high; }
    return next;
  });
  useEffect(() => {
    if (!board) return;
    setPendingPriority((current) => {
      const settled = Object.keys(current).filter((id) => acceptedPriority.current.has(id) || board.items.some((item) => item.sessionId === id && (item.priority === "high") === current[id]));
      if (!settled.length) return current;
      const next = { ...current };
      for (const id of settled) { delete next[id]; acceptedPriority.current.delete(id); }
      return next;
    });
  }, [board]);
  const shown = (item: ButlerBoardItem): ButlerBoardItem => {
    let next = item.sessionId in pendingPriority ? { ...item, priority: pendingPriority[item.sessionId] ? "high" as const : undefined } : item;
    if (item.sessionId in pendingPin) next = { ...next, runtimePin: pendingPin[item.sessionId] ? item.runtimePin ?? "operator" : undefined };
    return next;
  };
  const setPriority = async (item: ButlerBoardItem, high: boolean) => {
    if (!api) return;
    showPending([item], high);
    acceptedPriority.current.delete(item.sessionId);
    try {
      const saved = await withFreshSessionRevision(api, item.sessionId, item.sessionRevision,
        (revision) => api.setChatSessionPriority(item.sessionId, { priority: high ? "high" : "normal" }, revision));
      acceptedPriority.current.add(item.sessionId);
      amendSelected(item.sessionId, { priority: high ? "high" : undefined, sessionRevision: saved.revision });
      setActionNote((current) => { const next = { ...current }; delete next[item.sessionId]; return next; });
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.priority_failed", "Butler mode could not change a chat's priority.", caught, "butler_mode");
      showPending([item], undefined);
      setActionNote((current) => ({ ...current, [item.sessionId]: `${caught instanceof Error ? caught.message : "Core could not change the priority."} Retry.` }));
    }
    refreshBoard();
  };
  const [priorityBusy, setPriorityBusy] = useState(false);
  const setPriorityMany = async (items: ButlerBoardItem[], high: boolean) => {
    if (!api || priorityBusy) return;
    setPriorityBusy(true);
    showPending(items, high);
    const failed: string[] = [];
    try {
      await Promise.all(items.map(async (item) => {
        try {
          const saved = await withFreshSessionRevision(api, item.sessionId, item.sessionRevision,
            (revision) => api.setChatSessionPriority(item.sessionId, { priority: high ? "high" : "normal" }, revision));
          acceptedPriority.current.add(item.sessionId);
          amendSelected(item.sessionId, { priority: high ? "high" : undefined, sessionRevision: saved.revision });
        } catch (caught) {
          failed.push(item.title);
          showPending([item], undefined);
          void logCaughtDiagnostic("interface.butler_mode.priority_failed", "Butler mode could not change a chat's priority.", caught, "butler_mode");
        }
      }));
      setResumeSummary(failed.length
        ? { text: `Priority not changed for ${failed.length} of ${items.length}: ${failed.slice(0, 3).join(", ")}${failed.length > 3 ? "…" : ""}. Retry.`, failed: true }
        : { text: `${high ? "Marked" : "Cleared"} high priority for ${items.length.toLocaleString()} ${items.length === 1 ? "chat" : "chats"}.`, failed: false });
    } finally { setPriorityBusy(false); refreshBoard(); }
  };
  // Runtime pins the operator just chose, shown at once until the board reports them.
  const [pendingPin, setPendingPin] = useState<Record<string, boolean>>({});
  const acceptedPin = useRef(new Set<string>());
  const showPendingPin = (items: ButlerBoardItem[], pinned: boolean | undefined) => setPendingPin((current) => {
    const next = { ...current };
    for (const item of items) { if (pinned === undefined) delete next[item.sessionId]; else next[item.sessionId] = pinned; }
    return next;
  });
  useEffect(() => {
    if (!board) return;
    setPendingPin((current) => {
      const settled = Object.keys(current).filter((id) => acceptedPin.current.has(id) || board.items.some((item) => item.sessionId === id && Boolean(item.runtimePin) === current[id]));
      if (!settled.length) return current;
      const next = { ...current };
      for (const id of settled) { delete next[id]; acceptedPin.current.delete(id); }
      return next;
    });
  }, [board]);
  const [pinBusy, setPinBusy] = useState(false);
  const pinOne = async (item: ButlerBoardItem, pinned: boolean) => {
    if (!api) return false;
    showPendingPin([item], pinned);
    acceptedPin.current.delete(item.sessionId);
    try {
      await routeGoalRuntime(api, item.sessionId, pinned ? "release" : "auto", "the Butler board");
      acceptedPin.current.add(item.sessionId);
      amendSelected(item.sessionId, { runtimePin: pinned ? "operator" : undefined });
      return true;
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.runtime_pin_failed", "Butler mode could not pin or unpin a goal's runtime.", caught, "butler_mode");
      showPendingPin([item], undefined);
      setActionNote((current) => ({ ...current, [item.sessionId]: `${caught instanceof Error ? caught.message : `Core could not ${pinned ? "pin" : "unpin"} the runtime.`} Retry.` }));
      return false;
    }
  };
  const setPin = async (item: ButlerBoardItem, pinned: boolean) => {
    if (await pinOne(item, pinned)) setActionNote((current) => { const next = { ...current }; delete next[item.sessionId]; return next; });
    refreshBoard();
  };
  const setPinMany = async (items: ButlerBoardItem[], pinned: boolean) => {
    if (!api || pinBusy) return;
    setPinBusy(true);
    try {
      const results = await Promise.all(items.map((item) => pinOne(item, pinned)));
      const failed = items.filter((_, index) => !results[index]).map((item) => item.title);
      setResumeSummary(failed.length
        ? { text: `Runtime not ${pinned ? "pinned" : "unpinned"} for ${failed.length} of ${items.length}: ${failed.slice(0, 3).join(", ")}${failed.length > 3 ? "…" : ""}. Retry.`, failed: true }
        : { text: `${pinned ? "Pinned" : "Unpinned"} the runtime of ${items.length.toLocaleString()} ${items.length === 1 ? "goal" : "goals"}.`, failed: false });
    } finally { setPinBusy(false); refreshBoard(); }
  };
  useEffect(() => {
    if (!selected.size && !selectingActive) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || resumeRun) return;
      activeSelectionRequest.current?.abort();
      clearSelected();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selected.size, resumeRun, selectingActive]);

  const [proposalBusy, setProposalBusy] = useState<string>();
  const startProposal = async (sessionId: string) => {
    if (!api) return;
    setProposalBusy(sessionId);
    try {
      await startProposedGoalChat(api, sessionId);
      setActionNote((current) => ({ ...current, [sessionId]: "Started. Butler watches it and brings it back when it needs you." }));
      setThreadProposals((current) => Object.fromEntries(Object.entries(current).map(([key, list]) => [key, list.map((item) => item.sessionId === sessionId ? { ...item, kind: "goal_chat_started" as const } : item)])));
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.proposal_start_failed", "Butler mode could not start a proposed goal chat.", caught, "butler_mode");
      setActionNote((current) => ({ ...current, [sessionId]: `${caught instanceof Error ? caught.message : "Core could not start the chat."} Retry, or ask Butler to change it.` }));
    } finally {
      setProposalBusy(undefined);
      boardEtag.current = undefined;
      boardPoll.current?.poke();
    }
  };
  const cancelProposal = async (sessionId: string, title: string) => {
    if (!api) return;
    const approved = await confirm({ title: `Cancel "${title}"?`, message: "Core removes the proposed chat and its goal. Nothing has run yet.", confirmLabel: "Cancel proposal", tone: "danger" });
    if (!approved) return;
    setProposalBusy(sessionId);
    try {
      await cancelProposedGoalChat(api, sessionId, allItemsRef.current.find((item) => item.sessionId === sessionId)?.sessionRevision);
      setThreadProposals((current) => Object.fromEntries(Object.entries(current).map(([key, list]) => [key, list.filter((item) => item.sessionId !== sessionId)])));
      if (briefIdRef.current === sessionId) closeBrief();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.proposal_cancel_failed", "Butler mode could not cancel a proposed goal chat.", caught, "butler_mode");
      setActionNote((current) => ({ ...current, [sessionId]: `${caught instanceof Error ? caught.message : "Core could not cancel the proposal."} Reload the board and retry.` }));
    } finally {
      setProposalBusy(undefined);
      boardEtag.current = undefined;
      boardPoll.current?.poke();
    }
  };
  const editProposal = (title: string) => {
    if (projectThreadId) updateParams((next) => next.delete("pthread"));
    setTarget(openThreadId ? "reply" : "new");
    const request = `Change the proposed goal chat "${title}": `;
    // Words already in the composer stay, above the request the operator now completes.
    setDraft((typed) => typed.includes(request) ? typed : typed.trim() ? `${typed.trimEnd()}\n\n${request}` : request);
    if (compact) setPhoneTab("threads");
    window.setTimeout(() => composerRef.current?.focus(), 0);
  };
  const proposalActions = (sessionId: string, title: string) => <>
    <button type="button" className={styles.primary} disabled={proposalBusy === sessionId} onClick={() => void startProposal(sessionId)}>Start chat</button>
    <button type="button" className={styles.secondary} disabled={proposalBusy === sessionId} onClick={() => editProposal(title)}>Edit</button>
    <button type="button" className={styles.secondary} disabled={proposalBusy === sessionId} onClick={() => void cancelProposal(sessionId, title)}>Cancel</button>
  </>;
  const allItemsRef = useRef<ButlerBoardItem[]>([]);
  const briefIdRef = useRef(briefId);
  briefIdRef.current = briefId;

  /** Puts these goals in the question and points the composer where they can go. */
  const applyTray = (next: ButlerBoardItem[]) => {
    setAbout(next);
    if (next.length <= 4) setTrayExpanded(false);
    const groups = askTrayProjects(next);
    // No goals left: the composer goes back to the open thread, or a new one.
    if (groups.length !== 1) { setTarget(groups.length > 1 || !openThreadId ? "new" : "reply"); return; }
    // Quote into the open thread when it is in their project (a reply queues
    // while Butler answers); a thread acts only in its own project.
    setTarget(askAboutTarget(threads.find((thread) => thread.sessionId === openThreadId), next[0]));
    setNewThreadProject(next[0].project.id);
  };

  /** "Ask Butler about this" adds the goal to the question, or takes it out again. */
  const askAbout = (item: ButlerBoardItem) => {
    if (projectThreadId) updateParams((next) => next.delete("pthread"));
    const present = about.some((entry) => entry.sessionId === item.sessionId);
    setTrayUndo(undefined);
    applyTray(present ? about.filter((entry) => entry.sessionId !== item.sessionId) : [...about, item]);
    // The first goal focuses the composer; later ones leave focus on the board so the operator keeps collecting.
    if (!present && !about.length && !compact) window.setTimeout(() => composerRef.current?.focus(), 0);
  };

  const askAboutSelected = () => {
    focusSelectedQuestion.current = true;
    const goals = new Map(about.map((item) => [item.sessionId, item]));
    const currentItems = new Map(board?.items.map((item) => [item.sessionId, item]));
    for (const [id, item] of selected) goals.set(id, currentItems.get(id) ?? item);
    setTrayUndo(undefined);
    applyTray([...goals.values()]);
    clearSelected();
    setRuntimeOpen(false);
    if (compact || projectThreadId) updateParams((next) => {
      if (compact) next.set("tab", "threads");
      next.delete("pthread");
    });
  };

  const removeFromTray = (sessionId: string) => { setTrayUndo(undefined); applyTray(about.filter((entry) => entry.sessionId !== sessionId)); };
  const clearTray = (message = `Removed ${about.length} ${about.length === 1 ? "goal" : "goals"} from the question.`) => {
    if (!about.length) return;
    setTrayUndo({ items: about, message });
    applyTray([]);
  };
  const undoTray = () => { if (!trayUndo) return; applyTray(trayUndo.items); setTrayUndo(undefined); };

  useEffect(() => writeAskTray(about), [about]);
  // Attached goals show the board's current title and status, also after a reload.
  useEffect(() => {
    if (!board) return;
    setAbout((current) => {
      let changed = false;
      const next = current.map((entry) => {
        const fresh = board.items.find((item) => item.sessionId === entry.sessionId);
        if (!fresh || (fresh.title === entry.title && fresh.state === entry.state && fresh.now === entry.now)) return entry;
        changed = true;
        return fresh;
      });
      return changed ? next : current;
    });
  }, [board]);

  const runTurn = async (request: ReturnType<typeof butlerThreadRequest>, prompt: string, batchQuestion?: string) => {
    if (!api) return;
    const { sessionId } = request;
    const controller = new AbortController();
    streams.current.set(sessionId, controller);
    setLive((current) => ({ ...current, [sessionId]: { prompt, text: "", batchQuestion } }));
    threadsPoll.current?.poke();
    let completed = false;
    let error: string | undefined;
    let saved: PersistedChatMessage[] | undefined;
    try {
      await api.streamChat(request, (event: ChatStreamEvent) => {
        setActivity((current) => { const next = activityFromEvent(current[sessionId], event); return next === current[sessionId] || !next ? current : { ...current, [sessionId]: next }; });
        setLiveWork((current) => { const next = butlerLiveWork(current[sessionId], event); return next === current[sessionId] || !next ? current : { ...current, [sessionId]: next }; });
        if (event.type === "delta" || event.type === "message_delta") {
          setLive((current) => current[sessionId] ? { ...current, [sessionId]: { ...current[sessionId], text: current[sessionId].text + event.delta } } : current);
        }
        const proposal = event.type === "tool_completed" ? goalChatProposalFromReceipt(event.receipt) : undefined;
        if (proposal) {
          setThreadProposals((current) => ({ ...current, [sessionId]: [...(current[sessionId] ?? []).filter((item) => item.sessionId !== proposal.sessionId), proposal] }));
          boardEtag.current = undefined;
          boardPoll.current?.poke();
        }
        if (event.type === "tool_completed" && event.receipt?.state === "pending_browser_apply") {
          setLive((current) => current[sessionId] ? { ...current, [sessionId]: { ...current[sessionId], browserAction: true } } : current);
        }
      }, controller.signal);
      completed = true;
      setLive((current) => current[sessionId] ? { ...current, [sessionId]: { ...current[sessionId], done: true } } : current);
    } catch (caught) {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.turn_failed", "A Butler mode thread could not finish its response.", caught, "butler_mode");
      error = caught instanceof Error ? caught.message : "Butler's response failed.";
      setLive((current) => ({ ...current, [sessionId]: { ...(current[sessionId] ?? { prompt, text: "", batchQuestion }), error: `${error} The thread keeps what Core saved; reopen it to check before retrying.` } }));
    } finally {
      saved = await loadMessages(sessionId);
      streams.current.delete(sessionId);
      // The saved answer carries the finished steps.
      setActivity((current) => { if (!current[sessionId]) return current; const next = { ...current }; delete next[sessionId]; return next; });
      setLiveWork((current) => { if (!current[sessionId]) return current; const next = { ...current }; delete next[sessionId]; return next; });
      setLive((current) => { if (current[sessionId]?.error) return current; const next = { ...current }; delete next[sessionId]; return next; });
      threadsEtag.current = undefined;
      threadsPoll.current?.poke();
    }
    return { completed, saved, error };
  };

  /**
   * A reply to a thread Butler is still answering waits in Core's queue for
   * that thread. Send now puts it first and stops the current answer; Core
   * then sends it, even if this page has closed.
   */
  /** The runtime Butler answers a conversation with, from its saved settings. */
  const readThreadRuntime = async (sessionId: string | undefined) => {
    const config = sessionId && api ? (await api.getChatAssistantConfig(sessionId)).settings : undefined;
    return butlerThreadRuntime(config, providers, harnesses);
  };

  /**
   * A goal card's monitor lives in a Butler thread of the goal's project: the
   * open thread when it is one, otherwise a new thread named for the monitor.
   * Core keeps it there and wakes that thread when the goal changes.
   */
  const startGoalMonitor = async (brief: ButlerBrief, instruction: string, until: "done" | "target_ends", events: MonitorEvents) => {
    if (!api) throw new Error("Core is not connected.");
    const goal = await api.getChatGoal(brief.sessionId);
    let thread = openThreadSummary && openThreadSummary.project.id === brief.project.id ? openThreadSummary : undefined;
    if (!thread) {
      const current = await api.getControlAssistantSession(brief.project.id);
      const runtime = await readThreadRuntime(current?.id);
      if (!runtime.ok) throw new Error(runtime.error);
      const title = `Monitor: ${brief.title}`.slice(0, 200);
      const sessionId = (await api.getOrCreateControlAssistantSession(butlerThreadReservation(brief.project.id, runtime, title))).id;
      thread = { sessionId, title, project: brief.project, state: "idle", updatedAt: new Date().toISOString() };
      const created = thread;
      setThreads((existing) => [created, ...existing.filter((item) => item.sessionId !== created.sessionId)]);
      setMessages((existing) => existing[created.sessionId] ? existing : { ...existing, [created.sessionId]: [] });
    }
    await api.request(`chat/sessions/${encodeURIComponent(thread.sessionId)}/butler-monitors`, { method: "POST", body: JSON.stringify({ instruction, until, ...events, goal: goal.id, request_key: monitorRequestKey() }) });
    const threadId = thread.sessionId;
    return { threadId, threadTitle: thread.title, open: () => { closeBrief(); openThread(threadId); } };
  };

  const resendMessage = async (event: FormEvent) => {
    event.preventDefault();
    if (!api || !messageEdit || messageEdit.busy || starting || !openThreadSummary || openThreadSummary.state !== "idle" || threadRunning(openThreadSummary)) return;
    const { sessionId, project } = openThreadSummary;
    if (sessionId !== messageEdit.message.sessionId) return;
    const prompt = messageEdit.text.trim();
    if (!prompt) return;
    const content = messageEdit.prefix + prompt;
    let edit: ThreadMessageEdit = { ...messageEdit, busy: true, error: undefined };
    setMessageEdit(edit);
    const replacementSaved = (items: PersistedChatMessage[]) => items.some((item) =>
      item.role === "user" && item.sequence > edit.message.sequence && item.content === content);
    try {
      let request = edit.request;
      if (!request) {
        const unsaved = bridge?.unsavedSettings;
        if (unsaved?.projectId === project.id) throw new Error(butlerUnsavedSettingsMessage(unsaved.savedModel));
        const current = await api.getControlAssistantSession(project.id);
        const runtime = await readThreadRuntime(current?.id);
        if (!runtime.ok) throw new Error(runtime.error);
        const session = await api.getChatSession(sessionId);
        const saved = await loadMessages(sessionId);
        const ids = saved?.map((item) => item.id);
        if (!ids) throw new Error("Core could not confirm the saved conversation. Try again when it reconnects.");
        if (ids.length !== edit.originalIds.length || ids.some((id, index) => id !== edit.originalIds[index])) {
          throw new Error("This thread changed. Cancel and reopen the message to edit the current conversation.");
        }
        const rewound = await api.rewindChatSession(sessionId, edit.message.id, session.revision);
        messageReads.current.delete(sessionId);
        setMessages((existing) => ({ ...existing, [sessionId]: rewound.messages.filter((item) => item.role === "user" || item.role === "assistant") }));
        setThreadProposals((existing) => ({ ...existing, [sessionId]: [] }));
        request = butlerThreadRequest(project.id, sessionId, runtime, harnesses, content);
        edit = { ...edit, request };
        setMessageEdit(edit);
      } else {
        const saved = await loadMessages(sessionId);
        if (!saved) throw new Error("Core could not confirm the saved conversation. Try again when it reconnects.");
        if (replacementSaved(saved)) { setMessageEdit(undefined); return; }
        if (saved.some((item) => item.sequence >= edit.message.sequence)) {
          throw new Error("This thread has new messages. Copy your edit and cancel to review the conversation.");
        }
      }
      const result = await runTurn(request, prompt);
      if (result?.completed || (result?.saved && replacementSaved(result.saved))) {
        setMessageEdit(undefined);
        return;
      }
      throw new Error(`${result?.error ?? "Core could not confirm the edited message was sent."} Retry to check and finish sending it.`);
    } catch (caught) {
      logCaughtDiagnostic("interface.butler_mode.message_edit_failed", "Butler mode could not edit and resend a message.", caught, "butler_mode");
      setMessageEdit({ ...edit, busy: false, error: caught instanceof Error ? caught.message : "Core could not edit this message." });
    }
  };

  const queueReply = async (thread: ButlerThread, prompt: string, interrupt: boolean) => {
    if (!api) return;
    setStarting(true);
    const sentAbout = about;
    const sentDrafts = [...butlerDrafts];
    setDraft("");
    setAbout([]);
    setTrayUndo(undefined);
    const restore = (message: string) => {
      setComposerError(message);
      setDraft((typed) => typed.trim() ? (prompt ? `${prompt}\n\n${typed}` : typed) : prompt);
      setAbout((current) => current.length ? current : sentAbout);
    };
    try {
      // A follow-up must match the thread's own runtime, so read the thread's settings.
      const runtime = await readThreadRuntime(thread.sessionId);
      if (!runtime.ok) { restore(runtime.error); return; }
      const content = butlerQuestionAboutGoals(sentAbout.filter((item) => item.project.id === thread.project.id), withSelectedContext(prompt, sentDrafts));
      if (!await threadQueue.enqueue(butlerThreadRequest(thread.project.id, thread.sessionId, runtime, harnesses, content), { interrupt })) {
        restore("Your reply was not queued. It is back in the box; retry when Core answers.");
        return;
      }
      if (sentDrafts.length) drafts?.consumeButlerDrafts(sentDrafts);
      if (interrupt) await stopOpenThread();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.reply_queue_failed", "Butler mode could not queue a reply.", caught, "butler_mode");
      restore(`${caught instanceof Error ? caught.message : "Core could not queue this reply."} Your message is back in the box.`);
    } finally {
      setStarting(false);
    }
  };

  const send = async (event?: FormEvent, interrupt = false) => {
    event?.preventDefault();
    const prompt = draft.trim();
    // Excerpts with notes are a message on their own.
    if (!api || (!prompt && !butlerDrafts.length) || starting) return;
    setComposerError("");
    // Goals from several projects always start one thread in each.
    if (askTrayProjects(about).length > 1) { await sendAcrossProjects(prompt); return; }
    const replyThread = target === "reply" ? openThreadSummary : undefined;
    if (replyThread?.sessionId === messageEdit?.message.sessionId && messageEdit?.busy) return;
    if (target === "reply" && !replyThread) { setComposerError("Choose a thread to reply to, or start a new thread."); return; }
    const unsaved = bridge?.unsavedSettings;
    if (unsaved && unsaved.projectId === (replyThread?.project.id ?? newThreadProject ?? engagement?.id)) { setComposerError(butlerUnsavedSettingsMessage(unsaved.savedModel)); return; }
    if (replyThread && (replyThread.state !== "idle" || streams.current.has(replyThread.sessionId) || (live[replyThread.sessionId] && !live[replyThread.sessionId].error))) { await queueReply(replyThread, prompt, interrupt); return; }
    const projectId = replyThread?.project.id ?? newThreadProject ?? engagement?.id;
    if (!projectId) { setComposerError("Choose the project Butler should work in."); return; }
    setStarting(true);
    // Show the message now; Core's settings read and thread reservation follow.
    const sentAbout = about;
    let sent = false;
    setDraft("");
    setAbout([]);
    setTrayUndo(undefined);
    if (!replyThread && openThreadId) openThread(undefined);
    setPendingSend({ prompt: butlerTitleSeed(prompt, butlerDrafts.map((item) => ({ note: item.note, text: item.text }))), threadId: replyThread?.sessionId });
    const restore = (message: string) => {
      setComposerError(message);
      // Anything typed meanwhile stays after the returned message.
      setDraft((typed) => typed.trim() ? (prompt ? `${prompt}\n\n${typed}` : typed) : prompt);
      setAbout((current) => current.length ? current : sentAbout);
    };
    try {
      const current = await api.getControlAssistantSession(projectId);
      const runtime = await readThreadRuntime(current?.id);
      if (!runtime.ok) { restore(runtime.error); return; }
      const sentDrafts = [...butlerDrafts];
      // The quoted chat goes with the question whether it starts a thread or replies in one.
      const content = butlerQuestionAboutGoals(sentAbout.filter((item) => item.project.id === projectId), withSelectedContext(prompt, sentDrafts));
      const sessionId = replyThread?.sessionId ?? (await api.getOrCreateControlAssistantSession(butlerThreadReservation(projectId, runtime, butlerThreadTitle(butlerTitleSeed(prompt, sentDrafts.map((item) => ({ note: item.note, text: item.text }))))))).id;
      sent = true;
      if (sentDrafts.length) drafts?.consumeButlerDrafts(sentDrafts);
      if (!replyThread) {
        const project = engagements.find((item) => item.id === projectId);
        setThreads((existing) => [{ sessionId, title: butlerThreadTitle(prompt), project: { id: projectId, name: project?.name ?? "" }, state: "working", updatedAt: new Date().toISOString() }, ...existing.filter((item) => item.sessionId !== sessionId)]);
        setMessages((existing) => ({ ...existing, [sessionId]: [] }));
        openThread(sessionId);
      }
      void runTurn(butlerThreadRequest(projectId, sessionId, runtime, harnesses, content), prompt);
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.thread_start_failed", "Butler mode could not start a thread.", caught, "butler_mode");
      if (!sent) restore(`${caught instanceof Error ? caught.message : "Core could not start the thread."} Your message is back in the box; retry when Core answers.`);
      else setComposerError(caught instanceof Error ? caught.message : "Butler's thread could not open.");
    } finally {
      setPendingSend(undefined);
      setStarting(false);
    }
  };

  /**
   * A question about goals in several projects starts one thread in each
   * project (a thread acts only inside its own project). Each thread names the
   * others, so the operator can move between them.
   */
  const sendAcrossProjects = async (prompt: string) => {
    if (!api) return;
    setStarting(true);
    const sentAbout = about;
    const sentDrafts = [...butlerDrafts];
    const title = butlerThreadTitle(butlerTitleSeed(prompt, sentDrafts.map((item) => ({ note: item.note, text: item.text }))));
    setDraft("");
    setAbout([]);
    setTrayUndo(undefined);
    if (openThreadId) openThread(undefined);
    setPendingSend({ prompt: title });
    try {
      // Reserve independently, then link the successful threads in selection order.
      const reservations = await Promise.all(askTrayProjects(sentAbout).map(async ({ project, items: goals }) => {
        try {
          const current = await api.getControlAssistantSession(project.id);
          const runtime = await readThreadRuntime(current?.id);
          if (!runtime.ok) return { ok: false as const, project, goals, error: runtime.error };
          const sessionId = (await api.getOrCreateControlAssistantSession(butlerThreadReservation(project.id, runtime, title))).id;
          return { ok: true as const, project, goals, sessionId, runtime };
        } catch (caught) {
          void logCaughtDiagnostic("interface.butler_mode.thread_start_failed", "Butler mode could not start one project's thread for a multi-project question.", caught, "butler_mode");
          return { ok: false as const, project, goals, error: caught instanceof Error ? caught.message : "Core could not start the thread." };
        }
      }));
      const started = reservations.filter((entry) => entry.ok);
      const failed = reservations.filter((entry) => !entry.ok);
      if (started.length) {
        if (sentDrafts.length) drafts?.consumeButlerDrafts(sentDrafts);
        const now = new Date().toISOString();
        setThreads((existing) => [...started.map((entry) => ({ sessionId: entry.sessionId, title, project: entry.project, state: "working" as const, updatedAt: now })), ...existing.filter((item) => !started.some((entry) => entry.sessionId === item.sessionId))]);
        setMessages((existing) => ({ ...existing, ...Object.fromEntries(started.map((entry) => [entry.sessionId, []])) }));
        openThread(started[0].sessionId);
        for (const entry of started) {
          const siblings = started.filter((other) => other !== entry).map((other) => ({ projectName: other.project.name, threadId: other.sessionId }));
          const content = butlerQuestionAboutGoals(entry.goals, withSelectedContext(prompt, sentDrafts), siblings);
          void runTurn(butlerThreadRequest(entry.project.id, entry.sessionId, entry.runtime, harnesses, content), prompt, siblings.length ? content : undefined);
        }
      }
      if (failed.length) {
        // Only the projects that could not start go back in the box, so a retry asks just those.
        if (failed.length === 1) setNewThreadProject(failed[0].project.id);
        // Their goals are in other projects than the thread just opened.
        if (started.length) setTarget("new");
        setAbout((current) => [...failed.flatMap((entry) => entry.goals), ...current.filter((item) => !failed.some((entry) => entry.goals.some((goal) => goal.sessionId === item.sessionId)))]);
        setDraft((typed) => typed.trim() ? (prompt ? `${prompt}\n\n${typed}` : typed) : prompt);
        const names = failed.map((entry) => entry.project.name).join(", ");
        setComposerError(started.length
          ? `Butler started threads in ${started.map((entry) => entry.project.name).join(", ")} but not in ${names}: ${failed[0].error} Those goals and your message are back in the box.`
          : `${failed[0].error} Your message and goals are back in the box; retry when Core answers.`);
      }
    } finally {
      setPendingSend(undefined);
      setStarting(false);
    }
  };

  const openThreadMessages = openThreadId ? messages[openThreadId] : undefined;
  const sentQuestions = useMemo(() => (openThreadMessages ?? []).filter((message) => message.role === "user" && !isMonitorWake(message))
    .map((message) => parseButlerQuestion(message.content).prompt).filter(Boolean), [openThreadMessages]);
  const composerHistoryKey = useComposerHistory({ entries: sentQuestions, draft, setDraft, resetKey: openThreadId });
  const onComposerKey = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (composerHistoryKey(event)) return;
    // Backspace in an empty box takes the last goal out of the question.
    if (event.key === "Backspace" && !draft && about.length && event.currentTarget.selectionStart === 0) { event.preventDefault(); removeFromTray(about[about.length - 1].sessionId); return; }
    if (isSendNowShortcut(event)) { event.preventDefault(); void send(undefined, replyQueues); return; }
    // A touch keyboard has no Shift+Enter: Return adds a line there and the send button sends.
    if (compact && window.matchMedia?.("(pointer: coarse)")?.matches) return;
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void send(); }
  };

  const states = board?.states;
  // A tick remembers the chat as it was then; its actions use what the board reports now.
  const currentItems = new Map([...Object.values(completed).flatMap((page) => page.items), ...(board?.items ?? [])].map((item) => [item.sessionId, item]));
  // An accepted write holds until the board reports that revision.
  const selectedItems = [...selected].map(([id, item]) => {
    const current = currentItems.get(id);
    return current && (current.sessionRevision ?? 0) >= (item.sessionRevision ?? 0) ? current : item;
  });
  const selectedResumable = selectedItems.filter(isResumableIdle);
  const selectedHoldable = selectedItems.filter(isHoldable);
  const selectedHeld = selectedItems.filter((item) => Boolean(item.hold));
  const selectionBusy = coordinationBusy || selectingActive || Boolean(resumeRun) || holdBusy || Boolean(removeRun) || Boolean(runtimeRun) || priorityBusy || pinBusy;
  const selectedNormal = selectedItems.filter((item) => shown(item).priority !== "high");
  const selectedPinnable = selectedItems.filter(canPinRuntime);
  const selectedUnpinned = selectedPinnable.filter((item) => !shown(item).runtimePin);
  const profileName = useCallback((kind: "provider" | "harness", id?: string) => id ? (kind === "harness" ? harnesses : providers).find((profile) => profile.id === id)?.name : undefined, [harnesses, providers]);
  const card = (item: ButlerBoardItem) => <BoardCard key={item.sessionId} item={shown(item)} clock={clock} expanded={expanded === item.sessionId} approval={approval} deciding={deciding === item.sessionId} note={actionNote[item.sessionId]} onToggle={() => openBrief(item.sessionId)} onDecide={(decision) => void decide(item, decision)} onStop={() => void stopChat(item)} onAsk={() => askAbout(item)} asking={about.some((entry) => entry.sessionId === item.sessionId)} onOpen={() => openPopup(item.sessionId, item.title, item.project.id)} showProject={grouping !== "project"} selectable selected={selected.has(item.sessionId)} selectDisabled={selectionBusy} onSelect={() => toggleSelected(item)} onRelease={() => releaseItems([item])} onPriority={(high) => void setPriority(item, high)} onPin={(pinned) => void setPin(item, pinned)} releaseDisabled={holdBusy} profileName={profileName} api={api} />;
  const coordinationGroups = board?.coordinationGroups ?? [];
  const coordinated = new Set(coordinationGroups.flatMap((group) => group.members.map((member) => member.session_id)));
  const coordinatedSections = new Map(searchedItems.filter((item) => coordinated.has(item.sessionId))
    .map((item) => [item.sessionId, item.hold ? "held" : item.section]));
  const ordinarySectionCount = (groupKey: string, entry: ButlerBoardSectionGroup) => {
    const grouped = coordinationGroups
      .filter((group) => groupKey === ALL_PROJECTS || group.project_id === groupKey)
      .flatMap((group) => group.members)
      .filter((member) => (coordinatedSections.get(member.session_id) ?? sectionOfGoalStatus(member.status)) === entry.section);
    return Math.max(0, entry.count - grouped.length);
  };
  const coordinationProject = selectedItems[0]?.project;
  const canCoordinate = selectedItems.length >= 2 && selectedItems.length <= 50
    && selectedItems.every((item) => item.project.id === coordinationProject?.id
      && !coordinated.has(item.sessionId)
      && ["running", "paused", "blocked"].includes(item.goal?.status ?? ""));

  const changeCoordination = async (group?: BoardCoordinationGroup) => {
    if (!api || coordinationBusy || (!group && (!canCoordinate || !coordinationProject))) return;
    if (group && !await confirm({
      title: "Manage coordination",
      message: <>Coordination is on for these goals.<ul className={styles.coordinationReview}>
        {group.members.map((member) => <li key={member.session_id}>{member.title}</li>)}
      </ul></>,
      confirmLabel: "Turn off coordination",
      cancelLabel: "Done",
    })) return;
    const approved = await confirm(group ? {
      title: "Turn off coordination?",
      message: "These goals will return to their usual sections on the board. Their work can continue.",
      confirmLabel: "Turn off coordination",
    } : {
      title: "Turn on coordination",
      message: <>These goals from {coordinationProject?.name} can message each other while coordination is on.
        <ul className={styles.coordinationReview}>
          {selectedItems.map((item) => <li key={item.sessionId}>{item.title}</li>)}
        </ul>
      </>,
      confirmLabel: "Turn on coordination",
    });
    if (!approved) return;
    setCoordinationBusy(true);
    setCoordinationError("");
    try {
      if (group) {
        await stopBoardCoordination(api, group);
        coordinationWrite.current++;
        setBoard((current) => current && {
          ...current, coordinationGroups: current.coordinationGroups?.filter((entry) => entry.id !== group.id),
        });
      } else if (coordinationProject) {
        const saved = await startBoardCoordination(api, coordinationProject.id, selectedItems.map((item) => item.sessionId));
        coordinationWrite.current++;
        setBoard((current) => {
          if (!current) return current;
          const matchingItems = current.items.filter((item) => saved.session_ids.includes(item.sessionId));
          if (!matchingItems.length) return current;
          const created = {
            ...saved,
            project_id: coordinationProject.id,
            members: matchingItems.map((item) => ({
              session_id: item.sessionId, title: item.title, status: item.goal?.status ?? item.section,
            })),
          };
          return {
            ...current,
            coordinationGroups: [...(current.coordinationGroups ?? []).filter((entry) => entry.id !== saved.id), created],
          };
        });
        clearSelected();
      }
      refreshBoard();
    } catch (caught) {
      // diagnostic-expected: the retry alert shows the failure and the board reloads the current state from Core.
      setCoordinationError(caught instanceof Error ? caught.message : "Core could not update coordination.");
      refreshBoard();
    } finally {
      setCoordinationBusy(false);
    }
  };

  const coordinationView = (projectKey: string) => coordinationGroups
    .filter((group) => projectKey === ALL_PROJECTS || group.project_id === projectKey)
    .filter((group) => !stateFilter || searchedItems.some((item) => group.session_ids.includes(item.sessionId)))
    .map((group) => {
      const hasAttention = searchedItems.some((item) => group.session_ids.includes(item.sessionId) && item.state === "waiting");
      const open = hasAttention || !collapsedCoordination.has(group.id);
      return <section className={styles.coordinationGroup} key={group.id} aria-label="Coordinated goals">
        <div className={styles.coordinationHead}>
          <button type="button" className={styles.groupHead} aria-expanded={open} disabled={hasAttention} onClick={() => setCollapsedCoordination((current) => {
            const next = new Set(current);
            if (next.has(group.id)) next.delete(group.id);
            else next.add(group.id);
            return next;
          })}>
            {open ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
            <span className={styles.groupLabel}>Coordinated goals</span>
            <span className={styles.muted}>{group.members.length} goals</span>
            <span className={styles.coordinationOn}>On</span>
          </button>
          <button type="button" className={styles.secondary} aria-label="Manage coordination" disabled={coordinationBusy} onClick={() => void changeCoordination(group)}>Manage</button>
        </div>
        {open && <div className={styles.cards}>{group.members.map((member) => {
          const item = searchedItems.find((candidate) => candidate.sessionId === member.session_id);
          return item ? card(item) : <button key={member.session_id} type="button" className={styles.coordinationMember} onClick={() => openBrief(member.session_id)}>
            <strong>{member.title}</strong><span className={styles.muted}>{member.status}</span>
          </button>;
        })}</div>}
      </section>;
    });
  // One section of a project (or of every project, grouped by status): Completed starts collapsed.
  const sectionView = (group: ButlerBoardGroup, entry: ButlerBoardSectionGroup) => {
    const open = Boolean(stateFilter) || boardSectionOpen(sectionOpen, group.key, entry.section);
    const ordinaryItems = entry.items.filter((item) => !coordinated.has(item.sessionId));
    const count = ordinarySectionCount(group.key, entry);
    const page = entry.section === "completed" ? completed[group.key] : undefined;
    const groupSelected = [...selected.values()].filter((item) => (entry.section === "held" ? Boolean(item.hold) : item.section === entry.section && !item.hold) && (group.key === ALL_PROJECTS || item.project.id === group.key)).length;
    const hold = entry.section === "held" ? entry.items.find((item) => item.hold)?.hold : undefined;
    return <div key={entry.section} className={styles.boardSection} data-section={entry.section}>
      <div className={styles.sectionBar}>
        <button type="button" className={styles.sectionHead} aria-expanded={open} disabled={Boolean(stateFilter)} onClick={() => toggleSection(group.key, entry.section)}>
          {open ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          <i className={styles.sectionDot} data-section={entry.section} aria-hidden="true" />
          <span className={styles.sectionLabel}>{VIEW_SECTION_LABEL[entry.section]}</span>
          <span className={styles.muted}>{count.toLocaleString()}</span>
          {groupSelected > 0 && <span className={styles.muted}>· {groupSelected.toLocaleString()} selected</span>}
          {hold && <span className={styles.muted}>· {hold.reason} · {boardElapsed(hold.createdAt, clock) ?? "just now"}</span>}
        </button>
        {entry.section === "held" && open && <button type="button" className={styles.secondary} disabled={holdBusy} onClick={() => releaseItems(entry.items)}>
          <Play size={13} aria-hidden="true" /> Release all
        </button>}
        {/* Select all reads every idle goal from Core, so it is not offered beside a filtered few. */}
        {entry.section === "idle" && open && entry.count > 0 && !stateFilter && <label className={styles.selectAll}>
          <input type="checkbox" checked={allSelectedIn(group.key)} disabled={selecting !== undefined || selectingActive || Boolean(resumeRun)} onChange={() => void toggleSelectAll(group.key)} aria-label={group.label ? `Select all paused or blocked goals in ${group.label}` : "Select all paused or blocked goals"} />
          {selecting === group.key ? "Selecting…" : "Select all"}
        </label>}
        {entry.section !== "idle" && entry.section !== "completed" && open && entry.items.length > 1 && (() => {
          const all = entry.items.every((item) => selected.has(item.sessionId));
          return <label className={styles.selectAll}>
            <input type="checkbox" checked={all} disabled={selectionBusy} onChange={() => toggleLoaded(entry.items, !all)} aria-label={`Select all ${VIEW_SECTION_LABEL[entry.section].toLowerCase()} goal chats${group.label ? ` in ${group.label}` : ""}`} />
            Select all
          </label>;
        })()}
      </div>
      {open && <>
        {ordinaryItems.length > 0 && <div className={styles.cards}>{ordinaryItems.map(card)}</div>}
        {page?.error && <div className={styles.error} role="alert">{page.error} <button type="button" className={styles.link} onClick={() => void loadCompleted(group.key, page.items.length, coreCompleted(group.key))}>Retry</button></div>}
        {page?.loading && <p className={styles.muted}>Loading completed goal chats…</p>}
        {page?.nextOffset !== undefined && !page.loading && <button type="button" className={styles.link} onClick={() => void loadCompleted(group.key, page.nextOffset!, coreCompleted(group.key))}>Show more completed</button>}
      </>}
    </div>;
  };
  const boardSearch = <label className={`${styles.boardSearch} compound-search`}>
        <Search size={15} aria-hidden="true" />
        <input type="search" value={search} onChange={(event) => setSearch(event.target.value)} onKeyDown={(event) => { if (event.key === "Escape" && search) { event.preventDefault(); setSearch(""); } }} placeholder="Search projects and chats" aria-label="Search projects and chats" />
        {searching && <button type="button" className={styles.clearSearch} aria-label="Clear search" title="Clear search" onClick={() => setSearch("")}><X size={14} aria-hidden="true" /></button>}
      </label>;
  const boardView = <section className={styles.board} aria-label="Status board">
    <div className={styles.boardToolbar}>
      {compact && boardSearch}
      {compact && <button type="button" className={`${styles.iconButton} ${styles.boardTools}`} data-active={filteringStages ? "true" : undefined} aria-label="Board tools" title="Group, filter by stage, hold or resume" aria-expanded={boardToolsOpen} onClick={() => setBoardToolsOpen((open) => !open)}><SlidersHorizontal size={16} aria-hidden="true" /></button>}
      {(!compact || boardToolsOpen) && <>
      <div className={styles.organize}>
        <button type="button" className={styles.select} aria-haspopup="dialog" aria-expanded={organizeOpen} onClick={() => setOrganizeOpen((open) => !open)}>
          <SlidersHorizontal size={14} aria-hidden="true" /> Group: {grouping === "project" ? "Project" : "Status"} <ChevronDown size={13} aria-hidden="true" />
        </button>
        {organizeOpen && <div className={styles.popover} role="dialog" aria-label="Organize the board">
          <div className={styles.popoverHeading}>Group by</div>
          {(["project", "attention"] as const).map((value) => <label key={value} className={styles.option}>
            <input type="radio" name="butler-board-grouping" checked={grouping === value} onChange={() => { setGrouping(value); writeStorage(GROUPING_KEY, value); }} />
            {value === "attention" ? "Status" : "Project"}
          </label>)}
        </div>}
      </div>
      <div className={styles.stageControl}>
        <button type="button" className={styles.select} data-active={filteringStages ? "true" : undefined} aria-haspopup="dialog" aria-expanded={stageOpen} aria-label={`Filter by stage: ${stageFilterSummary(stageFilter)}`} onClick={() => setStageOpen((open) => !open)}>
          <Workflow size={14} aria-hidden="true" /> Stage: {stageFilterSummary(stageFilter)} <ChevronDown size={13} aria-hidden="true" />
        </button>
        {stageOpen && <div className={`${styles.popover} ${styles.stagePopover}`} role="dialog" aria-label="Filter by stage">
          <div className={styles.popoverHeading}>Show stages</div>
          {stageOptions.map((option) => <label key={option.label ?? "\u0000none"} className={styles.option}>
            <input type="checkbox" checked={option.selected} onChange={() => setStageFilter(toggleStageFilter(stageFilter, option.label))} />
            <span className={styles.optionLabel}>{option.name}</span>
            <span className={styles.optionCount}>{option.count.toLocaleString()}</span>
          </label>)}
          {filteringStages && <button type="button" className={styles.link} onClick={() => { setStageFilter(NO_STAGE_FILTER); setStageOpen(false); }}>Show all stages</button>}
        </div>}
      </div>
      {filteringStages && <button type="button" className={styles.iconButton} aria-label="Clear stage filter" title="Clear stage filter" onClick={() => setStageFilter(NO_STAGE_FILTER)}><X size={14} aria-hidden="true" /></button>}
      {!compact && boardSearch}
      {/* These act on the whole board, never on a filtered few. */}
      {!stateFilter && <>
      {((board?.counts.active ?? 0) > 0 || selectingActive) && <button type="button" className={styles.secondary}
        disabled={selectionBusy || selecting !== undefined} aria-busy={selectingActive}
        onClick={() => void selectAllActive()}>
        {selectingActive ? "Selecting active goals…" : searching || filteringStages ? "Select all matching active" : "Select all active"}
      </button>}
      {(board?.counts.active ?? 0) > 0 && <button type="button" className={styles.secondary} disabled={holdBusy || selectingActive || Boolean(resumeRun)} onClick={() => void holdEveryActive()}>
        <Pause size={13} aria-hidden="true" /> {holdBusy ? "Holding…" : filteringStages ? `Hold active in ${stageFilterSummary(stageFilter)}` : "Hold all active"}
      </button>}
      {(board?.counts.idle ?? 0) > 0 && <button type="button" className={styles.secondary} disabled={selecting !== undefined || selectingActive || Boolean(resumeRun)} onClick={() => void resumeAllIdle()}>
        <Play size={13} aria-hidden="true" /> {selecting === ALL_PROJECTS ? "Reading idle goals…" : filteringStages ? `Resume idle in ${stageFilterSummary(stageFilter)}` : "Resume all idle"}
      </button>}
      </>}
      </>}
      {board?.truncated && <span className={styles.muted}>Showing the first {board.items.length} goal chats; search to narrow.</span>}
    </div>
    {activeSelectionNote && <p className={styles.resumeStatus} data-failed={activeSelectionNote.failed || undefined} role={activeSelectionNote.failed ? "alert" : "status"}>{activeSelectionNote.text}</p>}
    {board && board.operatorActions.length > 0 && <OperatorActionsPanel requests={board.operatorActions} busy={resolvingRequests} error={requestError} onResolve={(request, outcome) => void resolveRequest(request, outcome)} />}
    {resumeRun && <p className={styles.resumeStatus} role="status">Resuming {resumeRun.done.toLocaleString()} of {resumeRun.total.toLocaleString()}…</p>}
    {runtimeRun && <p className={styles.resumeStatus} role="status">{runtimeRun.undo ? "Undoing" : "Switching"} {runtimeRun.done.toLocaleString()} of {runtimeRun.total.toLocaleString()}… <button type="button" className={styles.link} onClick={() => { runtimeStop.current = true; }}>Stop the rest</button></p>}
    {!runtimeRun && runtimeResult && (() => {
      const tally = bulkRuntimeTally(runtimeResult.outcomes);
      const parts = [tally.switched ? `${tally.switched} ${runtimeResult.undo ? "put back" : "switched"}` : "", tally.queued ? `${tally.queued} after ${tally.queued === 1 ? "its" : "their"} turn` : "", runtimeResult.stopped ? `${runtimeResult.stopped} stopped` : ""].filter(Boolean);
      return <p className={styles.resumeStatus} role="status" data-failed={tally.failed ? "true" : undefined}>
        {parts.join(" · ") || "Nothing switched"}{tally.failed ? `${parts.length ? " · " : ""}${tally.failed} failed; ${tally.failed === 1 ? "its card says" : "their cards say"} why.` : "."}
        {tally.failed > 0 && <button type="button" className={styles.link} disabled={selectionBusy} onClick={retryRuntime}>Retry {tally.failed}</button>}
        {!runtimeResult.undo && tally.switched + tally.queued > 0 && <button type="button" className={styles.link} disabled={selectionBusy} onClick={undoRuntime}>Undo</button>}
        <button type="button" className={styles.link} onClick={() => setRuntimeResult(undefined)}>Dismiss</button>
      </p>;
    })()}
    {!resumeRun && resumeSummary && <p className={styles.resumeStatus} role="status" data-failed={resumeSummary.failed ? "true" : undefined}>{resumeSummary.text} <button type="button" className={styles.link} onClick={() => setResumeSummary(undefined)}>Dismiss</button></p>}
    {board && searching && groups.length > 0 && <p className={styles.searchCount} role="status">{matchedChats} {matchedChats === 1 ? "goal chat" : "goal chats"} in {matchedProjects} {matchedProjects === 1 ? "project" : "projects"} match{search !== query ? " · searching Core…" : ""}</p>}
    {coordinationError && <p className={styles.error} role="alert">{coordinationError} Select Coordinate or Manage again to retry.</p>}
    {boardError && <div className={styles.error} role="alert">{boardError} The board retries on its own.</div>}
    {!board && !boardError && <p className={styles.muted}>Reading every project's goal chats…</p>}
    {board && stateFilter && groups.length > 0 && <p className={styles.searchCount} role="status">Showing {searchedItems.length.toLocaleString()} {searchedItems.length === 1 ? "goal chat" : "goal chats"} {STATE_FILTER_TEXT[stateFilter].some}{!searching && (states?.[stateFilter] ?? 0) > searchedItems.length ? ` of ${states![stateFilter].toLocaleString()}; search to find the rest` : ""}. <button type="button" className={styles.link} onClick={() => setPhoneStateFilter(undefined)}>Show all</button></p>}
    {board && filteringStages && <p className={styles.searchCount} role="status">Showing stage {stageFilterSummary(stageFilter)} · {stageTotal.toLocaleString()} {stageTotal === 1 ? "goal chat" : "goal chats"}. Hold and Resume act only on these. <button type="button" className={styles.link} onClick={() => setStageFilter(NO_STAGE_FILTER)}>Show all stages</button></p>}
    {board && groups.length === 0 && <p className={styles.empty}>{stateFilter && !searching ? <>{STATE_FILTER_TEXT[stateFilter].none} <button type="button" className={styles.link} onClick={() => setPhoneStateFilter(undefined)}>Show all</button></> : searching ? `No goal chats match “${search.trim()}”${filteringStages ? ` in stage ${stageFilterSummary(stageFilter)}` : ""}.` : filteringStages ? `No goal chats in stage ${stageFilterSummary(stageFilter)}.` : "No goal chats yet."}</p>}
    {groups.map((group) => {
      const sections = group.sections.filter((entry) => entry.count > 0 || entry.items.length > 0);
      const ordinarySections = sections.filter((entry) => ordinarySectionCount(group.key, entry) > 0
        || entry.items.some((item) => !coordinated.has(item.sessionId)));
      if (group.label === undefined) return <div key={group.key} className={styles.group}>{coordinationView(group.key)}{ordinarySections.map((entry) => sectionView(group, entry))}</div>;
      const open = Boolean(stateFilter) || !collapsed.has(group.key);
      return <div key={group.key} className={styles.group} data-project={group.key}>
        <button type="button" className={styles.groupHead} aria-expanded={open} disabled={Boolean(stateFilter)} onClick={() => toggleGroup(group.key)}>
          {open ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          <span className={styles.groupLabel}>{group.label}</span>
          <span className={styles.muted}>{group.total.toLocaleString()} {group.total === 1 ? "goal" : "goals"}</span>
          <span className={styles.groupCounts}>
            {sections.map((entry) => <span key={entry.section} data-section={entry.section}><i className={styles.sectionDot} data-section={entry.section} aria-hidden="true" />{entry.count.toLocaleString()} {VIEW_SECTION_LABEL[entry.section].toLowerCase()}</span>)}
          </span>
        </button>
        {open && coordinationView(group.key)}
        {open && ordinarySections.map((entry) => sectionView(group, entry))}
      </div>;
    })}
    {selected.size > 0 && <div className={styles.selectionBar} role="region" aria-label="Selected goal chats">
      <span className={styles.selectionCount}>{selected.size.toLocaleString()} selected</span>
      {canCoordinate && <button type="button" className={styles.primary} disabled={selectionBusy} onClick={() => void changeCoordination()}>
        {coordinationBusy ? "Saving…" : "Coordinate"}
      </button>}
      {compact
        ? <button type="button" className={styles.iconButton} disabled={selectionBusy} aria-label="Clear" title="Clear" onClick={clearSelected}><X size={16} aria-hidden="true" /></button>
        : <button type="button" className={styles.link} disabled={selectionBusy} onClick={clearSelected}>Clear</button>}
      <button type="button" className={styles.secondary} disabled={selectionBusy} aria-label="Ask Butler" onClick={askAboutSelected}>
        {compact ? "Ask" : "Ask Butler"}
      </button>
      {selectedResumable.length > 0 && <button type="button" className={selectedHoldable.length > selectedResumable.length ? styles.secondary : styles.primary} disabled={selectionBusy} onClick={() => void runResume(selectedResumable)}>
        <Play size={13} aria-hidden="true" /> {resumeRun ? `Resuming ${resumeRun.done} of ${resumeRun.total}…` : `Resume ${selectedResumable.length.toLocaleString()}`}
      </button>}
      {selectedHoldable.length > 0 && <button type="button" className={selectedHoldable.length > selectedResumable.length ? styles.primary : styles.secondary} disabled={selectionBusy} onClick={() => void runHold(selectedHoldable)}>
        <Pause size={13} aria-hidden="true" /> {holdBusy ? "Holding…" : `Hold ${selectedHoldable.length.toLocaleString()}`}
      </button>}
      {selectedHeld.length > 0 && <button type="button" className={selectedHeld.length === selectedItems.length ? styles.primary : styles.secondary} disabled={selectionBusy} onClick={() => releaseItems(selectedHeld)}>
        <Play size={13} aria-hidden="true" /> {`Release ${selectedHeld.length.toLocaleString()}`}
      </button>}
      {compact && <button type="button" className={styles.iconButton} aria-label="More actions" title="Priority, runtime, archive, delete" aria-expanded={selectionMore} onClick={() => { setSelectionMore((open) => !open); setRuntimeOpen(false); }}><MoreHorizontal size={18} aria-hidden="true" /></button>}
      {(!compact || selectionMore) && <>
      <button type="button" className={styles.secondary} disabled={selectionBusy} aria-pressed={selectedNormal.length === 0} title="High-priority goals are taken first, and Butler's check-ins cover only them" onClick={() => void setPriorityMany(selectedNormal.length ? selectedNormal : selectedItems, selectedNormal.length > 0)}>
        <ChevronUp size={13} aria-hidden="true" /> {priorityBusy ? "Saving…" : selectedNormal.length ? `High priority ${selectedNormal.length.toLocaleString()}` : `Clear priority ${selectedItems.length.toLocaleString()}`}
      </button>
      <button type="button" className={styles.secondary} disabled={selectionBusy} aria-expanded={runtimeOpen} aria-haspopup="dialog" data-active={runtimeOpen ? "true" : undefined} onClick={() => setRuntimeOpen((open) => !open)}>
        <Cpu size={13} aria-hidden="true" /> Runtime
      </button>
      {selectedPinnable.length > 0 && <button type="button" className={styles.secondary} disabled={selectionBusy} aria-pressed={selectedUnpinned.length === 0} title={selectedUnpinned.length ? "Pin each goal to the runtime it is on now: Butler's quota moves, routing and failover leave it there" : "Unpin: Butler and routing may move these goals again"} onClick={() => void setPinMany(selectedUnpinned.length ? selectedUnpinned : selectedPinnable, selectedUnpinned.length > 0)}>
        <LockKeyhole size={13} aria-hidden="true" /> {pinBusy ? "Saving…" : selectedUnpinned.length ? `Pin runtime ${selectedUnpinned.length.toLocaleString()}` : `Unpin ${selectedPinnable.length.toLocaleString()}`}
      </button>}
      {runtimeOpen && <ButlerRuntimePanel catalog={runtimeCatalog} catalogStatus={runtimeCatalogStatus} onRetryCatalog={retryRuntimeCatalog} items={selectedItems} compact={compact} onClose={() => setRuntimeOpen(false)} onApply={(plans) => void runRuntime(plans)} />}
      <button type="button" className={styles.secondary} disabled={selectionBusy} onClick={() => void removeChats(selectedItems, "archive")}>
        <Archive size={13} aria-hidden="true" /> {removeRun?.removal === "archive" ? `Archiving ${removeRun.done} of ${removeRun.total}…` : `Archive ${selectedItems.length.toLocaleString()}`}
      </button>
      <button type="button" className={styles.secondary} disabled={selectionBusy} onClick={() => void removeChats(selectedItems, "delete")}>
        <Trash2 size={13} aria-hidden="true" /> {removeRun?.removal === "delete" ? `Deleting ${removeRun.done} of ${removeRun.total}…` : `Delete ${selectedItems.length.toLocaleString()}`}
      </button>
      </>}
    </div>}
    {!selected.size && heldUndo && <div className={styles.selectionBar} role="status" aria-label="Held chats">
      <span className={styles.selectionCount}>Held {heldUndo.count.toLocaleString()} {heldUndo.count === 1 ? "chat" : "chats"}</span>
      <button type="button" className={styles.link} disabled={holdBusy} onClick={undoHold}>Undo</button>
      <button type="button" className={styles.iconButton} aria-label="Dismiss" title="Dismiss" onClick={() => setHeldUndo(undefined)}><X size={14} aria-hidden="true" /></button>
    </div>}
  </section>;

  // Projects with chats that need the operator or are working come first; the
  // rest stay one keystroke away in the picker instead of a thousand rows.
  const projectGroups = useMemo(() => projectPickerGroups(visibleProjects, board?.items ?? []), [visibleProjects, board]);

  const threadQuery = compact && threads.length > THREAD_SEARCH_FROM ? threadSearch.trim().toLowerCase() : "";
  const railThreads = butlerRailOrder(threads).filter(({ thread }) => !threadQuery || `${thread.title} ${thread.project.name}`.toLowerCase().includes(threadQuery));
  const threadsRail = <nav className={styles.rail} aria-label="Butler threads">
    <div className={styles.railHead}><h2>Projects</h2><span className={styles.muted}>one ongoing thread each</span></div>
    <ButlerProjectPicker groups={projectGroups} value={projectThreadId} onSelect={openProjectThread} />
    <div className={styles.railHead}>
      <h2>Threads</h2>
      {runningThreads > 0 && <span className={styles.muted}>{runningThreads} running</span>}
      <button type="button" className={styles.newThread} onClick={() => { openThread(undefined); setTarget("new"); composerRef.current?.focus(); }}><Plus size={14} aria-hidden="true" /> New</button>
    </div>
    {threadsError && <div className={styles.error} role="alert">{threadsError}</div>}
    {threads.length === 0 && !threadsError && <p className={styles.empty}>Ask Butler something below. Each question runs as its own thread, so you can ask the next one right away.</p>}
    {compact && threads.length > THREAD_SEARCH_FROM && <label className={`${styles.boardSearch} ${styles.threadSearch} compound-search`}>
      <Search size={15} aria-hidden="true" />
      <input type="search" value={threadSearch} onChange={(event) => setThreadSearch(event.target.value)} placeholder="Search threads" aria-label="Search threads" />
      {threadSearch && <button type="button" className={styles.clearSearch} aria-label="Clear thread search" title="Clear" onClick={() => setThreadSearch("")}><X size={14} aria-hidden="true" /></button>}
    </label>}
    {/* Select all reaches every thread, so it steps aside while a search hides some. */}
    {threads.length > 0 && !threadQuery && <label className={`${styles.threadSelectAll} focus-option`}>
      <input type="checkbox" checked={allThreadsPicked} disabled={pickableThreads.length === 0 || Boolean(bulkBusy)}
        ref={(input) => { if (input) input.indeterminate = pickedThreads.length > 0 && !allThreadsPicked; }}
        onChange={() => { setThreadPicks(allThreadsPicked ? new Set() : new Set(pickableThreads.map((thread) => thread.sessionId))); setBulkConfirm(false); setBulkNote(undefined); }}
        aria-label="Select all available threads" />
      <span>Select all</span>
    </label>}
    {pickedThreads.length > 0 && <div className={styles.threadBulk} role="group" aria-label="Selected threads">
      <span className={styles.threadBulkCount}>{pickedThreads.length} selected</span>
      <span className={styles.threadActions}>
        <button type="button" className={styles.threadAction} disabled={Boolean(bulkBusy)} title="Hide the selected threads from Butler mode; they stay in their projects' archived chats" onClick={() => void removePickedThreads("archive")}>{bulkBusy === "archive" ? "Archiving…" : "Archive"}</button>
        <button type="button" className={`${styles.threadAction} ${styles.threadDelete}`} disabled={Boolean(bulkBusy)} aria-expanded={bulkConfirm} onClick={() => setBulkConfirm(true)}>Delete</button>
        <button type="button" className={styles.iconButton} disabled={Boolean(bulkBusy)} aria-label="Clear selection" title="Clear selection" onClick={() => { setThreadPicks(new Set()); setBulkConfirm(false); }}><X size={15} aria-hidden="true" /></button>
      </span>
      {bulkConfirm && <div className={styles.confirmDelete} role="group" aria-label="Confirm delete">
        <p>Delete {pickedThreads.length} {pickedThreads.length === 1 ? "thread" : "threads"} and their messages? This can't be undone.</p>
        <span className={styles.threadActions}>
          <button type="button" className={styles.dangerButton} disabled={Boolean(bulkBusy)} onClick={() => void removePickedThreads("delete")}>{bulkBusy === "delete" ? "Deleting…" : `Delete ${pickedThreads.length}`}</button>
          <button type="button" className={styles.threadAction} disabled={Boolean(bulkBusy)} onClick={() => setBulkConfirm(false)}>Cancel</button>
        </span>
      </div>}
    </div>}
    {bulkNote && <p className={bulkNote.failed ? styles.error : styles.muted} role={bulkNote.failed ? "alert" : "status"}>{bulkNote.text}</p>}
    {threadQuery && !railThreads.length && <p className={styles.empty}>No threads match “{threadSearch.trim()}”.</p>}
    <ul className={styles.threadList}>{railThreads.map(({ thread, side }) => {
      const state = live[thread.sessionId] && !live[thread.sessionId].error ? "working" : threadRailState(thread.state, thread.answered);
      const running = threadRunning(thread);
      return <li key={thread.sessionId} className={styles.threadRow} data-side={side ? "true" : undefined} data-picked={threadPicks.has(thread.sessionId) && !running ? "true" : undefined}>
        <label className={styles.threadPick} title={running ? "Butler is still answering this thread" : threadPicks.has(thread.sessionId) ? "Deselect" : "Select to archive or delete"}>
          <input type="checkbox" checked={threadPicks.has(thread.sessionId) && !running} disabled={running || Boolean(bulkBusy)} onChange={() => toggleThreadPick(thread.sessionId)} aria-label={`Select ${thread.title}`} />
        </label>
        <button type="button" className={styles.thread} aria-current={thread.sessionId === openThreadId ? "true" : undefined} onClick={() => openThread(thread.sessionId)}>
          <span className={styles.threadHead}><i className={styles.dot} data-state={state === "idle" ? "done" : state === "unanswered" ? "idle" : state} aria-hidden="true" /><span className={styles.threadTitle}>{thread.title}</span><span className={styles.threadState} data-state={state}>{THREAD_STATE_LABEL[state]}</span></span>
          <span className={styles.muted}>{side ? "Side chat" : thread.project.name}</span>
        </button>
      </li>;
    })}</ul>
  </nav>;

  const openLive = openThreadId ? live[openThreadId] : undefined;
  const openActivity = openThreadId ? activity[openThreadId] : undefined;
  const openLiveWork = openThreadId ? liveWork[openThreadId] : undefined;
  // While the open thread is answering, an empty composer offers Stop, also
  // in New thread mode (a just-started thread stays there); a typed reply
  // queues, or Send now interrupts, and a typed new question starts a thread.
  const openAnswering = Boolean(openThreadSummary && (openThreadSummary.state === "working" || streams.current.has(openThreadSummary.sessionId) || (openLive && !openLive.error)));
  const replyQueues = target === "reply" && openAnswering;
  const hasMessage = Boolean(draft.trim()) || butlerDrafts.length > 0;
  const showStop = openAnswering && !hasMessage;
  const stopOpenThread = async () => {
    if (!api || !openThreadSummary || stopping) return;
    const sessionId = openThreadSummary.sessionId;
    setStopping(true);
    setComposerError("");
    try {
      const turnId = openActivity?.turnId ?? openThreadSummary.turnId ?? (await api.getPendingChatTurn(sessionId))?.id;
      if (turnId) await api.cancelChatTurn(turnId);
      threadsEtag.current = undefined;
      threadsPoll.current?.poke();
      await loadMessages(sessionId);
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.thread_stop_failed", "Butler mode could not stop a thread's response.", caught, "butler_mode");
      setComposerError(`${caught instanceof Error ? caught.message : "Core could not stop this response."} Butler may still be working; try again.`);
    } finally {
      setStopping(false);
    }
  };
  const threadMessages = openThreadId ? messages[openThreadId] ?? [] : [];
  const openEdit = messageEdit?.message.sessionId === openThreadId ? messageEdit : undefined;
  const canEditMessage = Boolean(api && openThreadSummary?.state === "idle" && !openAnswering && !starting && !threadAction?.busy && !bulkBusy);
  const cancelMessageEdit = () => {
    setMessageEdit(undefined);
    requestAnimationFrame(() => (editTrigger.current?.isConnected ? editTrigger.current : composerRef.current)?.focus());
  };
  const messageEditor = openEdit && <form className={styles.messageEditor} onSubmit={resendMessage}>
    <textarea autoFocus rows={3} aria-label="Edit message" value={openEdit.text} readOnly={openEdit.busy || Boolean(openEdit.request)}
      onChange={(event) => setMessageEdit({ ...openEdit, text: event.target.value })}
      onKeyDown={(event) => {
        if (event.key === "Escape" && !openEdit.busy) { event.preventDefault(); cancelMessageEdit(); }
        if (isSendNowShortcut(event)) { event.preventDefault(); if (canEditMessage && !openEdit.busy) event.currentTarget.form?.requestSubmit(); }
      }} />
    {openEdit.error && <p className={styles.error} role="alert">{openEdit.error}</p>}
    {!openEdit.request && <p className={styles.muted}>Sending replaces this message and removes the conversation after it.</p>}
    <div className={styles.messageEditActions}>
      <button type="button" className={styles.threadAction} disabled={openEdit.busy} onClick={cancelMessageEdit}>Cancel</button>
      <button type="submit" className={styles.primary} disabled={!canEditMessage || openEdit.busy || !openEdit.text.trim()}>
        {openEdit.busy ? "Sending…" : openEdit.request ? "Retry send" : "Send edited message"}
      </button>
    </div>
  </form>;
  const replyEditBusy = target === "reply" && openEdit?.busy;
  // The original question records which project replies belong together.
  const firstQuestionIndex = threadMessages.findIndex((message) => message.role === "user");
  const firstQuestion = threadMessages[firstQuestionIndex];
  const firstContent = firstQuestion?.content ?? openLive?.batchQuestion;
  const originalQuestion = firstContent ? parseButlerQuestion(firstContent) : undefined;
  const openSiblings = originalQuestion?.siblings ?? [];
  const showCombined = Boolean(openThreadId && openSiblings.length && params.get("reply") !== "project");
  const nextQuestionIndex = threadMessages.findIndex((message, index) => index > firstQuestionIndex && message.role === "user");
  const showingBatchStream = showCombined && Boolean(openLive?.batchQuestion || nextQuestionIndex < 0 && !openLive);
  const combinedAnswer = showCombined && openThreadId && originalQuestion && <ButlerCombinedAnswer
    anchorId={openThreadId} prompt={originalQuestion.prompt}
    projects={[{ threadId: openThreadId, projectName: openThreadSummary?.project.name
      ?? engagements.find((project) => project.id === firstQuestion?.engagementId)?.name ?? "Project" }, ...openSiblings]
      .map((project) => {
        const summary = threads.find((thread) => thread.sessionId === project.threadId);
        return { ...project, state: summary?.state, updatedAt: summary?.updatedAt,
          messages: messages[project.threadId], live: live[project.threadId]?.batchQuestion ? live[project.threadId] : undefined,
          readError: threadError[project.threadId] };
      })}
    readMessages={coreState === "online" && api ? loadMessages : undefined}
    onOpenThread={(threadId) => openThread(threadId, true)} onOpenGoal={openBrief} />;
  const aboutProjects = askTrayProjects(about);
  // Content grows while Butler answers: keep a following reader on the newest
  // message, and recheck after each render whether it is in view.
  useLayoutEffect(() => {
    const element = messagesRef.current;
    if (element && followLatest.current) element.scrollTop = element.scrollHeight;
    measureLatest();
  });
  const railToggle = compact ? null : <button type="button" className={styles.iconButton} aria-label={railHidden ? "Show threads list" : "Hide threads list"} title={railHidden ? "Show threads list" : "Hide threads list"} aria-pressed={railHidden} onClick={() => setHidden((prior) => ({ ...prior, rail: !prior.rail }))}><PanelLeft size={16} aria-hidden="true" /></button>;
  const boardToggle = compact ? null : <button type="button" className={`${styles.iconButton} ${styles.panelToggleEnd}`} aria-label={boardHidden ? "Show board" : "Hide board"} title={boardHidden ? "Show board" : "Hide board"} aria-pressed={boardHidden} onClick={() => setHidden((prior) => ({ ...prior, board: !prior.board }))}><PanelRight size={16} aria-hidden="true" /></button>;
  // A phone lists the threads at full height above the composer, and steps the list aside while a question is typed.
  const listingThreads = compact && !openThreadId && !about.length && !pendingSend && !(draft && composerFocused);
  const conversation = <section className={styles.conversation} data-list={listingThreads ? "true" : undefined} aria-label={openThreadSummary ? `Thread: ${openThreadSummary.title}` : "New Butler thread"}>
    <div className={styles.threadBar}>
      {compact && <button type="button" className={styles.iconButton} aria-label="Back to threads" title="Back to threads" onClick={() => openThread(undefined)}><ArrowLeft size={16} aria-hidden="true" /></button>}
      {railToggle}
      <div className={styles.threadIdentity}>
        {openThreadSummary && rename?.sessionId === openThreadSummary.sessionId
          ? <form className={styles.renameForm} onSubmit={(event) => { event.preventDefault(); void renameThread(openThreadSummary.sessionId); }}>
            <input value={rename.draft} maxLength={200} autoFocus aria-label="Thread name" disabled={rename.busy} onChange={(event) => setRename({ ...rename, draft: event.target.value, error: undefined })} onKeyDown={(event) => { if (event.key === "Escape") { event.preventDefault(); setRename(undefined); } }} />
            <button type="submit" className={styles.iconButton} disabled={rename.busy || !rename.draft.trim()} aria-label="Save name" aria-busy={rename.busy} title="Save name"><Check size={16} aria-hidden="true" /></button>
            <button type="button" className={styles.iconButton} disabled={rename.busy} aria-label="Cancel rename" title="Cancel rename" onClick={() => setRename(undefined)}><X size={16} aria-hidden="true" /></button>
          </form>
          : <h2>{openThreadSummary?.title ?? "New thread"}</h2>}
        {openThreadSummary && <span className={styles.muted}>{showCombined ? `${openSiblings.length + 1} projects` : openThreadSummary.project.name}</span>}
      </div>
      {openThreadSummary && (() => {
        const running = openEdit?.busy || openThreadSummary.state === "working" || streams.current.has(openThreadSummary.sessionId) || Boolean(live[openThreadSummary.sessionId] && !live[openThreadSummary.sessionId].error);
        const sideRunning = threads.some((item) => item.sideOf === openThreadSummary.sessionId && threadRunning(item));
        const busy = threadAction?.sessionId === openThreadSummary.sessionId ? threadAction.busy : undefined;
        const why = running ? "Butler is still answering this thread. Wait for it to finish first." : sideRunning ? "Butler is still answering one of this thread's side chats. Wait for it to finish first." : undefined;
        const canBranch = Boolean(messages[openThreadSummary.sessionId]?.some((item) => item.role === "assistant"));
        return <span className={styles.threadActions}>
          <button type="button" className={styles.iconButton} disabled={!api || sideStarting || !canBranch} aria-busy={sideStarting} aria-label="Start a side chat" title={canBranch ? "Side chat: branch this thread from Butler's latest reply" : "A side chat branches from a Butler reply; wait for Butler's first answer"} onClick={() => void startSideChat(openThreadSummary)}><GitBranch size={16} aria-hidden="true" /></button>
          {rename?.sessionId !== openThreadSummary.sessionId && <button type="button" className={styles.iconButton} disabled={Boolean(busy)} aria-label="Rename thread" title="Rename thread" onClick={() => setRename({ sessionId: openThreadSummary.sessionId, draft: openThreadSummary.title })}><Pencil size={16} aria-hidden="true" /></button>}
          <button type="button" className={styles.iconButton} disabled={running || sideRunning || Boolean(busy)} aria-label="Archive" aria-busy={busy === "archive"} title={why ?? "Archive thread"} onClick={() => void removeThread(openThreadSummary.sessionId, "archive")}><Archive size={16} aria-hidden="true" /></button>
          <button type="button" className={`${styles.iconButton} ${styles.threadDelete}`} disabled={running || sideRunning || Boolean(busy)} title={why ?? "Delete this thread and its messages"} aria-expanded={confirmDelete === openThreadSummary.sessionId} aria-label="Delete" onClick={() => setConfirmDelete(openThreadSummary.sessionId)}><Trash2 size={16} aria-hidden="true" /></button>
        </span>;
      })()}
      {boardToggle}
    </div>
    {openThreadSummary && confirmDelete === openThreadSummary.sessionId && <div className={styles.confirmDelete} role="group" aria-label="Confirm delete">
      <p>{(() => { const sides = threads.filter((item) => item.sideOf === openThreadSummary.sessionId).length; return sides ? `Delete this thread, its ${sides} side ${sides === 1 ? "chat" : "chats"} and their messages? This can't be undone.` : "Delete this thread and its messages? This can't be undone."; })()}</p>
      <span className={styles.threadActions}>
        <button type="button" className={styles.dangerButton} disabled={threadAction?.busy === "delete"} onClick={() => void removeThread(openThreadSummary.sessionId, "delete")}>{threadAction?.busy === "delete" ? "Deleting…" : "Delete thread"}</button>
        <button type="button" className={styles.threadAction} disabled={threadAction?.busy === "delete"} onClick={() => setConfirmDelete(undefined)}>Cancel</button>
      </span>
    </div>}
    {openThreadSummary && threadAction?.sessionId === openThreadSummary.sessionId && threadAction.error && <div className={styles.error} role="alert">{threadAction.error}</div>}
    {openThreadSummary && rename?.sessionId === openThreadSummary.sessionId && rename.error && <div className={styles.error} role="alert">{rename.error}</div>}
    {sideError && <div className={styles.error} role="alert">{sideError}</div>}
    {sideTabs.length > 0 && <div className={styles.sideTabs} role="tablist" aria-label="Thread and side chats">
      {sideTabs.map((tab) => {
        const tabState = live[tab.sessionId] && !live[tab.sessionId].error ? "working" : threadRailState(tab.state, tab.answered);
        return <span key={tab.sessionId} className={styles.sideTab} data-selected={tab.sessionId === openThreadId ? "true" : undefined}>
          <button type="button" role="tab" aria-selected={tab.sessionId === openThreadId} title={tab.title} onClick={() => openThread(tab.sessionId)}>
            <i className={styles.dot} data-state={tabState === "idle" ? "done" : tabState === "unanswered" ? "idle" : tabState} aria-hidden="true" />
            <span className={styles.sideTabTitle}>{tab.sideOf ? tab.title : "Main thread"}</span>
          </button>
          {tab.sideOf && <button type="button" className={styles.chipClose} disabled={threadRunning(tab) || Boolean(threadAction?.busy)} aria-label={`Archive side chat ${tab.title}`} title={threadRunning(tab) ? "Butler is still answering this side chat" : "Archive side chat"} onClick={() => void closeSideChat(tab)}><X size={12} aria-hidden="true" /></button>}
        </span>;
      })}
    </div>}
    {openSideParent && <p className={styles.sideOrigin}><GitBranch size={13} aria-hidden="true" /><span>Branched from</span><button type="button" className={styles.link} onClick={() => openThread(openSideParent.sessionId)}>{openSideParent.sideOf ? openSideParent.title : "Main thread"}</button>{openThreadSummary?.inheritedMessageCount ? <span className={styles.muted}>· {openThreadSummary.inheritedMessageCount} earlier {openThreadSummary.inheritedMessageCount === 1 ? "message" : "messages"} copied</span> : null}</p>}
    {openSiblings.length > 0 && !showCombined && <p className={styles.siblings}><button type="button" className={styles.link} onClick={() => openThread(openThreadId)}>Combined answer</button><span className={styles.muted}>Asked together with</span>{openSiblings.map((item) => <button key={item.threadId} type="button" className={styles.link} onClick={() => openThread(item.threadId, true)}>{item.projectName} →</button>)}</p>}
    <div className={styles.messagesWrap}>
    <div ref={messagesRef} className={styles.messages} role="log" aria-label="Butler thread messages" aria-live="polite" onScroll={readerScrolled}
      data-selection-source-kind="conversation" data-selection-source-id={openThreadId ?? undefined} data-selection-source-label={openThreadSummary ? excerptSource(openThreadSummary) : "Butler conversation"}>
      {!openThreadId && <p className={styles.empty}>Ask Butler about anything across your projects — what needs you, what's stuck, what to pause. Butler keeps working on each thread while you start the next.</p>}
      {openThreadId && !showCombined && threadError[openThreadId] && <div className={styles.error} role="alert">{threadError[openThreadId]} <button type="button" className={styles.link} onClick={() => void loadMessages(openThreadId)}>Retry</button></div>}
      {showCombined && !firstQuestion && <><div className={styles.question}>{openLive?.prompt}</div>{combinedAnswer}</>}
      {threadMessages.map((message, index) => {
        if (showCombined && index === firstQuestionIndex) return <div key={message.id}>
          <div className={styles.question}>{originalQuestion?.prompt}</div>
          {combinedAnswer}
        </div>;
        if (showCombined && index > firstQuestionIndex && (nextQuestionIndex < 0 || index < nextQuestionIndex)) return null;
        if (isMonitorWake(message)) return <div key={message.id ?? index}><MonitorWakeCard message={message} /></div>;
        const copied = index < inheritedCount;
        return <Fragment key={message.id ?? index}>
        {inheritedCount > 0 && index === inheritedCount && <div className={styles.sideSeparator} role="separator">This side chat</div>}
        <div className={`${message.role === "user" ? styles.question : styles.answer}${copied ? ` ${styles.copiedMessage}` : ""}`}>
          <div className={message.role === "user" ? styles.questionHeader : styles.answerHeader}>
            <Timestamp className={styles.messageTime} value={message.createdAt} />
            <CopyMessageButton className={styles.iconButton} text={message.role === "user" ? parseButlerQuestion(message.content).prompt || message.content : butlerAnswerText(message)} />
            {message.role === "assistant" && message.id && openThreadSummary && <button type="button" className={styles.iconButton} aria-label="Branch from here" title="Start a side chat from this reply" disabled={!api || sideStarting} onClick={() => void startSideChat(openThreadSummary, message.id)}><GitBranch size={14} aria-hidden="true" /></button>}
            {message.role === "user" && <button type="button" className={styles.iconButton}
              aria-label="Edit message" title={openAnswering ? "Wait for Butler to finish before editing" : "Edit message"}
              disabled={!canEditMessage || Boolean(messageEdit)}
              onClick={(event) => {
                editTrigger.current = event.currentTarget;
                const { prompt } = parseButlerQuestion(message.content);
                setMessageEdit({ message, originalIds: threadMessages.map((item) => item.id), text: prompt, prefix: message.content.slice(0, message.content.length - prompt.length), busy: false });
              }}><Pencil size={14} aria-hidden="true" /></button>}
          </div>
          {message.role === "assistant" && <ButlerSavedWorkBlock title={`Butler's work for message ${index + 1}`} message={message} api={api} sessionId={openThreadId ?? undefined} />}
          {message.role === "user" ? <ButlerQuestion content={message.content} onOpenGoal={openBrief} editing={openEdit?.message.id === message.id} /> : <ButlerMarkdown content={butlerAnswerText(message)} />}
          {openEdit?.message.id === message.id && messageEditor}
        </div>
        </Fragment>;
      })}
      {openEdit && !openEdit.busy && !threadMessages.some((message) => message.id === openEdit.message.id) && <div className={styles.editPanel}>{messageEditor}</div>}
      {pendingSend && (pendingSend.threadId ? pendingSend.threadId === openThreadId : !openThreadId) && <>
        <div className={styles.question}>{pendingSend.prompt}</div>
        <p className={styles.working}><i className={styles.dot} data-state="working" aria-hidden="true" /> Starting Butler’s response…</p>
      </>}
      {!showingBatchStream && openLive && !threadMessages.some((message) => message.role === "user" && message.content.endsWith(openLive.prompt)) && <div className={styles.question}>{openLive.prompt}</div>}
      {!showingBatchStream && openThreadId && (openActivity || openLiveWork) && <ButlerLiveWorkBlock
        title="Butler's work"
        work={openLiveWork}
        cards={openActivity?.cards ?? []}
        phase={openActivity?.state === "waiting" ? "needs_you" : openActivity?.state === "failed" ? "failed" : openLive?.text && !openActivity?.cards.some((card) => card.status === "running") ? "writing" : "working"}
        nowLabel={openActivity?.detail ?? "Butler is working"}
      />}
      {!showingBatchStream && openLive && (openLive.text ? <div className={styles.answer}><ButlerMarkdown content={openLive.text} /></div> : !openLive.error && !openActivity && !openLiveWork && <p className={styles.working}><i className={styles.dot} data-state="working" aria-hidden="true" /> Butler is working on this…</p>)}
      {openThreadId && threadProposals[openThreadId]?.map((proposal) => <ProposalCard key={proposal.sessionId} proposal={proposal} note={actionNote[proposal.sessionId]} actions={proposal.kind === "goal_chat_proposal" ? proposalActions(proposal.sessionId, proposal.title) : null} onOpenBrief={() => openBrief(proposal.sessionId)} />)}
      {!showingBatchStream && openLive?.browserAction && <p className={styles.note}>Butler asked this device to finish a step in the browser (for example a picker or setting). Open the Butler panel to complete it there.</p>}
      {!showingBatchStream && openLive?.error && !openEdit?.request && <div className={styles.error} role="alert">{openLive.error}</div>}
      {openThreadSummary && openThreadSummary.state === "idle" && openThreadSummary.answered === false && openThreadId && messages[openThreadId] && !openLive && !openActivity && !pendingSend && !streams.current.has(openThreadSummary.sessionId) && <p className={styles.note} role="status">{threadMessages.length ? "Butler didn't answer this. Reply to try again." : "Butler never received this question. Ask it again below."}</p>}
      {!showingBatchStream && openThreadSummary && !openLive && !openActivity && openThreadSummary.state !== "idle" && <p className={styles.working}><i className={styles.dot} data-state={openThreadSummary.state} aria-hidden="true" /> {openThreadSummary.state === "waiting" ? "Butler's answer is waiting for you. Open its conversation to approve or answer." : "Butler is working on this thread…"}</p>}
    </div>
    {awayFromLatest && <button type="button" className={styles.jumpLatest} aria-label="Jump to latest message" title="Jump to latest message" onClick={jumpToLatest}><ArrowDown size={16} aria-hidden="true" /></button>}
    </div>
    <form className={styles.composer} onSubmit={(event) => void send(event)}>
      {butlerDrafts.length > 0 && <div className={styles.contextPack} role="group" aria-label="Selected context for Butler">
        <button type="button" className={styles.contextToggle} aria-expanded={annotationsOpen} onClick={() => setAnnotationsOpen((open) => !open)}>
          {annotationsOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          <span>{butlerDrafts.length} {butlerDrafts.length === 1 ? "annotation" : "annotations"}</span>
          <span className={styles.muted}>Sent with your next message</span>
        </button>
        {annotationsOpen && butlerDrafts.map((item, index) => <div key={`${item.source.kind}:${item.source.id ?? ""}:${index}`} className={styles.excerpt}>
          <div className={styles.excerptBody}>
            <q className={styles.excerptQuote} title={item.text.slice(0, 400)}>{excerptPreview(item.text)}</q>
            {noteEdit?.index === index
              ? <textarea className={styles.excerptNoteInput} rows={2} autoFocus maxLength={SELECTION_NOTE_LIMIT} aria-label={`Your note on ${item.source.label}`} placeholder="What should Butler notice here?" value={noteEdit.text}
                onChange={(event) => setNoteEdit({ index, text: event.target.value })}
                onBlur={() => { drafts?.noteButlerDraft(index, noteEdit.text); setNoteEdit(undefined); }}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.blur(); }
                  if (event.key === "Escape") { event.preventDefault(); setNoteEdit(undefined); }
                }} />
              : item.note && <span className={styles.excerptNote}>{item.note}</span>}
            <span className={styles.muted}>{item.source.label}{item.truncated ? " · shortened" : ""}</span>
          </div>
          <button type="button" className={styles.chipClose} aria-label={item.note ? `Edit your note on ${item.source.label}` : `Add a note on ${item.source.label}`} title={item.note ? "Edit note" : "Add note"} onMouseDown={(event) => { if (noteEdit?.index === index) event.preventDefault(); }} onClick={() => setNoteEdit(noteEdit?.index === index ? undefined : { index, text: item.note ?? "" })}><Pencil size={12} aria-hidden="true" /></button>
          <button type="button" className={styles.chipClose} aria-label={`Remove ${item.source.label} from Butler context`} title="Remove" onClick={() => { setNoteEdit(undefined); drafts?.removeButlerDraft(index); }}><X size={12} aria-hidden="true" /></button>
        </div>)}
      </div>}
      {about.length > 0 && <div className={styles.askTray} role="group" aria-label="Goals in your question">
        {about.length > 1 && <div className={styles.askTrayHead}>
          <span><strong>About {about.length} goals</strong>{aboutProjects.length > 1 && <span className={styles.muted}> in {aboutProjects.length} projects</span>}</span>
          <button type="button" className={styles.link} onClick={() => clearTray()}>Clear all</button>
        </div>}
        <div className={styles.about}>
          {about.length === 1 && <span className={styles.muted}>About</span>}
          {(trayExpanded ? about : about.slice(0, 4)).map((item) => <span key={item.sessionId} className={styles.chip}><i className={styles.dot} data-state={item.state} aria-hidden="true" /><span className={styles.chipTitle}>{item.title}</span>{aboutProjects.length > 1 && <span className={styles.muted}>{item.project.name}</span>}<button type="button" className={styles.chipClose} aria-label={`Remove ${item.title} from the question`} title="Remove from question" onClick={() => removeFromTray(item.sessionId)}><X size={12} aria-hidden="true" /></button></span>)}
          {!trayExpanded && about.length > 4 && <button type="button" className={styles.chipMore} aria-expanded="false" onClick={() => setTrayExpanded(true)}>+{about.length - 4} more</button>}
        </div>
      </div>}
      {trayUndo && <p className={styles.note} role="status">{trayUndo.message} <button type="button" className={styles.link} onClick={undoTray}>Undo</button></p>}
      {openThreadId && <QueuedMessages key={openThreadId} queue={threadQueue} label="Thread queue" sentWhen="when Butler finishes this answer" className={styles.threadQueue} interrupts={openAnswering} onSendNow={(item) => void (async () => { if (await threadQueue.mutate({ action: "interrupt", item_id: item.id }) && openAnswering) await stopOpenThread(); })()} />}
      {openThreadId && <ButlerMonitorsBar api={api ?? undefined} sessionId={openThreadId} creating={creatingMonitor} onCreatingChange={setCreatingMonitor}
        action={target === "reply" && aboutProjects.length <= 1 && (
          <button type="button" className={styles.monitorPill} aria-expanded={creatingMonitor} title="Butler checks the goal in this thread each time it changes" disabled={!api} onClick={() => setCreatingMonitor((value) => !value)}><Eye size={14} aria-hidden="true" />Monitor a goal</button>
        )} />}
      {composerError && <div className={styles.error} role="alert">{composerError}</div>}
      <div className={`${styles.inputRow} message-frame`}>
        <textarea ref={composerRef} rows={compact ? 2 : 1} value={draft} onChange={(event) => setDraft(event.target.value)} onKeyDown={onComposerKey} onFocus={() => setComposerFocused(true)} onBlur={() => setComposerFocused(false)} aria-label="Message Butler" placeholder={replyQueues ? queuedDraftPlaceholder("reply") : about.length > 1 ? "Ask Butler about these goals" : target === "reply" && openThreadSummary ? "Reply in this thread" : compact ? "Ask Butler anything" : "Ask Butler anything — each question runs as its own thread"} />
        {replyQueues && hasMessage && <button type="button" className={styles.sendNow} aria-label="Send now" aria-keyshortcuts={sendNowShortcutLabel() === "⌘↵" ? "Meta+Enter" : "Control+Enter"} title={`Stop Butler's answer and send this now (${sendNowShortcutLabel()})`} disabled={starting || stopping || !api || replyEditBusy} onClick={() => void send(undefined, true)}><Send size={14} aria-hidden="true" /><span>Send now</span></button>}
        {showStop
          ? <button type="button" className={`${styles.send} ${styles.stop}`} aria-label="Stop response" title="Stop Butler's response in this thread" disabled={stopping || !api} onClick={() => void stopOpenThread()}><Square size={14} aria-hidden="true" /></button>
          : replyQueues ? <button type="submit" className={styles.send} aria-label="Queue reply" title="Send after Butler's current answer (↵)" disabled={!hasMessage || starting || !api || replyEditBusy}><ListTodo size={16} aria-hidden="true" /></button>
          : <button type="submit" className={styles.send} aria-label={aboutProjects.length > 1 ? "Start threads" : target === "reply" && openThreadSummary ? "Send reply" : "Start thread"} title={aboutProjects.length > 1 ? "Start one thread in each project" : target === "reply" && openThreadSummary ? "Send reply" : "Start thread"} disabled={!hasMessage || starting || !api || replyEditBusy}><ArrowUp size={16} aria-hidden="true" /></button>}
      </div>
      {aboutProjects.length > 1 ? <div className={styles.targets}>
        <button type="button" className={styles.target} aria-pressed="true">New threads</button>
        <span className={styles.muted}>Starts {aboutProjects.length} threads — {askTraySummary(about)}. A thread acts only in its own project.</span>
      </div> : target === "new" && visibleProjects.length > 0 && <div className={styles.targets}>
        <label className={styles.projectPick}><span className={styles.muted}>{openThreadSummary ? "Starts a new thread in" : "New thread in"}</span>
          <select value={newThreadProject ?? ""} onChange={(event) => { setNewThreadProject(event.target.value); const value = event.target.value; const kept = about.filter((item) => item.project.id === value); if (kept.length !== about.length) { const dropped = about.length - kept.length; setTrayUndo({ items: about, message: `Removed ${dropped} ${dropped === 1 ? "goal" : "goals"} in other projects from the question.` }); setAbout(kept); } }} aria-label="Project for the new thread">
            {visibleProjects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
          </select>
        </label>
      </div>}
    </form>
  </section>;

  // ↑ and ↓ step through the board's chats while a brief is open.
  const boardOrder = useMemo(() => groups.flatMap((group) => !stateFilter && group.label !== undefined && collapsed.has(group.key) ? [] : group.sections
    .filter((entry) => stateFilter || boardSectionOpen(sectionOpen, group.key, entry.section))
    .flatMap((entry) => entry.items.map((item) => item.sessionId))), [groups, collapsed, sectionOpen, stateFilter]);
  useEffect(() => {
    if (!briefId) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if ((event.key !== "ArrowUp" && event.key !== "ArrowDown") || event.defaultPrevented || popup) return;
      const target = event.target;
      if (target instanceof HTMLElement && (target.closest("input, textarea, select, [contenteditable=true], [role=log]"))) return;
      const index = boardOrder.indexOf(briefId);
      const next = boardOrder[index + (event.key === "ArrowDown" ? 1 : -1)];
      if (index < 0 || !next) return;
      event.preventDefault();
      updateParams((params) => params.set("chat", next));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [briefId, boardOrder, popup, updateParams]);

  const allItems = [...(board?.items ?? []), ...Object.values(completed).flatMap((page) => page.items)];
  allItemsRef.current = allItems;
  const briefItem = briefId ? allItems.find((item) => item.sessionId === briefId) : undefined;
  const briefIndex = briefId ? boardOrder.indexOf(briefId) : -1;
  const scopeProject = sectionProject;
  const loading = <p className={styles.muted} role="status">Loading…</p>;

  const brief = briefId && api ? <Suspense fallback={<section className={styles.board}>{loading}</section>}><ButlerChatBrief api={api} sessionId={briefId} turnId={briefItem?.turnId}
    position={briefIndex >= 0 ? `${briefIndex + 1} of ${boardOrder.length}` : undefined}
    onBack={closeBrief}
    onStep={compact && briefIndex >= 0 ? (step) => { const next = boardOrder[briefIndex + step]; if (next) updateParams((params) => params.set("chat", next)); } : undefined}
    canStep={{ previous: briefIndex > 0, next: briefIndex >= 0 && briefIndex < boardOrder.length - 1 }}
    onAsk={(value) => askAbout(briefItem ?? itemFromBrief(value))}
    onMonitor={startGoalMonitor}
    onOpenMonitorThread={(threadId) => { closeBrief(); openThread(threadId); }}
    threadRemovals={threadRemovals}
    asking={about.some((entry) => entry.sessionId === briefId)}
    onOpenChat={(projectId) => openPopup(briefId, briefItem?.title ?? "Chat", projectId)}
    onOpenSnapshot={(project) => setSnapshot({ projectId: project.id, projectName: project.name, sessionId: briefId, minimized: false })}
    onOpenTurn={(projectId) => openPopup(briefId, briefItem?.title ?? "Chat", projectId)}
    onOpenFile={openFile}
    onDecide={(actionId, decision) => void decideAction(briefId, actionId, decision)}
    deciding={deciding === briefId}
    note={actionNote[briefId]}
    onStop={briefItem?.turnId ? () => void stopChat(briefItem) : undefined}
    onRemove={briefItem ? (removal) => void removeChats([briefItem], removal) : undefined}
    removing={Boolean(removeRun)}
    workStage={briefItem?.workStage}
    butlerCase={briefItem?.butlerCase ? { stage: butlerCaseStage(briefItem.butlerCase.status),
      onOpen: briefItem.butlerCase.sessionId ? () => openPopup(briefItem.butlerCase!.sessionId!, "Butler check", briefItem.project.id) : undefined } : undefined}
    proposalActions={briefItem?.attention?.kind === "proposal" ? proposalActions(briefId, briefItem.title) : undefined} /></Suspense> : null;

  const projectPicker = visibleProjects.length > 0 && <label className={styles.projectPick}><span className={styles.muted}>Project</span>
    <select value={scopeProject ?? ""} onChange={(event) => selectEngagement(event.target.value)} aria-label="Project">
      {!scopeProject && <option value="" disabled>Choose a project</option>}
      {visibleProjects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
    </select>
  </label>;
  const noProject = <p className={styles.empty}>Create or restore a project to use this.</p>;

  const askAboutCheckIn = (item: ButlerCheckIn) => {
    const where = item.scope === "nebula" ? "the Nebula-wide check" : `the check in ${item.project.name}`;
    setDraft((current) => current || `About ${where} "${item.title}" (${item.status.replace("_", " ")}): `);
    updateParams((next) => { next.delete("pthread"); next.set("tab", "threads"); });
    window.setTimeout(() => composerRef.current?.focus(), 0);
  };
  const openProjectSnapshot = (project: { id: string; name: string }) => setSnapshot({ projectId: project.id, projectName: project.name, minimized: false });
  const workspace = section === "projects" ? <Suspense fallback={loading}><ButlerProjectsList projects={visibleProjects} board={board} onOpenSnapshot={openProjectSnapshot} /></Suspense>
    : section === "checkins" ? <section className={styles.pane} aria-label="Check-ins">
      <div className={styles.paneHead}><h2>Check-ins</h2><span className={styles.muted}>Butler's latest check results</span></div>
      {api ? <Suspense fallback={loading}><ButlerCheckIns api={api} projects={visibleProjects} onOpenChat={openPopup} onAsk={askAboutCheckIn} /></Suspense> : null}
    </section>
    : section === "oversight" ? <section className={styles.pane} aria-label="Oversight">
      <div className={styles.paneHead}><h2>Oversight</h2>{projectPicker}</div>
      {scopeProject ? <ButlerOversight titled key={scopeProject} api={api} projectId={scopeProject} coreState={coreState} onNavigate={(path) => navigate(path)} /> : noProject}
    </section>
    : section === "memory" ? <section className={styles.pane} aria-label="Memory">
      <div className={styles.paneHead}><h2>Memory</h2>{projectPicker}</div>
      {scopeProject ? <ButlerMemory api={api} projectId={scopeProject} coreState={coreState} titled /> : noProject}
    </section>
    : section === "notes" ? <section className={`${styles.pane} ${styles.projectNotes}`} aria-label="Project notes in Butler">
      <div className={styles.paneHead}><h2>Project notes</h2>{projectPicker}</div>
      {api && scopeProject ? <Suspense fallback={loading}><ButlerNotes projectId={scopeProject} compact={compact} /></Suspense> : noProject}
    </section>
    : section === "reports" ? <section className={`${styles.pane} ${styles.projectNotes}`} aria-label="Reports in Butler">
      <div className={styles.paneHead}><h2>Reports</h2>{projectPicker}</div>
      {api && scopeProject ? <Suspense fallback={loading}><ReportWorkspace key={scopeProject} embedded resourceId={openReportId} routeFor={reportRoute} onOpenThread={(sessionId) => { setSection("board"); window.setTimeout(() => openThread(sessionId), 0); }} /></Suspense> : noProject}
    </section>
    : section === "settings" ? <section className={styles.pane} aria-label="Butler settings for this project">
      <div className={styles.paneHead}><h2>Settings</h2>{projectPicker}</div>
      {nativeShell && api && <ShellPushSettings api={api} />}
      {scopeProject ? <div ref={setSettingsHost} className={styles.embedHost} /> : noProject}
      {!bridge && <p className={styles.muted}>Butler's settings are unavailable here.</p>}
    </section>
    : brief ?? boardView;

  const projectThread = projectThreadId ? <section className={styles.conversation} aria-label={`Project thread: ${visibleProjects.find((item) => item.id === projectThreadId)?.name ?? "project"}`}>
    <div className={styles.threadBar}>
      {compact && <button type="button" className={styles.iconButton} aria-label="Back to threads" title="Back to threads" onClick={() => updateParams((next) => next.delete("pthread"))}><ArrowLeft size={16} aria-hidden="true" /></button>}
      {railToggle}
      <h2>{visibleProjects.find((item) => item.id === projectThreadId)?.name ?? "Project"}</h2>
      <span className={styles.muted}>project thread</span>
      {boardToggle}
    </div>
    {engagement?.id === projectThreadId ? <div ref={setChatHost} className={styles.embedHost} /> : loading}
  </section> : null;

  const askAboutFile = (path: string) => { setDraft((current) => current || `About ${path}: `); updateParams((next) => { next.delete("section"); next.delete("file"); next.delete("pthread"); next.set("tab", "threads"); }); window.setTimeout(() => composerRef.current?.focus(), 0); };
  const codeSection = !api || !scopeProject ? noProject
    // The iPhone app reads files on the phone; the editor stays on desktop and the browser.
    : nativeShell ? <Suspense fallback={loading}><ButlerPhoneFiles api={api} projectId={scopeProject} projectPicker={projectPicker} openPath={openFilePath}
      onOpenPath={(path) => updateParams((next) => { if (path) next.set("file", path); else next.delete("file"); })}
      onOpenBrief={openBrief}
      onAskAbout={askAboutFile} /></Suspense>
    : <Suspense fallback={loading}><ButlerCodeSection api={api} projectId={scopeProject} openPath={openFilePath} /></Suspense>;

  // The tabs scroll sideways in a narrow header, so the open section is brought into view.
  const sectionTabsRef = useRef<HTMLElement | null>(null);
  useEffect(() => { sectionTabsRef.current?.querySelector('[aria-current="page"]')?.scrollIntoView?.({ block: "nearest", inline: "nearest" }); }, [section]);
  const sectionTabs = <nav ref={sectionTabsRef} className={styles.sections} aria-label="Butler sections">
    {SECTIONS.map((item) => <button key={item.id} type="button" className={styles.sectionTab} aria-current={section === item.id ? "page" : undefined} onClick={() => setSection(item.id)}>
      {sectionLabel(item)}
      {item.id === "board" && states?.waiting ? <span className={styles.badge} data-state="waiting">{states.waiting}</span> : null}
      {item.id === "checkins" && checkInsNeedingYou ? <span className={styles.badge} data-state="waiting" title="Check-ins from the last 24 hours that need you">{checkInsNeedingYou}</span> : null}
      {item.id === "oversight" && bridge?.attentionCount ? <span className={styles.badge} data-state="failed">{bridge.attentionCount}</span> : null}
    </button>)}
  </nav>;

  const leftColumn = projectThread ?? conversation;
  // The conversation keeps its place beside the rail, so hiding the rail on the first typed character never remounts the focused composer.
  const phoneThreads = projectThread ?? <>{listingThreads ? threadsRail : null}{conversation}</>;

  return <div className={styles.mode} data-compact={compact ? "true" : "false"} data-keyboard={keyboard ? "open" : undefined} style={keyboard ? { top: keyboard.top, bottom: "auto", height: keyboard.height } : undefined} data-selection-recipient="butler">
    <header className={styles.topBar}>
      {compact && states ? <div className={styles.titleStack}>
        <h1>Butler</h1>
        {/* The desktop top bar's goal-chat pulse, under the title at phone width. */}
        <div className={styles.pulseLine} role="group" aria-label="Goal chat status across projects">
          {(["waiting", "working", "failed"] as const).filter((state) => state !== "failed" || states.failed > 0 || stateFilter === "failed").map((state) => <button key={state} type="button" aria-pressed={stateFilter === state} title={stateFilter === state ? "Show every goal chat" : `Show only goal chats ${STATE_FILTER_TEXT[state].some}`}
            onClick={() => { setPhoneStateFilter(stateFilter === state ? undefined : state); setSection("board"); }}>
            <i className={styles.dot} data-state={state} aria-hidden="true" />{states[state]} {state === "waiting" ? "need you" : state}
          </button>)}
        </div>
      </div> : <h1>Butler</h1>}
      {!compact && sectionTabs}
      <span className={styles.spacer} />
      {states && !compact && <div className={styles.pulse} aria-label="Goal chat status across projects">
        <span><i className={styles.dot} data-state="waiting" aria-hidden="true" />{states.waiting} need you</span>
        <span><i className={styles.dot} data-state="working" aria-hidden="true" />{states.working} working</span>
        {states.failed > 0 && <span><i className={styles.dot} data-state="failed" aria-hidden="true" />{states.failed} failed</span>}
      </div>}
      {api && <ButlerNightToggle api={api} compact={compact} className={styles.nightToggle} onError={setNightError} />}
      {!compact && !nativeShell && <Link className={styles.projectsLink} to="/projects" title="Every project's stages and work"><Columns3 size={15} aria-hidden="true" />All projects</Link>}
      {bridge && <button type="button" className={styles.iconButton} aria-label="Start Butler Voice" title="Start Butler Voice" disabled={!bridge.voiceAvailable} onClick={bridge.startVoice}><MicrophoneIcon size={17} /></button>}
      {!nativeShell && <button type="button" className={styles.iconButton} aria-label="Exit Butler mode" title="Exit Butler mode (Esc)" onClick={exit}><X size={17} aria-hidden="true" /></button>}
    </header>
    {nightError && <div className={styles.error} role="alert"><span>{nightError}</span><button type="button" className="button quiet" onClick={() => setNightError(undefined)}>Dismiss</button></div>}
    {/* Butler mode covers the app's own connection banner, so it offers the retry itself. */}
    {coreState === "offline" && <div className={styles.error} role="alert"><span>Core is unavailable. Butler mode reconnects and reads the board again when Core answers.</span><button type="button" className={styles.secondary} onClick={reconnect}>Retry connection</button></div>}
    {compact ? <>
      <div className={styles.phoneBody}>{phoneTab === "threads" ? phoneThreads : section === "code" ? codeSection : workspace}</div>
      {phoneTab === "board" && about.length > 0 && <div className={styles.askBar} role="region" aria-label="Your question to Butler">
        <span className={styles.askBarText}><strong>{about.length} {about.length === 1 ? "goal" : "goals"} in your question</strong><span className={styles.muted}>{askTraySummary(about)}</span></span>
        <button type="button" className={styles.iconButton} aria-label="Clear all goals from the question" title="Clear all" onClick={() => clearTray()}><X size={16} aria-hidden="true" /></button>
        <button type="button" className={styles.primary} onClick={() => { setPhoneTab("threads"); window.setTimeout(() => composerRef.current?.focus(), 0); }}>Ask Butler</button>
      </div>}
      {phoneTab === "board" && !about.length && trayUndo && <p className={`${styles.note} ${styles.askBar}`} role="status">{trayUndo.message} <button type="button" className={styles.link} onClick={undoTray}>Undo</button></p>}
      <div className={styles.tabs} role="tablist" aria-label="Butler mode">
        <button type="button" role="tab" aria-selected={phoneTab === "board" && section === "board"} onClick={() => setSection("board")}><Columns3 size={19} aria-hidden="true" /><span>Board</span>{states?.waiting ? <span className={styles.tabCount} data-state="waiting">{states.waiting}</span> : null}</button>
        <button type="button" role="tab" aria-selected={phoneTab === "board" && section === "checkins"} onClick={() => setSection("checkins")}><ListChecks size={19} aria-hidden="true" /><span>Check-ins</span>{checkInsNeedingYou ? <span className={styles.tabCount} data-state="waiting">{checkInsNeedingYou}</span> : null}</button>
        <button type="button" role="tab" aria-selected={phoneTab === "threads"} onClick={() => setPhoneTab("threads")}><MessageSquare size={19} aria-hidden="true" /><span>Threads</span>{runningThreads ? <span className={styles.tabCount} data-state="working">{runningThreads}</span> : null}</button>
        <button type="button" role="tab" aria-selected={phoneTab === "board" && section === "notes"} onClick={() => setSection("notes")}><NotebookPen size={19} aria-hidden="true" /><span>Notes</span></button>
        <button type="button" role="tab" aria-selected={phoneTab === "board" && (section === "code" || section === "oversight" || section === "memory" || section === "settings" || section === "projects" || section === "reports")} aria-haspopup="dialog" aria-expanded={moreOpen} onClick={() => setMoreOpen(true)} aria-label="More" title="More"><MoreHorizontal size={19} aria-hidden="true" /><span>More</span>{bridge?.attentionCount ? <span className={styles.tabCount} data-state="failed">{bridge.attentionCount}</span> : null}</button>
      </div>
      {moreOpen && <div className={styles.sheetLayer}>
        <button type="button" className={styles.sheetScrim} aria-label="Close" tabIndex={-1} onClick={() => setMoreOpen(false)} />
        <div className={styles.sheet} role="dialog" aria-label="More in Butler">
          {SECTIONS.filter(({ id }) => id !== "board" && id !== "checkins" && id !== "notes").map((item) => <button key={item.id} type="button" className={styles.sheetRow} aria-current={section === item.id ? "page" : undefined} onClick={() => setSection(item.id)}>{sectionLabel(item)}{item.id === "oversight" && bridge?.attentionCount ? <span className={styles.badge} data-state="failed">{bridge.attentionCount}</span> : null}<ChevronRight size={16} aria-hidden="true" /></button>)}
          {!nativeShell && <Link className={styles.sheetRow} to="/projects">All projects<ChevronRight size={16} aria-hidden="true" /></Link>}
          {!nativeShell && <button type="button" className={styles.sheetRow} onClick={exit}>Open full Nebula<ChevronRight size={16} aria-hidden="true" /></button>}
        </div>
      </div>}
    </> : section === "code" ? <div className={styles.codeBody}>{codeSection}</div> : section === "notes" || section === "reports" ? workspace : <div className={styles.body} style={columns.style} data-resizing={columns.dragging ? "true" : undefined} data-rail={railHidden ? "hidden" : undefined} data-board={boardHidden ? "hidden" : undefined}>
      {!railHidden && <>{threadsRail}{columns.railHandle}</>}
      {leftColumn}
      {!boardHidden && <>{columns.middleHandle}{workspace}</>}
    </div>}
    {snapshot && <Suspense fallback={null}><ProjectSnapshotPanel key={`${snapshot.projectId}:${snapshot.sessionId}`} projectId={snapshot.projectId} projectName={snapshot.projectName} sessionId={snapshot.sessionId}
      showStageNotes
      layerClassName={styles.snapshotLayer}
      selectionRecipient="butler"
      minimized={snapshot.minimized}
      onMinimize={() => setSnapshot((current) => current && { ...current, minimized: true })}
      onRestore={() => setSnapshot((current) => current && { ...current, minimized: false })}
      onClose={() => setSnapshot(undefined)}
      onAsk={nativeShell ? () => { const target = snapshot; setSnapshot(undefined); setDraft((current) => current || `About ${target.projectName}: `); updateParams((next) => { next.delete("section"); next.delete("chat"); next.delete("pthread"); next.set("tab", "threads"); }); window.setTimeout(() => composerRef.current?.focus(), 0); } : undefined} /></Suspense>}
    {popup && api && <Suspense fallback={null}><ButlerChatPopup api={api} sessionId={popup.sessionId} title={popup.title}
      live={allItems.some((item) => item.sessionId === popup.sessionId && (item.state === "working" || item.state === "waiting"))}
      onClose={() => setPopup(undefined)}
      openFullLabel={nativeShell ? "Open full chat" : undefined}
      onOpenFull={() => { const target = popup; setPopup(undefined); navigate(chatPath(target.projectId, target.sessionId), { state: { fromButler: true } }); }} /></Suspense>}
  </div>;
}

const URGENCY_LABEL: Record<OperatorActionRequest["urgency"], string> = { blocking: "Blocking", high: "High", normal: "Normal", low: "Low" };

/** Things only the operator can do, at the top of the board until done, cancelled or closed by their auto-check. */
function OperatorActionsPanel({ requests, busy, error, onResolve }: { requests: OperatorActionRequest[]; busy: ReadonlySet<string>; error: string; onResolve: (request: OperatorActionRequest, outcome: OperatorActionOutcome) => void }) {
  return <section className={styles.operatorActions} aria-label="Needs you">
    <h2 className={styles.operatorActionsHead}>Needs you <span className={styles.muted}>{requests.length.toLocaleString()} {requests.length === 1 ? "request" : "requests"}</span></h2>
    {error && <div className={styles.error} role="alert">{error}</div>}
    <ul className={styles.operatorActionList}>{requests.map((request) => <li key={request.id} className={styles.operatorAction} data-urgency={request.urgency}>
      <div className={styles.operatorActionTitle}>
        <span className={styles.operatorUrgency} data-urgency={request.urgency}>{URGENCY_LABEL[request.urgency]}</span>
        <strong>{request.typed ? request.actionLabel : request.title}</strong>
        {request.deviceOrHost && <span className={styles.operatorDevice}>{request.deviceOrHost}</span>}
      </div>
      <p className={styles.cardNote}>{request.reason}</p>
      <div className={styles.operatorActionMeta}>
        <span>{request.project.name || "Untitled project"}</span>
        {request.goal && <Link to={chatPath(request.project.id, request.goal.sessionId)}>{request.goal.title || "Goal chat"}{request.goal.status ? ` · ${request.goal.status}` : ""}</Link>}
        <span data-check={request.lastCheck?.passed === true ? "passes" : undefined}>{operatorActionCheckLabel(request)}</span>
        <Timestamp value={request.createdAt} prefix="Asked " />
      </div>
      {request.approval ? <div className={styles.operatorActionButtons}>
        <button type="button" className={styles.primary} disabled={busy.has(request.id)} aria-label={`Approve: ${request.title}`} onClick={() => onResolve(request, "approved")}>{busy.has(request.id) ? "Saving…" : "Approve"}</button>
        <button type="button" className={styles.secondary} disabled={busy.has(request.id)} aria-label={`Deny: ${request.title}`} onClick={() => onResolve(request, "denied")}>Deny</button>
        <button type="button" className={styles.link} disabled={busy.has(request.id)} aria-label={`Cancel request: ${request.title}`} onClick={() => onResolve(request, "cancelled")}>Cancel request</button>
      </div> : <div className={styles.operatorActionButtons}>
        <button type="button" className={styles.primary} disabled={busy.has(request.id)} aria-label={`Mark done: ${request.title}`} onClick={() => onResolve(request, "done")}>{busy.has(request.id) ? "Saving…" : "Done"}</button>
        <button type="button" className={styles.secondary} disabled={busy.has(request.id)} aria-label={`Cancel request: ${request.title}`} onClick={() => onResolve(request, "cancelled")}>Cancel</button>
      </div>}
    </li>)}</ul>
  </section>;
}

/**
 * The runtime a card names: the model the chat's newest turn ran on (so a held
 * or idle chat shows what it last used), then the configured model when the
 * next turn will run on another one. The model leads the line so a narrow card
 * cuts the project name, not the model.
 */
export function cardRuntime(item: ButlerBoardItem, profileName: (kind: "provider" | "harness", id?: string) => string | undefined = () => undefined): { kind: "provider" | "harness"; label?: string; title?: string } {
  const last = item.lastTurn;
  const kind = last?.backend ?? item.backend;
  const model = last?.model ?? item.model;
  if (!model) return { kind };
  // A turn records its provider profile but not its harness profile.
  const profile = kind === "provider"
    ? profileName("provider", last ? last.providerProfileId : item.providerProfileId)
    : item.backend === "harness" ? profileName("harness", item.harnessProfileId) : undefined;
  const moved = last && item.model && (last.backend !== item.backend || item.model !== last.model)
    ? item.model === last.model ? (item.backend === "harness" ? "Harness" : "Provider") : item.model
    : undefined;
  const ran = [kind === "harness" ? "Harness" : "Provider", profile, model].filter(Boolean).join(" · ");
  return {
    kind,
    label: moved ? `${model} → ${moved}` : model,
    title: `${last ? "Last turn ran on" : "Runs on"} ${ran}${moved ? `; the next turn runs on ${moved}` : ""}`,
  };
}

/** A goal can be pinned to its runtime while it is open; Core refuses subagents and closed goals. */
function canPinRuntime(item: ButlerBoardItem): boolean {
  return Boolean(item.goal) && !item.isSubagent && !item.proposedBy && item.goal?.status !== "completed" && item.goal?.status !== "cancelled";
}

function BoardCard({ item, clock, expanded, approval, deciding, note, onToggle, onDecide, onStop, onAsk, asking, onOpen, showProject, selectable, selected, selectDisabled, onSelect, onRelease, onPriority, onPin, releaseDisabled, profileName, api }: {
  item: ButlerBoardItem;
  /** Reads the goal's full record for the hover details; none while Core is unpaired. */
  api?: Pick<ApiClient, "getChatGoal">;
  /** The provider or harness profile's name, for the runtime tooltip. */
  profileName: (kind: "provider" | "harness", id?: string) => string | undefined;
  clock: number;
  expanded: boolean;
  approval?: { id: string; value?: Approval; error?: string };
  deciding: boolean;
  note?: string;
  onToggle: () => void;
  onDecide: (decision: "approve" | "reject") => void;
  onStop: () => void;
  onAsk: () => void;
  /** The goal is in the operator's unsent question to Butler. */
  asking: boolean;
  onOpen: () => void;
  showProject: boolean;
  selectable: boolean;
  selected: boolean;
  selectDisabled: boolean;
  onSelect: () => void;
  onRelease: () => void;
  onPriority: (high: boolean) => void;
  onPin: (pinned: boolean) => void;
  releaseDisabled: boolean;
}) {
  const elapsed = boardElapsed(item.section !== "active" || item.state === "idle" || item.state === "failed" ? item.updatedAt : item.turnStartedAt ?? item.updatedAt, clock);
  const ran = cardRuntime(item, profileName);
  const runtime = [ran.label, showProject ? item.project.name : undefined, item.isSubagent ? "Subagent" : undefined, item.proposedBy ? "Proposed by Butler" : item.startedBy ? "Started by Butler" : undefined].filter(Boolean).join(" · ");
  const goalStep = item.goal?.activePlanIndex !== undefined && item.goal.activePlanIndex < item.goal.planLength ? ` ${item.goal.activePlanIndex + 1}/${item.goal.planLength}` : "";
  const goal = item.goal ? `Goal${goalStep} · ${item.goal.status}` : undefined;
  const pendingApproval = item.attention?.kind === "approval" && approval?.id === item.attention.actionId ? approval : undefined;
  // The section's name is in the label too: the dot's colour and shape are not the only cue.
  const high = item.priority === "high";
  const held = Boolean(item.hold);
  const butlerStage = item.butlerCase ? butlerCaseStage(item.butlerCase.status) : undefined;
  const refusal = item.goal?.modelRefusal;
  // Hover or keyboard focus shows the goal's plan, criteria and budgets beside the card.
  const peek = useGoalPeek(Boolean(api && item.goal) && !expanded);
  return <article className={styles.card} data-section={held ? "held" : item.section} data-state={item.state} data-expanded={expanded ? "true" : "false"} data-selected={selected ? "true" : undefined} data-priority={high ? "high" : undefined} aria-label={`${item.title}: ${held ? "Held" : boardStatusLabel(item)}, ${held ? "Held" : SECTION_LABEL[item.section]}${high ? ", high priority" : ""}${item.workStage ? `, ${chatStageName(item.workStage)}` : ""}${butlerStage ? `, Butler ${butlerStage.label.toLowerCase()}` : ""}${asking ? ", in your question to Butler" : ""}`}>
    <div className={styles.cardRow}>
    {selectable && <label className={styles.cardSelect} title={selected ? "Deselect" : "Select"}>
      <input type="checkbox" checked={selected} disabled={selectDisabled} onChange={onSelect} aria-label={`Select ${item.title}`} />
    </label>}
    <button type="button" className={styles.cardSummary} aria-expanded={expanded} onClick={onToggle} {...peek.anchorProps}>
      <span className={styles.cardHead}>
        <span className={styles.cardTitle}>{item.title}</span>
        {asking && <span className={styles.askingTag}><Check size={11} aria-hidden="true" />In question</span>}
        <i className={styles.sectionDot} data-section={held ? "held" : item.section} data-goal={item.goal?.status} aria-hidden="true" />
        {elapsed && <span className={styles.muted}>{elapsed}</span>}
      </span>
      {item.now && <span className={styles.cardNow} data-state={item.state}>{item.now}</span>}
      {refusal && <span className={styles.refusalBadge} data-paused={refusal.paused ? "true" : undefined} title={refusal.reason ?? "Model refusals recorded on this goal"}>{refusal.paused ? "Model refusal" : "Model refusals"} · {refusal.count}</span>}
      {(item.workStage || butlerStage) && <span className={styles.cardStage}>
        {item.workStage && <WorkStageLabel stage={item.workStage} />}
        {butlerStage && <ButlerStageLabel stage={butlerStage} />}
      </span>}
      <span className={styles.cardFooter}>
        <span className={styles.cardMeta} title={ran.title}><span className={styles.kindChip}>{ran.kind === "harness" ? "Harness" : "Provider"}</span>{runtime}</span>
        {goal && !expanded && <span className={styles.cardMeta}>{goal}</span>}
      </span>
      {held && item.hold && <span className={styles.cardMeta}>On hold · {item.hold.reason}</span>}
      {note && !expanded && <span className={styles.cardNote} role="status" data-failed={note.startsWith("Not resumed") || note.startsWith("Not switched") ? "true" : undefined}>{note}</span>}
    </button>
    {held && <button type="button" className={styles.iconButton} disabled={releaseDisabled} aria-label={`Release ${item.title}`} title="Release" onClick={onRelease}><Play size={14} aria-hidden="true" /></button>}
    {canPinRuntime(item) && <button type="button" className={styles.iconButton} data-pinned={item.runtimePin ? "true" : undefined} aria-pressed={Boolean(item.runtimePin)} aria-label={`Pin runtime: ${item.title}`} title={item.runtimePin ? `Pinned to ${ran.label} by ${item.runtimePin === "butler" ? "Butler" : "you"}. Butler's quota moves, routing and failover leave it here. Click to unpin.` : `Pin to ${ran.label}: Butler's quota moves, routing and failover won't change its model or effort`} onClick={() => onPin(!item.runtimePin)}><LockKeyhole size={14} aria-hidden="true" /></button>}
    <button type="button" className={styles.iconButton} data-priority={high ? "high" : undefined} aria-pressed={high} aria-label={`High priority: ${item.title}`} title={high ? "Clear high priority" : "High priority: taken first, and Butler's check-ins cover only high-priority goals"} onClick={() => onPriority(!high)}>{high ? <ChevronUp size={14} aria-hidden="true" data-icon="high" /> : <ArrowUp size={14} aria-hidden="true" data-icon="raise" />}</button>
    </div>
    {peek.open && api && <GoalPeekPanel api={api} item={item} clock={clock} panel={peek.panelProps} />}
    {expanded && <div className={styles.cardDetail}>
      <p className={styles.cardMeta}><Timestamp value={item.updatedAt} prefix="Updated " /></p>
      {item.goal && <p className={styles.cardMeta}>{goal} · {item.goal.objective}</p>}
      {item.attention?.kind === "approval" && <div className={styles.approval}>
        <strong>Approval needed</strong>
        {pendingApproval?.error && <span className={styles.errorText}>{pendingApproval.error}</span>}
        {pendingApproval?.value ? <pre className={styles.command}>{approvalDetail(pendingApproval.value)}</pre> : !pendingApproval?.error && <span className={styles.muted}>Reading the request…</span>}
        {pendingApproval?.value && <span className={styles.muted}>{pendingApproval.value.policy_rationale}</span>}
        <div className={styles.actions}>
          <button type="button" className={styles.primary} disabled={deciding || !pendingApproval?.value} onClick={() => onDecide("approve")}>Approve</button>
          <button type="button" className={styles.secondary} disabled={deciding || !pendingApproval?.value} onClick={() => onDecide("reject")}>Deny</button>
        </div>
      </div>}
      {item.attention && item.attention.kind !== "approval" && <p className={styles.note}>{item.attention.kind === "question" ? "The chat asked a question. Open it to answer." : "Open the chat to retry or stop the interrupted response."}</p>}
      {note && <p className={styles.note} role="status">{note}</p>}
      <div className={styles.actions}>
        <button type="button" className={styles.secondary} onClick={onOpen}>Open chat <ExternalLink size={13} aria-hidden="true" /></button>
        <AskButlerButton asking={asking} onClick={onAsk} />
        {item.state === "working" && item.turnId && <button type="button" className={styles.secondary} onClick={onStop}>Stop</button>}
      </div>
    </div>}
  </article>;
}

/** A goal chat Butler proposed (Start / Edit / Cancel) or started on its own authority. */
function ProposalCard({ proposal, note, actions, onOpenBrief }: { proposal: GoalChatProposal; note?: string; actions: React.ReactNode; onOpenBrief: () => void }) {
  const runtime = [proposal.runtime?.model, proposal.runtime?.reasoningEffort ? `${proposal.runtime.reasoningEffort} effort` : undefined].filter(Boolean).join(" · ");
  const limits = proposal.limits ? [proposal.limits.timeBudgetSeconds ? `${Math.round(proposal.limits.timeBudgetSeconds / 60)} min` : undefined, proposal.limits.tokenBudget ? `${proposal.limits.tokenBudget.toLocaleString()} tokens` : undefined, proposal.limits.stepBudget ? `${proposal.limits.stepBudget} steps` : undefined, proposal.limits.allowSubagents ? `up to ${proposal.limits.maxActiveSubagents ?? "unlimited"} subagents` : undefined].filter(Boolean).join(" · ") : "";
  const rows: Array<[string, string]> = [
    ["Goal", proposal.objective],
    ["Done when", proposal.completionCriteria.join("; ")],
    ["Runtime", runtime],
    ["Tools", proposal.tools.join(" · ")],
    ["Limits", limits],
    ["Reports to", proposal.reportsTo?.title ?? ""],
  ];
  return <article className={styles.proposal} data-kind={proposal.kind} aria-label={`${proposal.kind === "goal_chat_started" ? "Started" : "Proposed"} goal chat: ${proposal.title}`}>
    <header><i className={styles.dot} data-state={proposal.kind === "goal_chat_started" ? "working" : "waiting"} aria-hidden="true" /><strong>{proposal.title}</strong><span className={styles.muted}>{proposal.kind === "goal_chat_started" ? "Started by Butler" : "Proposed"}</span></header>
    <dl>{rows.filter(([, value]) => value).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    {proposal.startError && <p className={styles.errorText}>{proposal.startError}</p>}
    {note && <p className={styles.note} role="status">{note}</p>}
    <div className={styles.actions}>{actions}<button type="button" className={styles.link} onClick={onOpenBrief}>Open brief</button></div>
  </article>;
}

/** Adds the goal to the operator's question to Butler; pressed again, takes it out. */
function AskButlerButton({ asking, onClick }: { asking: boolean; onClick: () => void }) {
  return <button type="button" className={styles.secondary} data-asking={asking ? "true" : undefined} title={asking ? "Remove from your question to Butler" : "Add to your question to Butler"} onClick={onClick}>
    {asking ? <><Check size={13} aria-hidden="true" /> Added to question</> : "Ask Butler about this"}
  </button>;
}

/** A sent question: the goals it was about as chips (each opens its brief), then the operator's words. */
function ButlerQuestion({ content, onOpenGoal, editing }: { content: string; onOpenGoal: (sessionId: string) => void; editing: boolean }) {
  const parsed = parseButlerQuestion(content);
  const { excerpts, prompt } = parseButlerExcerpts(parsed.prompt);
  if (!parsed.goals.length && !excerpts.length) return editing ? null : <>{content}</>;
  return <>
    {parsed.goals.length > 0 && <ButlerQuestionGoals goals={parsed.goals} onOpenGoal={onOpenGoal} />}
    {!editing && excerpts.map((item, index) => <div key={index} className={styles.sentExcerpt}>
      <q className={styles.excerptQuote}>{excerptPreview(item.text)}</q>
      {item.note && <span className={styles.excerptNote}>{item.note}</span>}
      <span className={styles.muted}>{item.label}{item.truncated ? " · shortened" : ""}</span>
    </div>)}
    {!editing && prompt}
  </>;
}

/** Where an excerpt came from, as its card names it. */
function excerptSource(thread: ButlerThread): string {
  const kind = thread.sideOf ? "Side chat" : "Butler thread";
  return (thread.title === kind ? kind : `${kind}: ${thread.title}`).slice(0, 500);
}

/** The start of an excerpt, short enough for a card. */
function excerptPreview(text: string): string {
  const line = text.replace(/\s+/g, " ").trim();
  return line.length > 220 ? `${line.slice(0, 219).trimEnd()}…` : line;
}
