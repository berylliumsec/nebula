import { sameJson, startVisiblePoll, type PollOutcome, type VisiblePoll } from "../api/visiblePoll";
import { withFreshSessionRevision } from "../api/sessionRevision";
import { HookOutcomes } from "../components/HookOutcomes";
import { isProjectRuntimeUnavailable, readWhenProjectReady } from "../api/projectRuntime";
import { useProjectRuntimeRecovery } from "../hooks/useProjectRuntime";
import { waitingQueueItems } from "../components/QueuedMessages";
import { useProjectHold } from "../hooks/useProjectHold";
import { chatHoldFor, type ChatHold } from "../api/projectHold";
import { modelCatalogSummary, modelOptionLabel } from "../api/modelCatalog";
import { rememberToolSharing, sharesToolResultsAlways, type ToolSharingRuntime } from "../api/toolSharingConsent";
import { HarnessReasoningDetails } from "../components/HarnessReasoningDetails";
import { IconAction } from "../components/IconAction";
import { ManagedAssistantBrowser } from "../components/ManagedAssistantBrowser";
import { BrowserAssistantPanel, BROWSER_ASSISTANT_SHEET_QUERY } from "../components/BrowserAssistantPanel";
import { NebulaAssistantLauncherButton } from "../components/NebulaAssistantLauncher";
import { useResizableSidePanel } from "../components/useResizableSidePanel";
import { useResizableSplitPane } from "../components/useResizableSplitPane";
import "../browser-assistant.css";
import "../electron-browser.css";
import "../side-chat.css";
import { useChatComposerAnchor } from "./useChatComposerAnchor";
import { ChatTurnDetails } from "../components/ChatTurnDetails";
import { WorkingContextPanel, contextUsePercent } from "../components/WorkingContextPanel";
import { ChatStudioRail } from "../components/ChatStudioRail";
import { QuietLensHorizontalContour } from "../components/QuietLensHorizontalContour";
import { ResolvedApprovalNotice } from "../components/ResolvedApprovalNotice";
import { isPendingRequest, pendingApprovalId, useSessionState } from "./useSessionState";
import { RefreshCw } from "lucide-react";
import { ChatEvidence } from "../components/ChatEvidence";
import { useChatImageDrafts } from "./useChatImageDrafts";
import type { SelectionActionDraft } from "../components/selection";
import { forgetUnsettledSends, historyHasSend, newestSequence, rememberUnsettledSend, sendWasRefused, unconfirmedSendMessage, unsettledSends, withoutUnsentText, withUnsentText, type UnsentMessage } from "./unsettledSends";
import { useChatQueue, type QueueItem } from "./useChatQueue";
import { newEditorBufferId, useAdoptWorkbenchEditorSession } from "../state/WorkbenchEditorContext";
import { readStorage, writeStorage } from "../state/browserStorage";
import { adoptNotePanelState } from "../components/NotesPanel";
import { ChatQueuePanel } from "../components/ChatQueuePanel";
import { isSendNowShortcut, queuedDraftPlaceholder, sendNowShortcutLabel } from "../components/composerShortcuts";
import { useComposerHistory } from "../components/composerHistory";
import { StorageChatActions } from "../components/StorageActions";
import { estimateTokensFromBytes, ProviderGoalPanel, utf8Length, type ProviderGoalDraft } from "../components/ProviderGoalPanel";
import { ProviderGoalChildren } from "../components/ProviderGoalChildren";
import { SearchableModelPicker, type ModelPickerOption } from "../components/SearchableModelPicker";
import { isGuideLayerTarget, useGuideAction } from "../guides/guideActions";
import { ShowMeHow } from "../guides/ShowMeHow";
import { ChatWorkspaceDrawer } from "../components/ChatWorkspaceDrawer";
import { ChatAttachments } from "../components/ChatAttachments";
import { AuthenticatedChatImage } from "../components/AuthenticatedChatImage";
import { EnvironmentTargetPicker, environmentIdsForTarget, type EnvironmentTarget } from "../components/EnvironmentTargetPicker";
import { sshApprovalTarget, type SshApprovalTarget } from "../sshTools";
import { ChatResults } from "../components/ChatResults";
import { ProjectSnapshotPanel } from "../components/structured-result";
import { ChatSubagentAttention, ChatSubagentPane, ChatSubagentPostedResult, ChatSubagentRail, ChatSubagentResultCard, HarnessSubagentSettings, useChatSubagents } from "../components/chat-subagents";
import { useChatNavigation } from "./useChatNavigation";
import { CHAT_HISTORY_PAGE_SIZE, isMissingWorkbenchChat, readRecentChatHistory, type WorkbenchEntryRead } from "../api/workbenchEntry";
import { hasRecentPendingTitle, mergeRecentListedSessions, reconcileListedSessions } from "./chatSessionList";
import { nextSideChatNumber, sideChatForConversation, sideChatsForConversation, sideChatTabLabel } from "./sideChatSelection";
import { appendSideToolTab, clearSideToolTabs, removeSideToolTab, sideToolLabel, sideToolTabs, type SideToolKind, type SideToolTab } from "./sidePanelTabs";
import { SideToolSurface } from "./SideToolSurface";
import { providerTurnFollowAction, transcriptShowsTurn } from "./providerTurnFollow";
import { activityMarker, groupSidebarConversations, sidebarActivity } from "./conversationSidebar";
import { butlerConversationStage, isButlerCaseChat, isProjectButlerChat } from "../butlerStage";
import { ButlerStageLabel } from "../components/ButlerStageLabel";
import { WorkStageLabel } from "../components/WorkStageLabel";
import { ChildProjectConversations } from "./ChildProjectConversations";
import { applyChatBulkAction, conversationMatchesSearch, type ChatBulkAction } from "./chatBulkActions";
import { subagentRequestFields } from "./chatSubagentChoice";
import { groupSubagentTranscriptMessages } from "./subagentTranscriptGroups";
import { declinedToolSharingMessage, notSentMessage, providerTurnToolFamilies, runWithToolResultConsent, textOnlyToolSharingMessage, ToolResultSharingDeclinedError, type ToolResultFamily } from "./chatToolResultConsent";
import { ChatSearchPanel } from "../components/ChatSearchPanel";
import { CallbackWaitingStatus } from "../components/CallbackWaitingStatus";
import { AssistantApprovalDetails } from "../components/AssistantApprovalDetails";
import { AssistantSetupLinks } from "../components/AssistantSetupLinks";
import { isNebulaShell, useCompactLayout } from "../hooks/useCompactLayout";
import { MobileAttentionInbox } from "../components/MobileAttentionInbox";
import { MobileMorePanel } from "../components/MobileMorePanel";
import { MobileDrawerFooter, MobileDrawerProject } from "../components/MobileDrawerChrome";
import { MobileApprovals } from "../components/MobileApprovals";
import { lazy, memo, startTransition, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState, type ChangeEvent, type ClipboardEvent as ReactClipboardEvent, type CSSProperties, type DragEvent as ReactDragEvent, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import {useComposerAutosize} from "./useComposerAutosize";
import { createPortal } from "react-dom";
import { defaultRangeExtractor, useVirtualizer } from "@tanstack/react-virtual";
import {
  Activity,
  Archive,
  ArchiveRestore,
  Bot,
  Bookmark,
  Boxes,
  Braces,
  Check,
  ChevronUp,
  Pause,
  Play,
  ChevronLeft,
  ChevronDown,
  Copy,
  Download,
  FileClock,
  Files,
  Flag,
  FolderOpen,
  Globe2,
  Gauge,
  GitFork,
  History,
  LoaderCircle,
  LayoutGrid,
  LayoutDashboard,
  ListTodo,
  ListChecks,
  Maximize2,
  MessageSquare,
  MessageSquarePlus,
  MessageSquareQuote,
  Minimize2,
  MoreHorizontal,
  NotebookPen,
  PanelLeft,
  PanelLeftClose,
  PanelRight,
  Pencil,
  Plus,
  Search,
  Send,
  Settings2,
  Sparkles,
  ShieldCheck,
  Square,
  SquarePen,
  SquareTerminal,
  Trash2,
  X,
  ArrowLeft,
} from "lucide-react";
import { routeGoalRuntime } from "../api/butlerGoalModels";
import { ApiError, type ApiClient } from "../api/client";
import { RequestNotSentError } from "../api/durableRequests";
import { ChatPreviewCache } from "./chatPreviewCache";
import { chatImageKey, chatImagePalette, chatImageWidth, ChatImagePreviewCache, renderChatImagePreview, type ChatImagePreview } from "./chatImagePreview";
import { groupByAssistantId } from "./chatRenderGroups";
import { startHarnessActivityPolling } from "./harnessActivityPolling";
import { Link, useLocation, useNavigate, useParams, useSearchParams, type NavigateOptions } from "react-router-dom";
import { shellButlerPath } from "../components/shellPaths";
import { projectSurface } from "../resourceRoutes";
import { providerModelVerification } from "../api/providerCapabilities";
import { defaultModelRuntime, providerDefaultModel } from "../api/runtimeDefaults";
import { isElectronRuntime } from "../api/runtime";
import { ElectronBrowser } from "../components/ElectronBrowser";
import { SecurityDashboard } from "../components/SecurityDashboard";
import { emptyAssistantDefaults, preferredAssistantRuntime } from "../api/assistantDefaults";
import { rebaseAssistantSelections } from "./rebaseAssistantSelections";
import {
  prepareProviderCredential,
  runWithProviderCredentialRecovery,
} from "./providerCredentialRecovery";
import type {
  ChatCompletionRequest,
  ChatAssistantConfig,
  AssistantDefaults,
  ChatGoal,
  ChatTaskPlan,
  ChatPlanDirective,
  ChatSessionActivity,
  ChatSubagentView,
  ChatSessionSummary,
  ChatStreamEvent,
  ChatTurn,
  ChatWaitKind,
  ContextStatus,
  ExecutionCapabilities,
  ExecutionLanguage,
  EngagementScopePolicy,
  HarnessActivityEvent,
  HarnessInteraction,
  HarnessSessionActivity,
  HarnessSessionSummary,
  ExternalHarnessSessionSummary,
  HarnessSkillSummary,
  McpServerProfile,
  NativeHookDescriptor,
  NativeHookExecution,
  PersistedChatMessage,
  ToolArtifactReference,
  ToolOutputReadResult,
  ToolOutputSearchResult,
  ReasoningEffort,
  SubagentEffort,
} from "../api/types";
import { REASONING_EFFORTS } from "../api/types";
import { loadProjectMcpServers } from "../mcpTools";
import { AssistantMarkdown, type FencedRunCandidate } from "../components/AssistantMarkdown";
import { ToolSuggestionChip } from "../components/ToolSuggestionChip";
import { McpServerChoices } from "../components/McpServerChoices";
import { HostCommandStatus, mayBeHostCommand } from "../components/HostCommandStatus";
import {
  delegatedWaitSummary,
  nativeLedgerEntries,
  type ActivityLedgerEntry,
  type NativeActivitySource,
} from "../components/activityLedgerModel";
import { parseExactFences, sha256 } from "../components/assistantCode";
import { ExecutionHistory } from "../components/ExecutionHistory";
import { ExecutionReviewDialog } from "../components/ExecutionReviewDialog";
import { NotesPanel } from "../components/NotesPanel";
import { PageHeader, PageHeaderAction } from "../components/PageHeader";
import { usePostToolFollowUp } from "../components/PostToolAssistant";
import { TerminalCommandHistoryPanel } from "../components/TerminalCommandHistoryPanel";
import { ModalSurface, useConfirmation } from "../components/DialogSystem";
import { copySelectionText, createHashedSelectionAttachment } from "../components/selection";
import { WorkspacePanel } from "../components/WorkspacePanel";
import { HarnessSkillAutocomplete, findHarnessSkillToken, type HarnessSkillTokenRange } from "../components/HarnessSkillAutocomplete";
import { WorkBlock, type WorkBlockPhase } from "../components/WorkBlock";
import {
  harnessPlan,
  harnessWorkEntries,
  parseWorkSteps,
  providerWorkEntriesFlat,
  providerWorkEntriesFromSteps,
  providerWorkEntriesLive,
  type LiveWorkSegment,
  type WorkEntry,
} from "../components/workTimeline";
import { HarnessCommandHints, claudeHarnessCommands, isHarnessCommand } from "../components/HarnessCommandHints";
import { HarnessStatusRail } from "../components/HarnessStatusRail";
import { WorkbenchBrowser } from "../components/WorkbenchBrowser";
import { LoadingSurface, TabBar, Toolbar } from "../components/SurfacePrimitives";
import { useWorkbenchDrafts } from "../state/WorkbenchDraftContext";
import { useWorkspace } from "../state/WorkspaceContext";
import { useChrome } from "../state/ChromeContext";
import { settingCatalogEntry } from "../settingsCatalog";
import { WebSearchResults } from "../components/WebSearchResults";
import { AgentsPage } from "./AgentsPage";
import { appendSearchPage, readContinuation } from "./artifactPaging";
import {
  harnessCostLabel,
  isTimelineActivity,
  isSameHarnessSessionActivity,
  reduceHarnessActivity,
  shouldShowActivityItem,
  subagentStoppable,
  type HarnessActivityItem,
} from "./harnessActivity";
import { beginGuardedStream, detachChatStream, harnessActivityOwnsStream } from "./chatStreamLifecycle";
import { elapsedDetail, elapsedSince, formatLiveElapsed, formatTurnElapsed } from "./turnElapsed";
import { TurnTimingBreakdown } from "../components/TurnTimingBreakdown";
import {
  cancelActiveAssistantMessage,
  cancelStreamingAssistantMessage,
  reconcileAuthoritativeMessages,
  reconcileCompletedAssistantMessage,
  recoverHarnessHistory,
  savedAssistantState,
  withoutTurnOutcome,
  type ReconciledConversationMessage,
} from "./chatMessageReconciliation";
import { splitSavedProgress } from "./chatProgressContent";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { readConversationPanelOpen, writeConversationPanelOpen } from "./workbenchPreferences";
import { ChatDraftStore, chatDraftStorageKey, chatStorageForScope, draftFollowsKeyChange, type ChatDraftIdentity } from "./chatDraftStorage";
import {
  chatFollowUpStorageKey,
  bindsUnattachedFollowUps,
  maxChatFollowUps,
  clearChatFollowUps,
  readChatFollowUps,
  writeChatFollowUps,
  type ChatFollowUp,
} from "./chatFollowUpStorage";
import { chatTranscriptFilename, formatChatTranscript } from "./chatTranscriptExport";

import { currentAgentTurnIndex, followsChatBottom, type ChatScrollGeometry } from "./chatScrollPosition";

function streamErrorNotice(error: unknown, fallback: string): unknown {
  // Keep the Core error code until the durable turn state settles. Converting
  // it to text here makes a recoverable worker stream look like a failed turn.
  if (error instanceof ApiError && error.code === "chat_stream_failed") return error;
  return error instanceof Error ? error.message : fallback;
}

const CHAT_TERMINAL_OPEN_KEY = "nebula.chat-terminal.open";
type ChatSide = "code" | "browser" | "notes" | "notebook";
const chatSideStorageKey = (id: string) => `nebula.chat-side:${id}`;
const chatCompanionModeKey = (id: string) => `nebula.chat-companion-expanded:${id}`;
function storedCompanionExpanded(id: string): boolean {
  if (!id) return false;
  try { return localStorage.getItem(chatCompanionModeKey(id)) === "true"; }
  catch { /* diagnostic-expected: device-local panel preferences may be unavailable. */ return false; }
}
function rememberCompanionExpanded(id: string, expanded: boolean) {
  if (!id) return;
  try { localStorage.setItem(chatCompanionModeKey(id), String(expanded)); }
  catch { /* diagnostic-expected: device-local panel preferences may be unavailable. */ }
}
function storedChatSide(id: string): ChatSide | undefined {
  if (!id) return undefined;
  try {
    const value = localStorage.getItem(chatSideStorageKey(id));
    return value === "code" || value === "browser" || value === "notes" || value === "notebook" ? value : undefined;
  } catch { /* diagnostic-expected: device-local panel preferences may be unavailable. */ return undefined; }
}
function rememberChatSide(id: string, side?: ChatSide) {
  if (!id) return;
  try {
    if (side) localStorage.setItem(chatSideStorageKey(id), side);
    else localStorage.removeItem(chatSideStorageKey(id));
  } catch { /* diagnostic-expected: device-local panel preferences may be unavailable. */ }
}
type SessionView = "chat" | "code" | "terminal" | "browser" | "missions" | "activity" | "workspace" | "notes" | "notebook";
const sessionViews = new Set<string>(["chat", "code", "terminal", "browser", "missions", "activity", "workspace", "notes", "notebook"] satisfies SessionView[]);
const screenFitViews = new Set<SessionView>(["terminal", "code", "workspace", "browser", "notes", "notebook"]);
const focusedWorkbenchViews = new Set<SessionView>(["chat", "code", "browser", "workspace", "notebook", "terminal", "notes", "missions", "activity"]);

type AssistantSettingsPatch = {
  [Key in keyof ChatAssistantConfig]?: ChatAssistantConfig[Key] | null;
} & {harnessSessionId?: string};

interface AssistantSettingsDraft {
  owner: string;
  revision?: number;
  baseline: Parameters<typeof rebaseAssistantSelections>[0];
  settings: AssistantSettingsPatch;
}

function assistantSettingsDefaults(patch: AssistantSettingsPatch, backend: "provider" | "harness"): Partial<AssistantDefaults> {
  const {
    profileId, model, reasoningEffort, harnessReasoningEffort, harnessServiceTier, harnessMode,
    mcpServerIds, mcpContextMode, hookIds, allowSubagents,
    subagentProviderId, subagentHarnessProfileId, subagentModel, maxActiveSubagents, subagentReasoningEffort,
  } = patch;
  const defaults = {
    backend: patch.backend ?? undefined,
    providerId: backend === "provider" ? profileId : undefined,
    harnessId: backend === "harness" ? profileId : undefined,
    model, reasoningEffort, harnessReasoningEffort, harnessServiceTier, harnessMode,
    mcpServerIds: mcpServerIds ?? undefined, mcpContextMode: mcpContextMode ?? undefined,
    hookIds: hookIds ?? undefined, allowSubagents: allowSubagents ?? undefined,
    subagentProviderId, subagentHarnessId: subagentHarnessProfileId, subagentModel, maxActiveSubagents, subagentReasoningEffort,
  };
  return Object.fromEntries(Object.entries(defaults).filter(([, value]) => value !== undefined));
}

function sessionViewFromParam(value: string | null): SessionView | undefined {
  const view = value === "executions" ? "activity" : value === "files" ? "workspace" : value;
  return view && sessionViews.has(view) ? view as SessionView : undefined;
}

// BrowserRouter commits locations inside a transition, so `useSearchParams()`
// can trail the address bar while urgent updates render. History updates the
// address bar synchronously, so writes compose from it instead of a snapshot.
function latestSearchParams(): URLSearchParams {
  return new URLSearchParams(window.location.search);
}

function conversationActionsPosition(bounds: Pick<DOMRect, "top" | "bottom" | "right">, expectedHeight: number) {
  const viewport = window.visualViewport;
  const top = viewport?.offsetTop ?? 0;
  const left = viewport?.offsetLeft ?? 0;
  const width = viewport?.width ?? window.innerWidth;
  const height = viewport?.height ?? window.innerHeight;
  const above = Math.max(0, bounds.top - top - 13);
  const below = Math.max(0, top + height - bounds.bottom - 13);
  const openAbove = below < expectedHeight && above > below;
  return {
    left: Math.max(left + 8, Math.min(bounds.right - 228, left + width - 236)),
    top: openAbove ? bounds.top - 5 : bounds.bottom + 5,
    openAbove,
    maxHeight: Math.min(430, openAbove ? above : below),
  };
}
const readableContextStatuses = new Set<ContextStatus["status"]>(["not_needed", "ready", "stale", "failed", "runtime_managed"]);

function isReadableContextStatus(value: ContextStatus, expectedOwnerId: string): boolean {
  return value.ownerType === "chat_session"
    && value.ownerId === expectedOwnerId
    && readableContextStatuses.has(value.status)
    && Number.isFinite(value.estimatedInputTokens)
    && Number.isFinite(value.targetInputTokens)
    && Number.isFinite(value.compactedThrough);
}

interface ToolLifecycleCard extends NativeActivitySource {
  resultArtifactId?: string;
  artifacts: ToolArtifactReference[];
}

interface ChatScrollTraceWindow extends Window {
  __NEBULA_CHAT_SCROLL_TRACE__?: () => string;
}

type ChatSwitchMeasure = {
  generation: number;
  sessionId: string;
  phase: "preview" | "authoritative";
  expectedMessageIds: string[];
};

const CHAT_SWITCH_START_MARK = "nebula.chat_switch.start";

function beginChatSwitchMeasure() {
  if (typeof performance === "undefined" || typeof performance.mark !== "function") return;
  performance.clearMarks(CHAT_SWITCH_START_MARK);
  performance.clearMarks("nebula.chat_switch.preview.commit");
  performance.clearMarks("nebula.chat_switch.authoritative.commit");
  performance.clearMeasures("nebula.chat_switch.preview");
  performance.clearMeasures("nebula.chat_switch.authoritative");
  performance.mark(CHAT_SWITCH_START_MARK);
}

function finishChatSwitchMeasure(phase: ChatSwitchMeasure["phase"]) {
  if (typeof performance === "undefined" || typeof performance.mark !== "function") return;
  const commitMark = `nebula.chat_switch.${phase}.commit`;
  performance.mark(commitMark);
  performance.measure(`nebula.chat_switch.${phase}`, CHAT_SWITCH_START_MARK, commitMark);
}

function attachChatScrollTrace(viewport: HTMLDivElement) {
  const startedAt = performance.now();
  const entries: Array<Record<string, unknown>> = [];
  const traceWindow = window as ChatScrollTraceWindow;
  const describeElement = (value: EventTarget | Element | null) => {
    if (!(value instanceof Element)) return null;
    const classes = [...value.classList].slice(0, 4).join(".");
    return `${value.tagName.toLowerCase()}${value.id ? `#${value.id}` : ""}${classes ? `.${classes}` : ""}`;
  };
  const record = (kind: string, details: Record<string, unknown> = {}) => {
    entries.push({
      atMs: Math.round((performance.now() - startedAt) * 10) / 10,
      kind,
      scrollTop: Math.round(viewport.scrollTop * 10) / 10,
      scrollHeight: viewport.scrollHeight,
      clientHeight: viewport.clientHeight,
      maxScrollTop: Math.max(0, viewport.scrollHeight - viewport.clientHeight),
      activeElement: describeElement(document.activeElement),
      ...details,
    });
    if (entries.length > 2_000) entries.splice(0, entries.length - 2_000);
  };
  const onWheel = (event: WheelEvent) => record("wheel", {
    deltaY: Math.round(event.deltaY * 10) / 10,
    deltaMode: event.deltaMode,
    target: describeElement(event.target),
  });
  const onScroll = () => record("scroll");
  const onScrollEnd = () => record("scrollend");
  const onFocus = (event: FocusEvent) => record("focusin", { target: describeElement(event.target) });
  const resizeObserver = new ResizeObserver(() => record("resize"));
  const mutationObserver = new MutationObserver((mutations) => record("mutation", {
    addedNodes: mutations.reduce((count, mutation) => count + mutation.addedNodes.length, 0),
    removedNodes: mutations.reduce((count, mutation) => count + mutation.removedNodes.length, 0),
    attributes: mutations.filter((mutation) => mutation.type === "attributes").map((mutation) => mutation.attributeName),
  }));
  const nativeScrollTo = viewport.scrollTo.bind(viewport);
  const instrumentedViewport = viewport as HTMLDivElement & {
    scrollTo: (optionsOrX?: ScrollToOptions | number, y?: number) => void;
  };
  instrumentedViewport.scrollTo = (optionsOrX?: ScrollToOptions | number, y?: number) => {
    record("scrollTo", { arguments: typeof optionsOrX === "number" ? [optionsOrX, y] : optionsOrX });
    if (typeof optionsOrX === "number") nativeScrollTo(optionsOrX, y ?? 0);
    else nativeScrollTo(optionsOrX);
  };
  viewport.addEventListener("wheel", onWheel, { capture: true, passive: true });
  viewport.addEventListener("scroll", onScroll, { passive: true });
  viewport.addEventListener("scrollend", onScrollEnd, { passive: true });
  document.addEventListener("focusin", onFocus, true);
  resizeObserver.observe(viewport);
  mutationObserver.observe(viewport, { attributes: true, childList: true, subtree: true });
  traceWindow.__NEBULA_CHAT_SCROLL_TRACE__ = () => JSON.stringify({
    capturedAt: new Date().toISOString(),
    userAgent: navigator.userAgent,
    entries,
  }, null, 2);
  record("attached");
  return () => {
    viewport.removeEventListener("wheel", onWheel, true);
    viewport.removeEventListener("scroll", onScroll);
    viewport.removeEventListener("scrollend", onScrollEnd);
    document.removeEventListener("focusin", onFocus, true);
    resizeObserver.disconnect();
    mutationObserver.disconnect();
    Reflect.deleteProperty(viewport, "scrollTo");
    delete traceWindow.__NEBULA_CHAT_SCROLL_TRACE__;
  };
}

interface PendingChatResponse {
  turnId: string;
  assistantId: string;
  userId: string;
  request: ChatCompletionRequest;
  approval: Record<string, unknown>;
}

interface InterruptedChatRecovery {
  turn: ChatTurn;
  assistantId: string;
  request: ChatCompletionRequest;
}

interface FailedProviderRecovery {
  turnId: string;
  assistantId: string;
  request: ChatCompletionRequest;
}

interface HarnessProgress {
  phase: string;
  detail: string;
  sessionId?: string;
  turnId?: string;
  previousSessionId?: string;
}

const ContainerTerminalPanel = lazy(() => import("../components/ContainerTerminalPanel").then((module) => ({ default: module.ContainerTerminalPanel })));
const NotebookPanel = lazy(() => import("../components/NotebookPanel").then((module) => ({ default: module.NotebookPanel })));
const CodeEditorPanel = lazy(() => import("../components/CodeEditorPanel").then((module) => ({ default: module.CodeEditorPanel })));
const CHAT_COMPOSER_MAX_HEIGHT = 160;
// How often a running goal is read back while it works. Core owns its step,
// usage and revision; the panel only mirrors them.
const GOAL_REFRESH_MS = 5_000;
/** Conversation-list activity reads; an unchanged, idle list backs off to the second. */
const SESSION_ACTIVITY_POLL_MS = 5_000;
const SESSION_ACTIVITY_IDLE_POLL_MS = 20_000;
async function listWorkbenchConversationPage(api: ApiClient, projectId: string, offset = 0, signal?: AbortSignal) {
  const page = await api.listChatSessionsPage(projectId, offset, signal, true);
  // A frequently active Butler child can be on the recent page while its
  // project Butler conversation is older than that page. Fetch that parent
  // without changing Core's pagination offset.
  if (!page.items.some(item => item.isButlerInitiated || isButlerCaseChat(item)) || page.items.some(isProjectButlerChat)) return page;
  try {
    const butler = await api.getControlAssistantSession(projectId, signal);
    return butler ? { ...page, items: [...page.items, butler] } : page;
  } catch (error) {
    if (signal?.aborted) throw error;
    void logCaughtDiagnostic("interface.sessions_page.butler_parent_failed", "Butler conversation could not be loaded.", error, "sessions_page");
    return page;
  }
}

interface ConversationMessage extends ReconciledConversationMessage {
  /** The order thinking and progress text streamed in, for a live provider turn. */
  liveWork?: LiveWorkSegment[];
}

function AssistantLedgerEntryDetails({ entry }: { entry: ActivityLedgerEntry }) {
  const item = entry.sourceItem;
  const tool = entry.sourceTool;
  if (tool) {
    const input = tool.arguments && Object.keys(tool.arguments).length > 0
      ? JSON.stringify(tool.arguments, null, 2)
      : undefined;
    const inputPreview = input && input.length > 4_000 ? `${input.slice(0, 4_000)}\n… Input preview truncated.` : input;
    return <div className="activity-ledger-entry-body">
    {tool.summary && <p>{tool.summary}</p>}
    {inputPreview && <div className="harness-output"><small>Tool input</small><pre tabIndex={0}>{inputPreview}</pre></div>}
    {tool.status === "running" && !tool.summary && !inputPreview && <p>Waiting for this tool to return a result.</p>}
    {tool.capability === "web.search" && <WebSearchResults receipt={tool.receipt} />}
    {tool.evidenceIds.length > 0 && <div className="scope-chip-list">{tool.evidenceIds.map((id) => <Link to={`/evidence?id=${encodeURIComponent(id)}`} key={id}>Evidence {id.slice(0, 8)}</Link>)}</div>}
    {Object.keys(tool.receipt ?? {}).length > 0 && <details className="activity-ledger-technical"><summary>Technical details</summary><pre tabIndex={0}>{JSON.stringify(tool.receipt, null, 2)}</pre></details>}
  </div>;
  }
  if (!item) return null;
  return <div className="activity-ledger-entry-body">
    {item.streams.commentary
      ? <div className="assistant-commentary" aria-label="Assistant commentary"><HarnessReasoningDetails item={item} /></div>
      : <HarnessReasoningDetails item={item} />}
    {item.kind === "plan" && Array.isArray(item.payload.plan) && <ol className="harness-plan">{item.payload.plan.map((step, index) => {
      if (typeof step === "string") return <li key={index}>{step}</li>;
      if (!step || typeof step !== "object") return null;
      const planEntry = step as Record<string, unknown>;
      return <li className={`status-${String(planEntry.status ?? "pending")}`} key={String(planEntry.id ?? index)}><span className="status-dot" />{String(planEntry.title ?? planEntry.content ?? `Step ${index + 1}`)}<small>{String(planEntry.status ?? "pending").replaceAll("_", " ")}</small></li>;
    })}</ol>}
    {item.kind === "file_change" && Array.isArray(item.payload.files) && <ul className="harness-file-list">{item.payload.files.map((file, index) => <li key={index}><FileClock size={13} /> {typeof file === "string" ? file : JSON.stringify(file)}</li>)}</ul>}
    {entry.outputs.map((output, index) => <div className="harness-output" key={`${output.label}-${index}`}><small>{output.label}</small><pre tabIndex={0}>{output.content}</pre></div>)}
    {typeof item.payload.diff === "string" && item.payload.diff && <div className="harness-output diff"><small>Unified diff</small><pre tabIndex={0}>{item.payload.diff}</pre></div>}
    {item.kind && ["command", "tool", "web_search", "browser", "image", "skill", "hook", "review", "subagent"].includes(item.kind) && Object.keys(item.payload).length > 0 && <details className="activity-ledger-technical"><summary>Arguments and result details</summary><pre tabIndex={0}>{JSON.stringify(item.payload, null, 2)}</pre></details>}
    {item.usage && item.usage.totalTokens > 0 && <small>{item.usage.totalTokens.toLocaleString()} tokens{item.usage.reasoningTokens ? ` · ${item.usage.reasoningTokens.toLocaleString()} reasoning` : ""}{harnessCostLabel(item) ? ` · ${harnessCostLabel(item)}` : ""}{item.usage.durationMs ? ` · ${(item.usage.durationMs / 1000).toFixed(1)}s` : ""}</small>}
    {item.artifactIds.length > 0 && <div className="scope-chip-list">{item.artifactIds.map((id) => <span title={id} key={id}>Artifact {id.slice(0, 8)}</span>)}</div>}
  </div>;
}

function makeId(prefix: string): string {
  return `${prefix}-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`;
}

function timeLabel(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Now";
  return new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(date);
}

function harnessPhaseLabel(phase: string): string {
  switch (phase) {
    case "ready": return "Harness session ready";
    case "status_unavailable": return "Harness status unavailable";
    case "queued": return "Harness request queued";
    case "connecting": return "Connecting to harness";
    case "parallel_session_created": return "Parallel harness session started";
    case "command_runtime_session_created": return "Command runtime updated";
    case "running": return "Harness is working";
    case "tool": return "Harness is using a tool";
    case "waiting_approval": return "Harness needs approval";
    case "decision_recorded": return "Decision recorded";
    case "finalizing": return "Saving harness response";
    case "complete": return "Harness turn complete";
    case "interrupted": return "Harness turn interrupted";
    case "failed": return "Harness turn failed";
    default: return "Harness status";
  }
}

interface ReplacedMessageGroup {
  id: string;
  at?: string;
  from: number;
  items: PersistedChatMessage[];
}

/** Replaced turns stay readable in place; the model only ever sees the live transcript. */
function ReplacedMessages({ group }: { group: ReplacedMessageGroup }) {
  const count = group.items.length;
  const label = `${count} replaced message${count === 1 ? "" : "s"}${group.at ? ` · ${timeLabel(group.at)}` : ""}`;
  return <details className="chat-replaced-group">
    <summary>{label}</summary>
    <p className="chat-replaced-note">Replaced by your edit and kept for reference. They are not sent to the model.</p>
    {group.items.map((item) => <article className="chat-replaced-message" key={item.id}>
      <strong>{`${item.role === "user" ? "You" : item.role === "system" ? "Peer agent" : "Assistant"} · ${timeLabel(item.createdAt)}`}</strong>
      <p>{item.content}</p>
    </article>)}
  </details>;
}

/** Counts up in the slot the usage line takes once the turn lands. */
function LiveTurnElapsed({ startedAt }: { startedAt: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);
  const elapsed = elapsedSince(startedAt, now);
  if (elapsed === undefined) return null;
  const label = formatLiveElapsed(elapsed);
  return <span className="chat-turn-elapsed" role="timer" aria-label={`Running for ${label}`}>{label}</span>;
}

function persistedMessage(message: PersistedChatMessage): ConversationMessage {
  return {
    id: message.id,
    role: message.role,
    content: message.content,
    reasoning: message.reasoning,
    contentBlocks: message.contentBlocks,
    metadata: message.metadata,
    createdAt: message.createdAt,
    citations: message.citations,
    usage: message.usage,
    elapsedMs: message.elapsedMs,
    approvalWaitMs: message.approvalWaitMs,
    state: savedAssistantState(message.finishReason),
    durable: true,
    sourceMessageId: message.sourceMessageId,
    sequence: message.sequence,
    harnessTurnId: message.harnessTurnId,
    outcomeTurnId: message.outcomeTurnId,
    toolSuggestions: message.toolSuggestions,
  };
}

/** The previous object while every field is identical, so memoized children skip. */
function useShallowStable<T extends object>(value: T): T {
  const ref = useRef(value);
  const previous = ref.current as Record<string, unknown>;
  const next = value as Record<string, unknown>;
  const keys = Object.keys(next);
  if (keys.length !== Object.keys(previous).length || keys.some((key) => !Object.is(previous[key], next[key]))) {
    ref.current = value;
  }
  return ref.current;
}

/**
 * One object whose methods never change identity and always call the handlers
 * from the latest committed render. Rows keep it as a prop without re-rendering.
 */
/** A pending flag for each chat, so an action still running in one never blocks or releases another's. */
function useBusyInChat(chat: string): [boolean, (busy: boolean) => void] {
  const [busyChats, setBusyChats] = useState<ReadonlySet<string>>(() => new Set());
  return [busyChats.has(chat), (busy) => setBusyChats((current) => {
    const next = new Set(current);
    if (busy) next.add(chat); else next.delete(chat);
    return next;
  })];
}

function useStableActions<T extends object>(actions: T): T {
  const latest = useRef(actions);
  useLayoutEffect(() => { latest.current = actions; });
  return useMemo(() => Object.fromEntries(Object.keys(actions).map((key) => [
    key,
    (...args: unknown[]) => (latest.current as Record<string, (...values: unknown[]) => unknown>)[key](...args),
  ])) as T, []); // eslint-disable-line react-hooks/exhaustive-deps -- the action names are fixed
}

/** An in-progress edit of one sent message. */
type MessageEdit = {messageId: string; sequence?: number; text: string; busy: boolean; error?: string};

/** The saved harness turn whose work details a finished assistant row can load. */
function historicalHarnessTurnId(message: ConversationMessage): string | undefined {
  return (message.durable || message.recoveredHarnessTurn) && message.role === "assistant" ? message.harnessTurnId : undefined;
}

/** Page state every transcript row reads. The page keeps it referentially stable while unchanged. */
interface TranscriptRowShared {
  api: ApiClient | null | undefined;
  sessionId: string;
  assistantSource: string;
  runtimeConfiguration: string;
  runnableLanguages: Set<ExecutionLanguage>;
  runtimeKind: "provider" | "harness";
  sending: boolean;
  runtimeProfilesLoading: boolean;
  subagentControl: boolean;
  checkpointRewind: boolean;
  steering: boolean;
  harnessSessionId: string;
  harnessBusy: boolean;
  harnessControlBusy: boolean;
  workspacePath?: string;
}

/** What rows can ask the page to do; one stable object that calls the page's latest handlers. */
interface TranscriptRowActions {
  setRunCandidate: (candidate: FencedRunCandidate) => void;
  runInTerminal: (candidate: FencedRunCandidate) => void;
  openLinkedFile: (file: { path: string; line?: number }) => void;
  openLinkedWebPage: (url: string) => void;
  resendEditedMessage: () => Promise<void>;
  setMessageEdit: (update: (current: MessageEdit | undefined) => MessageEdit | undefined) => void;
  cancelMessageEdit: () => void;
  selectSession: (id: string) => Promise<void>;
  loadHistoricalHarnessActivity: (message: ConversationMessage) => Promise<void>;
  stopSubagent: (item: HarnessActivityItem) => Promise<void>;
  rewindCheckpoint: (item: HarnessActivityItem) => Promise<void>;
  openArtifacts: (card: ToolLifecycleCard) => Promise<void>;
  setInteractionAnswers: (update: (current: Record<string, string>) => Record<string, string>) => void;
  decideHarnessInteraction: (interaction: HarnessInteraction, action: "answer" | "decline") => Promise<void>;
  decideInlineApproval: (decision: "approve" | "edit" | "reject" | "stop") => Promise<void>;
  alwaysAllowSshHost: (alias: string) => Promise<void>;
  retryHarnessMessage: (message: ConversationMessage) => Promise<void>;
  openResultsDrawer: () => void;
  toggleBookmark: (messageId: string) => Promise<void>;
  beginMessageEdit: (message: ConversationMessage) => void;
  copyMessage: (message: ConversationMessage) => Promise<void>;
  quoteMessage: (message: ConversationMessage) => void;
  /** Put a request for the answer in the composer after a turn that only thought. */
  askForAnswer: () => void;
  forkConversation: (message: ConversationMessage) => Promise<void>;
}

/** The inline approval a paused assistant row shows. */
interface TranscriptRowApproval {
  request: Record<string, unknown>;
  sshTarget?: SshApprovalTarget;
  busy: boolean;
}

interface TranscriptRowProps {
  message: ConversationMessage;
  messageNumber: number;
  shared: TranscriptRowShared;
  actions: TranscriptRowActions;
  editing?: MessageEdit;
  replacedByEdit: number;
  pendingReplacement: boolean;
  replacements: ReplacedMessageGroup[];
  activityItems: HarnessActivityItem[];
  toolCards: ToolLifecycleCard[];
  taskPlan?: ChatTaskPlan;
  planDirective?: ChatPlanDirective;
  historicalState?: "loading" | "loaded" | "failed";
  historicalError?: string;
  subagentResult?: ChatSubagentView;
  bookmarked: boolean;
  interactions: HarnessInteraction[];
  answers: Record<string, string>;
  /** What a turn parked on a callback or subagent wait says it waits for. */
  waitingLabel?: string;
  harnessProgressDetail?: string;
  approval?: TranscriptRowApproval;
  /** Given only to a row holding an approval or question, whose card takes focus on Review. */
}

const NO_REPLACEMENTS: ReplacedMessageGroup[] = [];
const NO_ACTIVITY: HarnessActivityItem[] = [];
const NO_TOOL_CARDS: ToolLifecycleCard[] = [];
const NO_INTERACTIONS: HarnessInteraction[] = [];
const NO_ANSWERS: Record<string, string> = {};
const NO_RUNNABLE_LANGUAGES = new Set<ExecutionLanguage>();

function ChatSubagentTranscriptGroup({groupKey, messages, results, selectedMessageId, initiallyOpen, onOpenChange, renderMessage}: {
  groupKey: string;
  messages: ConversationMessage[];
  results: ReadonlyMap<string, ChatSubagentView>;
  selectedMessageId: string | null;
  initiallyOpen: boolean;
  onOpenChange: (open: boolean) => void;
  renderMessage: (message: ConversationMessage) => ReactNode;
}) {
  const [open, setOpen] = useState(initiallyOpen);
  const selected = messages.some(message => message.id === selectedMessageId);
  useLayoutEffect(() => {
    if (selected) { setOpen(true); onOpenChange(true); }
  }, [selected]);
  let failed = 0;
  let stopped = 0;
  for (const message of messages) {
    const status = results.get(message.id)?.status;
    if (status === "failed" || (!status && /^Subagent failed:/i.test(message.content))) failed++;
    else if (status === "stopped" || status === "interrupted" || (!status && /^Subagent (?:stopped|interrupted):/i.test(message.content))) stopped++;
  }
  return <details className="chat-subagent-transcript-group" id={`chat-subagent-group-${groupKey}`} open={open} onToggle={event => {
    setOpen(event.currentTarget.open);
    onOpenChange(event.currentTarget.open);
  }}>
    <summary><strong>Subagents</strong><span>{messages.length} {messages.length === 1 ? "result" : "results"}{failed ? ` · ${failed} failed` : ""}{stopped ? ` · ${stopped} stopped` : ""}</span></summary>
    {open && <div className="chat-subagent-transcript-group-results" aria-live="off">{messages.map(renderMessage)}</div>}
  </details>;
}

/**
 * One transcript message. It is memoized on explicit props, so a page render
 * caused by a poll, the composer or another row does not re-render it; a
 * streaming turn re-renders only its own row.
 */
const ChatTranscriptRow = memo(function ChatTranscriptRow({
  message, messageNumber, shared, actions, editing, replacedByEdit, pendingReplacement, replacements, activityItems, toolCards,
  taskPlan, planDirective,
  historicalState, historicalError, subagentResult, bookmarked, interactions, answers, waitingLabel,
  harnessProgressDetail, approval,
}: TranscriptRowProps) {
  const agentMessage = message.role === "system" && message.metadata?.kind === "agent_message";
  const [loadedReasoning, setLoadedReasoning] = useState<string>();
  const [usageOpen, setUsageOpen] = useState(false);
  const agentMessageSender = agentMessage && typeof message.metadata?.sender_title === "string"
    ? message.metadata.sender_title
    : "Peer agent";
  const messageActivityItems = activityItems;
  const messageToolCards = toolCards;
  const historicalTurnId = historicalHarnessTurnId(message);
  const savedProviderContent = message.role === "assistant" && message.state === "complete"
    ? splitSavedProgress(message.content, message.metadata)
    : { answer: message.content, progress: undefined };
  // A direct provider answer streams into the same field. Only a turn that has
  // entered tool routing owns progress prose; keep ordinary answer streaming live.
  const liveProviderProgress = message.role === "assistant" && shared.runtimeKind === "provider" && message.state === "streaming"
    && Boolean(message.content.trim()) && (messageToolCards.length > 0 || Boolean(waitingLabel));
  const progressContent = liveProviderProgress ? message.content : savedProviderContent.progress;
  const displayContent = liveProviderProgress ? "" : savedProviderContent.answer;
  const answerBlockOrdinalOffset = savedProviderContent.progress
    ? parseExactFences(savedProviderContent.progress).blocks.length
    : 0;
  const activityTitle = `Work summary for message ${messageNumber}`;
  const live = message.state === "streaming" || message.state === "waiting_approval";
  // Host commands can wait in Core's shared queue; show their place and a cancel control.
  const hostCommandCards = shared.api && live ? messageToolCards.filter(mayBeHostCommand) : [];
  const reasoningText = message.reasoning || loadedReasoning;
  const workSteps = message.role === "assistant" ? parseWorkSteps(message.metadata?.work_steps) : undefined;
  const nativeEntries = messageActivityItems.length ? [] : nativeLedgerEntries(messageToolCards);
  const workEntries: WorkEntry[] = message.role !== "assistant"
    ? []
    : messageActivityItems.length > 0
      ? harnessWorkEntries(messageActivityItems)
      : live && message.liveWork?.length
        ? providerWorkEntriesLive({ segments: message.liveWork, reasoning: message.reasoning ?? "", progress: liveProviderProgress ? message.content : "", actions: nativeEntries, active: true })
        : workSteps && !live
          ? providerWorkEntriesFromSteps({ steps: workSteps, reasoning: reasoningText, progress: savedProviderContent.progress, actions: nativeEntries })
          : providerWorkEntriesFlat({ reasoning: reasoningText, reasoningAvailable: message.metadata?.reasoning_available === true, progress: progressContent, actions: nativeEntries, active: live });
  const workPlan = harnessPlan(messageActivityItems);
  const reasoningLoadable = !message.reasoning && loadedReasoning === undefined && message.metadata?.reasoning_available === true && Boolean(shared.api && shared.sessionId);
  const harnessWriting = live && shared.runtimeKind === "harness" && Boolean(displayContent.trim());
  const workPhase: WorkBlockPhase = live
    ? message.state === "waiting_approval" || interactions.length > 0 ? "needs_you" : harnessWriting ? "writing" : "working"
    : message.state === "cancelled" ? "stopped" : message.state === "error" ? message.interrupted ? "interrupted" : "failed" : "done";
  const activityNode = message.role === "assistant" && (live || workEntries.length > 0 || historicalTurnId || workPlan?.length) ? <WorkBlock
        key="work-block"
        title={activityTitle}
        phase={workPhase}
        entries={workEntries}
        plan={workPlan}
        elapsed={live ? <LiveTurnElapsed startedAt={message.createdAt} /> : undefined}
        durationMs={message.elapsedMs}
        nowLabel={waitingLabel ?? (shared.runtimeKind === "harness" ? harnessProgressDetail ?? "Waiting for harness" : message.detail ?? "Waiting for provider")}
        waitingLabel={waitingLabel}
        liveStatus={shared.api && hostCommandCards.length > 0
          ? hostCommandCards.map((card) => <HostCommandStatus key={card.toolCallId} api={shared.api!} toolCallId={card.toolCallId} />)
          : undefined}
        historyPending={Boolean(historicalTurnId && historicalState !== "loaded" && !messageActivityItems.length && !messageToolCards.length)}
        onExpandedChange={historicalTurnId ? (expanded) => {
          if (expanded) void actions.loadHistoricalHarnessActivity(message);
        } : undefined}
        emptyState={historicalState === "loading"
          ? <div className="chat-thinking"><LoaderCircle className="spin" size={14} /> Loading saved work…</div>
          : undefined}
        loadReasoning={reasoningLoadable
          ? async () => { setLoadedReasoning(await shared.api!.getChatMessageReasoning(shared.sessionId, message.id)); }
          : undefined}
        renderEntryDetails={(entry) => <AssistantLedgerEntryDetails entry={entry} />}
        renderEntryActions={(entry) => {
          const item = entry.sourceItem;
          const card = entry.sourceTool;
          const parts = <>
            {item && subagentStoppable(item) && shared.subagentControl && <button className="button quiet" type="button" disabled={shared.harnessControlBusy} onClick={() => void actions.stopSubagent(item)}>Stop subagent</button>}
            {item?.type === "checkpoint" && shared.checkpointRewind && <button className="button quiet" type="button" disabled={shared.harnessControlBusy || (item.sessionId === shared.harnessSessionId && shared.harnessBusy)} title={item.sessionId === shared.harnessSessionId && shared.harnessBusy ? "Checkpoint rewind is available while the session is idle" : undefined} onClick={() => void actions.rewindCheckpoint(item)}>Rewind files here</button>}
            {card && card.status !== "running" && <button className="button quiet" type="button" onClick={() => void actions.openArtifacts(card)}><Search size={13} /> Artifacts</button>}
          </>;
          return (item && subagentStoppable(item) && shared.subagentControl) || (item?.type === "checkpoint" && shared.checkpointRewind) || (card && card.status !== "running") ? parts : null;
        }}
      /> : null;
  return (
  <article
    className={`chat-message ${message.role === "user" ? "operator" : agentMessage ? "agent-message" : "assistant"}${editing ? " editing" : ""}${pendingReplacement ? " pending-replacement" : ""}`}
    id={`chat-message-${message.id}`}
    data-sequence={message.sequence}
    data-selection-source-kind={message.role === "assistant" ? "assistant_message" : "chat_message"}
    data-selection-source-id={message.id}
    data-selection-source-label={message.role === "assistant" ? "Assistant response" : agentMessage ? "Agent message" : "Chat message"}
    tabIndex={-1}
  >
    <div className="chat-message-body">
      <header>{message.role === "assistant" && <><strong title={shared.runtimeConfiguration || undefined}>{shared.assistantSource}</strong>{shared.runtimeConfiguration && !runtimeLabelRepeatsSource(shared.assistantSource, shared.runtimeConfiguration) && <span>{shared.runtimeConfiguration}</span>}</>}{agentMessage && <><strong>Message from {agentMessageSender}</strong><span>main agent</span></>}<span className="chat-message-time">{timeLabel(message.createdAt)}</span></header>
      {taskPlan && <details className="chat-task-plan" open={taskPlan.phase !== "execution"}>
        <summary><ListTodo size={15} aria-hidden="true" /> Task plan <span>{taskPlan.phase === "execution" ? "shared" : taskPlan.phase === "discovery" ? "requested" : taskPlan.phase.replaceAll("_", " ")} · version {taskPlan.plan_version}</span></summary>
        {taskPlan.reason && <p role="status">{taskPlan.reason}</p>}
        {taskPlan.directive_id && <p>Butler requested a plan for this task{planDirective ? `: ${planDirective.reason}` : "."}</p>}
        {taskPlan.steps.length > 0 && <ol>{taskPlan.steps.map((step, index) => <li key={index}><strong>{step.action}</strong><small>Expected: {step.expected_outcome}</small></li>)}</ol>}
        {taskPlan.tool_names.length > 0 && <p><strong>Tools:</strong> {taskPlan.tool_names.join(", ")}</p>}
        {taskPlan.native_categories.length > 0 && <p><strong>Native capabilities:</strong> {taskPlan.native_categories.join(", ")}</p>}
        <p><strong>Files:</strong> {taskPlan.no_file_work ? "No file work" : taskPlan.files.join(", ")}</p>
        {taskPlan.unresolved_dependencies.length > 0 && <p><strong>Unresolved:</strong> {taskPlan.unresolved_dependencies.join(", ")}</p>}
      </details>}
      {activityNode}
      {displayContent && !subagentResult && message.metadata?.kind !== "subagent_result" && (editing
          ? <form className="chat-message-edit" onSubmit={event => {event.preventDefault(); void actions.resendEditedMessage();}}>
            <textarea
              aria-label="Edit message"
              data-selection-actions-disabled="true"
              value={editing.text}
              autoFocus
              disabled={editing.busy}
              rows={Math.min(12, Math.max(3, editing.text.split("\n").length + 1))}
              onChange={event => actions.setMessageEdit(current => current && ({...current, text: event.target.value}))}
              onKeyDown={event => {
                if (event.key === "Escape") { event.preventDefault(); actions.cancelMessageEdit(); }
                if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) { event.preventDefault(); void actions.resendEditedMessage(); }
              }}
            />
            {editing.error && <DiagnosticErrorNotice error={editing.error} fallback="The edited message could not be resent." compact />}
            <div className="chat-message-edit-actions">
              <small>{replacedByEdit === 0
                ? "Resending replaces this message in this conversation."
                : `Resending replaces this message and the ${replacedByEdit === 1 ? "reply" : `${replacedByEdit} messages`} below. Nothing new is created.`}</small>
              <button className="button quiet" type="button" disabled={editing.busy} onClick={actions.cancelMessageEdit}>Cancel</button>
              <button className="button primary" type="submit" disabled={shared.runtimeProfilesLoading || editing.busy || !editing.text.trim()}>{editing.busy ? <><LoaderCircle className="spin" size={13} /> Resending</> : "Resend"}</button>
            </div>
          </form>
          : <AssistantMarkdown content={displayContent} messageId={message.id} durable={message.role !== "user" && message.durable && message.state === "complete"} streaming={message.state === "streaming"} runnableLanguages={message.role === "user" ? NO_RUNNABLE_LANGUAGES : shared.runnableLanguages} onRun={actions.setRunCandidate} onRunInTerminal={actions.runInTerminal} workspacePath={shared.workspacePath} onOpenFile={actions.openLinkedFile} onOpenWebLink={actions.openLinkedWebPage} blockOrdinalOffset={answerBlockOrdinalOffset} />)}
      {message.id && subagentResult && <ChatSubagentResultCard
        subagent={subagentResult}
        postedContent={message.content}
        onOpenConversation={id => void actions.selectSession(id)}
      />}
      {!subagentResult && message.metadata?.kind === "subagent_result" && <ChatSubagentPostedResult content={message.content} />}
      {message.role === "assistant" && message.state === "complete" && !displayContent.trim() && !subagentResult && (message.reasoning || message.metadata?.reasoning_available === true || workEntries.some((entry) => entry.kind === "thought")) && <div className="work-no-answer" role="status">
        <strong>No answer came back</strong>
        <p>The model stopped after thinking. Its thinking is saved in the work above.</p>
        <div><button className="button primary" type="button" onClick={actions.askForAnswer}>Ask for the answer</button></div>
      </div>}
      {shared.api && message.contentBlocks?.filter((block) => block.type === "image").map((block, index) => <AuthenticatedChatImage api={shared.api!} block={block} key={`${block.artifactId ?? "image"}-${index}`} />)}
      {historicalState === "failed" && historicalError && <div className="harness-activity-load-error"><DiagnosticErrorNotice error={historicalError} fallback="Saved work details could not be loaded; the answer remains available." compact /><button className="button quiet" type="button" onClick={() => void actions.loadHistoricalHarnessActivity(message)}>Retry work details</button></div>}
      {interactions.map((interaction) => <div className="chat-approval-card harness-interaction" tabIndex={-1} role="region" aria-label="Input required" key={interaction.id}>
        <strong>{interaction.prompt}</strong>
        {interaction.kind === "user_input" ? interaction.questions.map((question, index) => {
          const questionId = typeof question.id === "string" ? question.id : String(index);
          const answerKey = `${interaction.id}:${questionId}`;
          return <label key={questionId}><span>{typeof question.question === "string" ? question.question : `Question ${index + 1}`}</span>{Array.isArray(question.options) ? <><input type={interaction.containsSecret ? "password" : "text"} list={interaction.containsSecret ? undefined : `answers-${answerKey}`} autoComplete="off" placeholder="Choose a suggestion or write your answer" value={answers[answerKey] ?? ""} onChange={(event) => actions.setInteractionAnswers((current) => ({ ...current, [answerKey]: event.target.value }))} /><datalist id={`answers-${answerKey}`}>{question.options.map((option, optionIndex) => <option value={typeof option === "object" && option && "label" in option ? String(option.label) : String(option)} key={optionIndex} />)}</datalist></> : <input type={interaction.containsSecret ? "password" : "text"} value={answers[answerKey] ?? ""} onChange={(event) => actions.setInteractionAnswers((current) => ({ ...current, [answerKey]: event.target.value }))} autoComplete="off" />}</label>;
        }) : <label><span>JSON response</span>{interaction.containsSecret ? <input type="password" value={answers[interaction.id] ?? ""} onChange={(event) => actions.setInteractionAnswers((current) => ({ ...current, [interaction.id]: event.target.value }))} autoComplete="off" /> : <textarea rows={3} value={answers[interaction.id] ?? ""} onChange={(event) => actions.setInteractionAnswers((current) => ({ ...current, [interaction.id]: event.target.value }))} autoComplete="off" />}</label>}
        {interaction.containsSecret && <small>Secret answer is forwarded in memory and will not be persisted.</small>}
        <div><button className="button secondary" type="button" disabled={shared.harnessControlBusy} onClick={() => void actions.decideHarnessInteraction(interaction, "decline")}>Decline</button><button className="button primary" type="button" disabled={shared.harnessControlBusy} onClick={() => void actions.decideHarnessInteraction(interaction, "answer")}>Submit</button></div>
      </div>)}
      {message.state === "streaming" && !message.content && !activityNode && <div className="chat-thinking"><span /><span /><span /> {waitingLabel ?? (shared.runtimeKind === "harness" ? harnessProgressDetail ?? "Waiting for harness" : message.detail ?? "Waiting for provider")}</div>}
      {message.state === "waiting_approval" && approval && <div className="chat-approval-card" tabIndex={-1} role="region" aria-label="Approval required"><strong>Approval required</strong><AssistantApprovalDetails request={approval.request} /><div>{approval.sshTarget && <button className="button quiet" type="button" disabled={approval.busy} title={`Stop asking before commands on ${approval.sshTarget.label}, then run this one`} onClick={() => void actions.alwaysAllowSshHost(approval.sshTarget!.alias)}>Always allow on this host</button>}<button className="button secondary" type="button" disabled={approval.busy} onClick={() => void actions.decideInlineApproval("reject")}>Reject</button><button className="button secondary" type="button" disabled={approval.busy} onClick={() => void actions.decideInlineApproval("stop")}>Stop response</button><button className="button primary" type="button" disabled={approval.busy} onClick={() => void actions.decideInlineApproval("approve")}>Approve</button></div></div>}
      {message.state === "cancelled" && <small className="muted" role="status">Stopped{message.elapsedMs !== undefined ? ` · ${formatTurnElapsed(message.elapsedMs)}` : ""}</small>}
      {message.detail && message.state === "error" && <DiagnosticErrorNotice error={message.detail} fallback="The response could not be completed." compact />}
      {shared.runtimeKind === "harness" && ["error", "cancelled"].includes(message.state) && message.harnessTurnId && <button className="button quiet" type="button" disabled={shared.runtimeProfilesLoading || shared.harnessControlBusy} onClick={() => void actions.retryHarnessMessage(message)}>Retry as linked turn</button>}
      {message.role === "assistant" && message.toolSuggestions && <ToolSuggestionChip summary={message.toolSuggestions} />}
      {shared.api && shared.sessionId && message.durable && message.role === "assistant" && <ChatEvidence key={message.id} api={shared.api} sessionId={shared.sessionId} messageId={message.id} onResults={actions.openResultsDrawer} />}
      {message.citations.map((citation) => <Link className="citation-chip" to={`/knowledge?source=${encodeURIComponent(citation.sourceId)}`} title={citation.excerpt} key={`${citation.sourceId}-${citation.chunkId}`}><Braces size={13} /> {citation.name}{citation.page ? ` · p. ${citation.page}` : ""}</Link>)}
      {message.role === "assistant" && ["streaming", "waiting_approval"].includes(message.state) && !activityNode && <LiveTurnElapsed startedAt={message.createdAt} />}
      {(() => {
        const tokens = message.usage && message.usage.totalTokens > 0 ? message.usage : undefined;
        if (!tokens && message.elapsedMs === undefined) return null;
        const detail = elapsedDetail(message.elapsedMs, message.approvalWaitMs);
        const summary = [
          tokens ? `${tokens.totalTokens.toLocaleString()} tokens` : undefined,
          tokens?.reasoningTokens ? `${tokens.reasoningTokens.toLocaleString()} thinking` : undefined,
          message.elapsedMs !== undefined ? formatTurnElapsed(message.elapsedMs) : undefined,
        ].filter(Boolean).join(" · ");
        const timed = Boolean(shared.api && shared.sessionId && message.durable && message.role === "assistant" && message.elapsedMs !== undefined && !live);
        return <details className="chat-message-usage" onToggle={(event) => setUsageOpen(event.currentTarget.open)}><summary>{summary}</summary>{tokens && <span>{tokens.inputTokens.toLocaleString()} input · {tokens.outputTokens.toLocaleString()} output</span>}{timed && usageOpen
          ? <TurnTimingBreakdown api={shared.api!} sessionId={shared.sessionId!} messageId={message.id} fallback={detail} />
          : detail && <span>{detail}</span>}</details>;
      })()}
      {message.content && !editing && <footer className="chat-message-actions" data-guide="message-actions" aria-label="Message actions">{message.durable && <><IconAction icon={Bookmark} label="Bookmark" aria-pressed={bookmarked} onClick={() => void actions.toggleBookmark(message.id)} />{message.role === "user" && <IconAction icon={Pencil} label="Edit message" title="Edit and resend in this conversation" disabled={shared.runtimeProfilesLoading || shared.sending} onClick={() => actions.beginMessageEdit(message)} />}</>}<button className="icon-button subtle" type="button" aria-label="Copy message" title="Copy exact message" onClick={() => void actions.copyMessage(message)}><Copy size={14} /></button><button className="icon-button subtle" type="button" aria-label="Quote in composer" title={shared.sending && shared.runtimeKind === "harness" && shared.steering ? "Quote as guidance for the active turn" : "Quote in an editable draft"} onClick={() => actions.quoteMessage(message)}><MessageSquareQuote size={14} /></button>{message.durable && shared.sessionId && !agentMessage && <button className="icon-button subtle chat-fork-button" type="button" aria-label="Fork conversation here" title="Fork conversation here · files remain shared" disabled={shared.sending} onClick={() => void actions.forkConversation(message)}><GitFork size={14} /></button>}</footer>}
    </div>
    {replacements.map((group) => <ReplacedMessages group={group} key={group.id} />)}
  </article>
  );
});

/** A runtime id that only restates the assistant name ("Staging model" / "staging-model") adds no information. */
export function runtimeLabelRepeatsSource(source: string, runtime: string): boolean {
  const normalize = (value: string) => value.toLocaleLowerCase().replace(/[^a-z0-9]/g, "");
  return Boolean(normalize(source)) && normalize(source) === normalize(runtime);
}

/** Page chrome state stays out of the second, session-focused controller. */
function useWorkbenchState() {
  const [mobileListOpen, setMobileListOpen] = useState(false);
  const [mobileMoreOpen, setMobileMoreOpen] = useState(false);
  const [mobileConversationMenuOpen, setMobileConversationMenuOpen] = useState(false);
  const [fullScreen, setFullScreen] = useState(false);
  const [conversationPanelOpen, setConversationPanelOpen] = useState(() => readConversationPanelOpen(localStorage));
  const [terminalAssistantOpen, setTerminalAssistantOpen] = useState(false);
  const [chatTerminalOpen, setChatTerminalOpenState] = useState(() => {
    try { return localStorage.getItem(CHAT_TERMINAL_OPEN_KEY) === "true"; }
    catch { /* diagnostic-expected: storage can be unavailable; the side terminal starts closed. */ return false; }
  });
  const setChatTerminalOpen = useCallback((open: boolean) => {
    setChatTerminalOpenState(open);
    try { localStorage.setItem(CHAT_TERMINAL_OPEN_KEY, String(open)); }
    catch { /* diagnostic-expected: storage can be unavailable; the choice lasts for this page only. */ }
  }, []);
  const [executionRefresh, setExecutionRefresh] = useState(0);
  const [executionCapabilities, setExecutionCapabilities] = useState<ExecutionCapabilities>();
  const [browserScope, setBrowserScope] = useState<EngagementScopePolicy>();
  const [browserScopeLoading, setBrowserScopeLoading] = useState(false);
  const [runCandidate, setRunCandidate] = useState<FencedRunCandidate>();
  const [terminalCommandRequest, setTerminalCommandRequest] = useState<{ id: string; source: string }>();
  const [browserAssistantOpen, setBrowserAssistantOpen] = useState(false);
  const [browserControlsOpen, setBrowserControlsOpen] = useState(true);
  const [browserControlEnabled, setBrowserControlEnabled] = useState(false);
  const [terminalToolbarHost, setTerminalToolbarHost] = useState<HTMLDivElement | null>(null);
  const [browserActionContainer, setBrowserActionContainer] = useState<HTMLDivElement | null>(null);
  const [externalHarnessSessions, setExternalHarnessSessions] = useState<ExternalHarnessSessionSummary[]>([]);
  const [externalSessionQuery, setExternalSessionQuery] = useState("");
  const [externalSessionsLoading, setExternalSessionsLoading] = useState(false);
  const [externalSessionsError, setExternalSessionsError] = useState<string>();
  const [mcpServers, setMcpServers] = useState<McpServerProfile[]>([]);
  const [selectedMcpIds, setSelectedMcpIds] = useState<string[]>([]);
  const [environmentTarget, setEnvironmentTarget] = useState<EnvironmentTarget>("auto");
  const [nativeHooks, setNativeHooks] = useState<NativeHookDescriptor[]>([]);
  const [projectCatalogKey, setProjectCatalogKey] = useState(0);
  const [selectedHookIds, setSelectedHookIds] = useState<string[]>([]);
  const [nativeHookError, setNativeHookError] = useState<string>();
  const [commandRuntimeReady, setCommandRuntimeReady] = useState(false);
  const [toolRuntimeReason, setToolRuntimeReason] = useState<string>();
  const [sessionActivity, setSessionActivity] = useState<Record<string, ChatSessionActivity["state"]>>({});
  const [sessionQuery, setSessionQuery] = useState("");
  const [expandedSubagentParents, setExpandedSubagentParents] = useState<ReadonlySet<string>>(() => new Set());
  const [exportingSessionId, setExportingSessionId] = useState<string>();
  const [deletingSessionId, setDeletingSessionId] = useState<string>();
  const [deletingAllSessions, setDeletingAllSessions] = useState(false);
  const [sessionActionsId, setSessionActionsId] = useState<string>();
  const [sessionActionsPosition, setSessionActionsPosition] = useState<ReturnType<typeof conversationActionsPosition>>();
  const [renamingSessionId, setRenamingSessionId] = useState<string>();
  const [renameDraft, setRenameDraft] = useState("");
  const [renameError, setRenameError] = useState<string>();
  const [renamingBusy, setRenamingBusy] = useState(false);
  const [archivingSessionId, setArchivingSessionId] = useState<string>();
  const [archivedGroupOpen, setArchivedGroupOpen] = useState(false);
  const [sideChatLookup, setSideChatLookup] = useState<{ engagementId: string; parentId: string; items: ChatSessionSummary[] }>();
  return {mobileListOpen, setMobileListOpen, mobileMoreOpen, setMobileMoreOpen, mobileConversationMenuOpen, setMobileConversationMenuOpen,
    fullScreen, setFullScreen, conversationPanelOpen, setConversationPanelOpen, terminalAssistantOpen, setTerminalAssistantOpen,
    chatTerminalOpen, setChatTerminalOpen, executionRefresh, setExecutionRefresh, executionCapabilities, setExecutionCapabilities,
    browserScope, setBrowserScope, browserScopeLoading, setBrowserScopeLoading, runCandidate, setRunCandidate,
    terminalCommandRequest, setTerminalCommandRequest, browserAssistantOpen, setBrowserAssistantOpen,
    browserControlsOpen, setBrowserControlsOpen, browserControlEnabled, setBrowserControlEnabled,
    terminalToolbarHost, setTerminalToolbarHost, browserActionContainer, setBrowserActionContainer,
    externalHarnessSessions, setExternalHarnessSessions, externalSessionQuery, setExternalSessionQuery,
    externalSessionsLoading, setExternalSessionsLoading, externalSessionsError, setExternalSessionsError,
    mcpServers, setMcpServers, selectedMcpIds, setSelectedMcpIds, environmentTarget, setEnvironmentTarget,
    nativeHooks, setNativeHooks, projectCatalogKey, setProjectCatalogKey, selectedHookIds, setSelectedHookIds,
    nativeHookError, setNativeHookError, commandRuntimeReady, setCommandRuntimeReady, toolRuntimeReason, setToolRuntimeReason,
    sessionActivity, setSessionActivity,
    sessionQuery, setSessionQuery, expandedSubagentParents, setExpandedSubagentParents, exportingSessionId, setExportingSessionId,
    deletingSessionId, setDeletingSessionId, deletingAllSessions, setDeletingAllSessions, sessionActionsId, setSessionActionsId,
    sessionActionsPosition, setSessionActionsPosition, renamingSessionId, setRenamingSessionId, renameDraft, setRenameDraft,
    renameError, setRenameError, renamingBusy, setRenamingBusy, archivingSessionId, setArchivingSessionId,
    archivedGroupOpen, setArchivedGroupOpen, sideChatLookup, setSideChatLookup};
}

type WorkbenchState = ReturnType<typeof useWorkbenchState>;
const ignoreSideWorkbenchChange = () => {};
const SIDE_WORKBENCH_STATE: WorkbenchState = {
  mobileListOpen: false, setMobileListOpen: ignoreSideWorkbenchChange,
  mobileMoreOpen: false, setMobileMoreOpen: ignoreSideWorkbenchChange,
  mobileConversationMenuOpen: false, setMobileConversationMenuOpen: ignoreSideWorkbenchChange,
  fullScreen: false, setFullScreen: ignoreSideWorkbenchChange,
  conversationPanelOpen: false, setConversationPanelOpen: ignoreSideWorkbenchChange,
  terminalAssistantOpen: false, setTerminalAssistantOpen: ignoreSideWorkbenchChange,
  chatTerminalOpen: false, setChatTerminalOpen: ignoreSideWorkbenchChange,
  executionRefresh: 0, setExecutionRefresh: ignoreSideWorkbenchChange,
  executionCapabilities: undefined, setExecutionCapabilities: ignoreSideWorkbenchChange,
  browserScope: undefined, setBrowserScope: ignoreSideWorkbenchChange,
  browserScopeLoading: false, setBrowserScopeLoading: ignoreSideWorkbenchChange,
  runCandidate: undefined, setRunCandidate: ignoreSideWorkbenchChange,
  terminalCommandRequest: undefined, setTerminalCommandRequest: ignoreSideWorkbenchChange,
  browserAssistantOpen: false, setBrowserAssistantOpen: ignoreSideWorkbenchChange,
  browserControlsOpen: true, setBrowserControlsOpen: ignoreSideWorkbenchChange,
  browserControlEnabled: false, setBrowserControlEnabled: ignoreSideWorkbenchChange,
  terminalToolbarHost: null, setTerminalToolbarHost: ignoreSideWorkbenchChange,
  browserActionContainer: null, setBrowserActionContainer: ignoreSideWorkbenchChange,
  externalHarnessSessions: [], setExternalHarnessSessions: ignoreSideWorkbenchChange,
  externalSessionQuery: "", setExternalSessionQuery: ignoreSideWorkbenchChange,
  externalSessionsLoading: false, setExternalSessionsLoading: ignoreSideWorkbenchChange,
  externalSessionsError: undefined, setExternalSessionsError: ignoreSideWorkbenchChange,
  mcpServers: [], setMcpServers: ignoreSideWorkbenchChange,
  selectedMcpIds: [], setSelectedMcpIds: ignoreSideWorkbenchChange,
  environmentTarget: "auto", setEnvironmentTarget: ignoreSideWorkbenchChange,
  nativeHooks: [], setNativeHooks: ignoreSideWorkbenchChange,
  projectCatalogKey: 0, setProjectCatalogKey: ignoreSideWorkbenchChange,
  selectedHookIds: [], setSelectedHookIds: ignoreSideWorkbenchChange,
  nativeHookError: undefined, setNativeHookError: ignoreSideWorkbenchChange,
  commandRuntimeReady: false, setCommandRuntimeReady: ignoreSideWorkbenchChange,
  toolRuntimeReason: undefined, setToolRuntimeReason: ignoreSideWorkbenchChange,
  sessionActivity: {}, setSessionActivity: ignoreSideWorkbenchChange,
  sessionQuery: "", setSessionQuery: ignoreSideWorkbenchChange,
  expandedSubagentParents: new Set(), setExpandedSubagentParents: ignoreSideWorkbenchChange,
  exportingSessionId: undefined, setExportingSessionId: ignoreSideWorkbenchChange,
  deletingSessionId: undefined, setDeletingSessionId: ignoreSideWorkbenchChange,
  deletingAllSessions: false, setDeletingAllSessions: ignoreSideWorkbenchChange,
  sessionActionsId: undefined, setSessionActionsId: ignoreSideWorkbenchChange,
  sessionActionsPosition: undefined, setSessionActionsPosition: ignoreSideWorkbenchChange,
  renamingSessionId: undefined, setRenamingSessionId: ignoreSideWorkbenchChange,
  renameDraft: "", setRenameDraft: ignoreSideWorkbenchChange,
  renameError: undefined, setRenameError: ignoreSideWorkbenchChange,
  renamingBusy: false, setRenamingBusy: ignoreSideWorkbenchChange,
  archivingSessionId: undefined, setArchivingSessionId: ignoreSideWorkbenchChange,
  archivedGroupOpen: false, setArchivedGroupOpen: ignoreSideWorkbenchChange,
  sideChatLookup: undefined, setSideChatLookup: ignoreSideWorkbenchChange,
};

interface WorkbenchLayoutParts {
  chatTerminalVisible: boolean;
  chatTerminalStacked: boolean;
  sideChatSplit: ReturnType<typeof useResizableSplitPane>;
  sideSize: ReturnType<typeof useResizableSidePanel>;
  chatSideVisible: boolean;
  sideCodeVisible: boolean;
  sideBrowserVisible: boolean;
  chatTerminalSize: ReturnType<typeof useResizableSidePanel>;
  conversationPanelSize: ReturnType<typeof useResizableSidePanel>;
  conversationPanelWidth: number | undefined;
  setSessionInspectorWidth: (width: number | undefined) => void;
  sessionLayoutStyle: CSSProperties;
}

/** Only the Workbench owns layout observers and persistent panel preferences. */
function WorkbenchLayout({ view, chatTerminalOpen, sideChatId, sidePanelOpen, sideView, companionExpanded, compact, hasWorkspace, conversationPanelOpen, sessionInspectorOpen, children }: {
  view: SessionView;
  chatTerminalOpen: boolean;
  sideChatId: string;
  sidePanelOpen: boolean;
  sideView?: ChatSide;
  companionExpanded: boolean;
  compact: boolean;
  hasWorkspace: boolean;
  conversationPanelOpen: boolean;
  sessionInspectorOpen: boolean;
  children: (layout: WorkbenchLayoutParts) => ReactNode;
}) {
  const [chatTerminalStacked, setChatTerminalStacked] = useState(() => window.matchMedia(BROWSER_ASSISTANT_SHEET_QUERY).matches);
  useEffect(() => {
    const query = window.matchMedia(BROWSER_ASSISTANT_SHEET_QUERY);
    const update = () => setChatTerminalStacked(query.matches);
    query.addEventListener?.("change", update);
    return () => query.removeEventListener?.("change", update);
  }, []);
  useLayoutEffect(() => {
    if (!window.matchMedia("(max-width: 760px)").matches) return;
    document.querySelector<HTMLElement>(`.session-tabs button[aria-selected="true"]`)
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [view]);
  const chatTerminalVisible = view === "chat" && chatTerminalOpen && !sidePanelOpen && !sideView && !compact && hasWorkspace;
  const chatSideVisible = view === "chat" && Boolean(sideView) && !sidePanelOpen && (!compact || sideView === "notebook") && hasWorkspace && !chatTerminalVisible;
  const sideCodeVisible = view === "chat" && Boolean(sideChatId) && sideView === "code" && hasWorkspace;
  const sideBrowserVisible = chatSideVisible && sideView === "browser";
  const sideSize = useResizableSidePanel({
    defaultWidth: 500, defaultWidthRatio: 0.5,
    enabled: chatSideVisible && !chatTerminalStacked && !companionExpanded,
    label: `Resize ${sideView ?? "companion"} panel`, maxWidth: 1100,
    minPrimaryWidth: 320, minWidth: 320, storageKey: "nebula.chat-companion.width-v2",
  });
  const sideChatSplit = useResizableSplitPane("nebula.side-chat.ratio", sidePanelOpen);
  const chatTerminalSize = useResizableSidePanel({
    defaultWidth: 500, defaultWidthRatio: 0.5,
    enabled: chatTerminalVisible && !chatTerminalStacked && !companionExpanded,
    label: "Resize terminal",
    maxWidth: 960,
    minPrimaryWidth: 320,
    minWidth: 320,
    storageKey: "nebula.chat-side-terminal.width-v2",
  });
  const [conversationPanelWidth, setConversationPanelWidth] = useState<number>();
  const [sessionInspectorWidth, setSessionInspectorWidth] = useState<number>();
  useEffect(() => {
    if (!sessionInspectorOpen) setSessionInspectorWidth(undefined);
  }, [sessionInspectorOpen]);
  const conversationPanelSize = useResizableSidePanel({
    defaultWidth: 280,
    enabled: view === "chat" && conversationPanelOpen && !compact,
    label: "Resize conversations",
    maxWidth: 520,
    minPrimaryWidth: 420 + (sessionInspectorWidth ?? 0),
    minWidth: 240,
    onWidthChange: setConversationPanelWidth,
    side: "left",
    storageKey: "nebula.conversations.width",
  });
  const sessionLayoutStyle = {
    "--conversation-panel-width": `${conversationPanelWidth ?? 280}px`,
    "--session-inspector-width": `${sessionInspectorWidth ?? 280}px`,
  } as CSSProperties;
  return children({chatTerminalVisible, chatTerminalStacked, sideChatSplit, sideSize, chatSideVisible, sideCodeVisible, sideBrowserVisible, chatTerminalSize, conversationPanelSize, conversationPanelWidth, setSessionInspectorWidth, sessionLayoutStyle});
}

function WorkbenchGuideAction({ onOpen, assistantSettingsOpen, view, refreshCatalog }: { onOpen: () => void; assistantSettingsOpen: boolean; view: SessionView; refreshCatalog: () => void }) {
  useGuideAction("open-assistant-settings", onOpen);
  useEffect(() => {
    if (assistantSettingsOpen || view === "chat") refreshCatalog();
  }, [assistantSettingsOpen, refreshCatalog, view]);
  useEffect(() => {
    window.addEventListener("focus", refreshCatalog);
    return () => window.removeEventListener("focus", refreshCatalog);
  }, [refreshCatalog]);
  return null;
}

const NO_CONTEXT: SelectionActionDraft[] = [];
const SIDE_CHAT_RESTORE_ERROR = "Could not restore this conversation's side chat. Retry from the side chat button.";

export function SessionsPage({ entry }: { entry?: WorkbenchEntryRead }) {
  const workbench = useWorkbenchState();
  return <ConversationPane workbench={workbench} entry={entry} />;
}

function SidePanelTabs({ idPrefix, sideChats, toolTabs, activeSideId, activeToolId, onSelectSideChat, onSelectTool }: { idPrefix: string; sideChats: ChatSessionSummary[]; toolTabs: SideToolTab[]; activeSideId: string; activeToolId: string; onSelectSideChat: (id: string) => void; onSelectTool: (id: string) => void }) {
  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const key = event.key;
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(key)) return;
    event.preventDefault();
    const count = sideChats.length + toolTabs.length;
    const next = key === "Home" ? 0 : key === "End" ? count - 1
      : (index + (key === "ArrowRight" ? 1 : -1) + count) % count;
    if (next >= sideChats.length) onSelectTool(toolTabs[next - sideChats.length].id);
    else onSelectSideChat(sideChats[next].id);
  };
  return <div className="side-chat-switcher">
    <div className="side-chat-tabs" role="tablist" aria-label="Side panels for this conversation">
      {sideChats.map((tab, index) => <button key={tab.id} id={`${idPrefix}-tab-${tab.id}`} type="button" role="tab" aria-selected={!activeToolId && tab.id === activeSideId} aria-controls="side-chat-transcript" tabIndex={!activeToolId && tab.id === activeSideId ? 0 : -1} title={tab.title} onClick={() => onSelectSideChat(tab.id)} onKeyDown={event => onTabKeyDown(event, index)}>{sideChatTabLabel(tab, index)}</button>)}
      {toolTabs.map((tab, index) => <button key={tab.id} id={`${idPrefix}-tool-${tab.id}`} type="button" role="tab" aria-selected={tab.id === activeToolId} aria-controls={`side-tool-content-${tab.id}`} tabIndex={tab.id === activeToolId ? 0 : -1} title={sideToolLabel(tab)} onClick={() => onSelectTool(tab.id)} onKeyDown={event => onTabKeyDown(event, sideChats.length + index)}>{sideToolLabel(tab)}</button>)}
    </div>
  </div>;
}

type SubmitQueueOptions = { paused?: boolean; first?: boolean; interrupt?: boolean; key?: string; uncertain?: boolean };
type ResentMessage = UnsentMessage & { contentBlocks: ConversationMessage["contentBlocks"] };

function ConversationPane({ workbench = SIDE_WORKBENCH_STATE, entry, embeddedSideChat = false, sideChatParentTitle, sideChatTabs = [], onSelectSideChat, onSelectToolTab, onBackToMainChat, onCloseSideChat, onShowConversations, sideChatConversationListOpen = false, onSideChatUnavailable, sideChatClosing = false, sideChatCloseError }: { workbench?: WorkbenchState; entry?: WorkbenchEntryRead; embeddedSideChat?: boolean; sideChatParentTitle?: string; sideChatTabs?: ChatSessionSummary[]; onSelectSideChat?: (id: string) => void; onSelectToolTab?: (id: string) => void; onBackToMainChat?: () => void; onCloseSideChat?: () => void; onShowConversations?: () => void; sideChatConversationListOpen?: boolean; onSideChatUnavailable?: () => void; sideChatClosing?: boolean; sideChatCloseError?: string } = {}) {
  const {mobileListOpen, setMobileListOpen, mobileMoreOpen, setMobileMoreOpen, mobileConversationMenuOpen, setMobileConversationMenuOpen,
    fullScreen, setFullScreen, conversationPanelOpen, setConversationPanelOpen, terminalAssistantOpen, setTerminalAssistantOpen,
    chatTerminalOpen, setChatTerminalOpen, executionRefresh, setExecutionRefresh, executionCapabilities, setExecutionCapabilities,
    browserScope, setBrowserScope, browserScopeLoading, setBrowserScopeLoading, runCandidate, setRunCandidate,
    terminalCommandRequest, setTerminalCommandRequest, browserAssistantOpen, setBrowserAssistantOpen,
    browserControlsOpen, setBrowserControlsOpen, browserControlEnabled, setBrowserControlEnabled,
    terminalToolbarHost, setTerminalToolbarHost, browserActionContainer, setBrowserActionContainer,
    externalHarnessSessions, setExternalHarnessSessions, externalSessionQuery, setExternalSessionQuery,
    externalSessionsLoading, setExternalSessionsLoading, externalSessionsError, setExternalSessionsError,
    mcpServers, setMcpServers, selectedMcpIds, setSelectedMcpIds, environmentTarget, setEnvironmentTarget,
    nativeHooks, setNativeHooks, projectCatalogKey, setProjectCatalogKey, selectedHookIds, setSelectedHookIds,
    nativeHookError, setNativeHookError, commandRuntimeReady, setCommandRuntimeReady, toolRuntimeReason, setToolRuntimeReason,
    sessionActivity, setSessionActivity,
    sessionQuery, setSessionQuery, expandedSubagentParents, setExpandedSubagentParents, exportingSessionId, setExportingSessionId,
    deletingSessionId, setDeletingSessionId, deletingAllSessions, setDeletingAllSessions, sessionActionsId, setSessionActionsId,
    sessionActionsPosition, setSessionActionsPosition, renamingSessionId, setRenamingSessionId, renameDraft, setRenameDraft,
    renameError, setRenameError, renamingBusy, setRenamingBusy, archivingSessionId, setArchivingSessionId,
    archivedGroupOpen, setArchivedGroupOpen, sideChatLookup, setSideChatLookup} = workbench;
  const refreshProjectCatalog = useCallback(() => setProjectCatalogKey(key => key + 1), [setProjectCatalogKey]);
  const [mcpContextMode, setMcpContextMode] = useState<"on_demand" | "always_loaded">("on_demand");
  const confirm = useConfirmation();
  const { openSetting, workbenchMoreHost } = useChrome();
  const shellOnly = isNebulaShell() && !embeddedSideChat;
  const compactLayout = useCompactLayout();
  const compact = compactLayout || shellOnly;
  const navigate = useNavigate();
  const routerLocation = useLocation();
  const [studioGoalOpen, setStudioGoalOpen] = useState(false);
  const [expandedButlerArchives, setExpandedButlerArchives] = useState<ReadonlySet<string>>(() => new Set());
  const [prioritySessionId, setPrioritySessionId] = useState<string>();
  useGuideAction("open-goal-editor", () => setStudioGoalOpen(true));
  const {
    assistantDraftNotice,
    assistantDrafts: contextPack,
    clearAssistantDraftNotice,
    clearAssistantDrafts,
    consumeAssistantDrafts,
    restoreAssistantDrafts,
    clearExecutionDraft,
    clearNoteDraft,
    executionDraft,
    noteDraft,
    removeAssistantDraft,
    requestFindingDraft,
    requestNebulaDraft,
    requestChatContext,
    registerAssistantSnapshot,
  } = useWorkbenchDrafts();
  // The pack belongs to the main chat; a side chat never sends it.
  const assistantDrafts = embeddedSideChat ? NO_CONTEXT : contextPack;
  const assistantDraftsRef = useRef(assistantDrafts);
  assistantDraftsRef.current = assistantDrafts;
  const [searchParams] = useSearchParams();
  const requestedSessionId = searchParams.get(embeddedSideChat ? "sideChat" : "session") ?? "";
  const requestedSideChatId = embeddedSideChat || shellOnly ? "" : searchParams.get("sideChat") ?? "";
  // The URL is the only authority for the Workbench view, so every control on
  // screen was rendered from the location it writes back to. Deep links that
  // omit `view` (a conversation or mission) keep the view the URL last named.
  const requestedView = sessionViewFromParam(searchParams.get("view"));
  const [lastRequestedView, setLastRequestedView] = useState<SessionView>(requestedView ?? "terminal");
  if (requestedView && requestedView !== lastRequestedView) setLastRequestedView(requestedView);
  const view = embeddedSideChat || shellOnly ? "chat" : requestedView ?? lastRequestedView;
  const [draftEditorKey, setDraftEditorKey] = useState(() => newEditorBufferId());
  const adoptEditorSession = useAdoptWorkbenchEditorSession();
  const sideView = shellOnly ? undefined : (["code", "browser", "notes", "notebook"] as const).find(candidate => candidate === searchParams.get("side"));
  const toolTabs = sideToolTabs(searchParams);
  const activeToolId = searchParams.get("panelTab") ?? "";
  const activeToolTab = toolTabs.find(tab => tab.id === activeToolId);
  const companionExpanded = (sideView !== undefined || chatTerminalOpen) && searchParams.get("companion") === "full";
  const {projectId: routeProjectId} = useParams();

  const updateSearchParams = useCallback((update: (params: URLSearchParams) => void, options?: NavigateOptions) => {
    // Async chat reads can settle after Butler switches projects. A stale
    // Workbench must not restore its project route with a relative query write.
    const pathname = window.location.pathname;
    if (!routeProjectId || pathname !== projectSurface(routeProjectId, "workbench")) return;
    const params = latestSearchParams();
    update(params);
    navigate({pathname, search: `?${params.toString()}`}, options);
  }, [routeProjectId, navigate]);
  const setView = useCallback((next: SessionView) => {
    if (shellOnly && next !== "chat") return;
    updateSearchParams(params => params.set("view", next), { replace: true });
  }, [shellOnly, updateSearchParams]);
  const openUnattachedChatView = () => updateSearchParams(params => {
    params.set("view", (sessionViewFromParam(params.get("view")) ?? view) === "browser" ? "browser" : "chat");
    params.delete(embeddedSideChat ? "sideChat" : "session");
    if (!embeddedSideChat) params.delete("sideChat");
    if (!embeddedSideChat) clearSideToolTabs(params);
    params.delete("side");
    params.delete("companion");
    params.delete("openFile");

  }, { replace: true });
  const consumedSelectionHandoff = useRef<string | null>(null);
  const clearSubmittedContext = (submitted: SelectionActionDraft[]) => {
    if (embeddedSideChat) return;
    if (assistantDraftsRef.current.some((item) => !submitted.includes(item))) {
      // More was added while the message was being checked.
      consumeAssistantDrafts(submitted);
      return;
    }
    consumedSelectionHandoff.current = latestSearchParams().get("handoff");
    clearAssistantDrafts();
  };
  const openSessionChatView = (id: string, preserveSurface = false) => {
    // Stream callbacks outlive the render that submitted the message. Preserve
    // newer navigation and cleared handoffs instead of restoring that old URL.
    updateSearchParams(params => {
      const previousId = params.get("session") ?? "";
      if (!embeddedSideChat && !previousId) {
        adoptEditorSession(editorDraftSessionKey, id);
        if (engagement) adoptNotePanelState(`${engagement.id}:${draftEditorKey}`, `${engagement.id}:${id}`);
        if (!shellOnly && params.get("side")) rememberChatSide(id, params.get("side") as ChatSide);
        if (!shellOnly && params.get("companion") === "full") rememberCompanionExpanded(id, true);
      }
      if (!embeddedSideChat) {
        const nextSide = shellOnly ? undefined : storedChatSide(id);
        if (nextSide) params.set("side", nextSide);
        else params.delete("side");
        if (nextSide && storedCompanionExpanded(id)) params.set("companion", "full");
        else params.delete("companion");
        if (previousId !== id) {
          clearSideToolTabs(params);
          params.delete("openFile");
          params.delete("openLine");
          params.delete("openFileRequest");
          params.delete("openUrl");
          params.delete("openUrlRequest");
        }
      }
      if (!preserveSurface && !embeddedSideChat) params.set("view", params.get("view") === "browser" ? "browser" : "chat");

      if (params.get("handoff") === consumedSelectionHandoff.current) params.delete("handoff");
      if (!embeddedSideChat && params.get("session") !== id) params.delete("sideChat");
      params.set(embeddedSideChat ? "sideChat" : "session", id);
    }, { replace: true });
  };
  const mobileConversationMenuRef = useRef<HTMLDivElement>(null);
  const mobileConversationActionsRef = useRef<HTMLButtonElement>(null);
  const workbenchFocusWasActive = useRef(false);
  const requestedDrawer = searchParams.get("drawer") ?? "";
  const drawerTab: "context" | "results" | "subagents" =
    requestedDrawer === "results" ? "results"
      : requestedDrawer === "subagents" ? "subagents" : "context";
  const sessionInspectorOpen = ["context", "results", "subagents"].includes(requestedDrawer);
  const setSessionInspectorOpen = (value: boolean | ((open: boolean) => boolean)) => {
    const open = typeof value === "function" ? value(sessionInspectorOpen) : value;
    updateSearchParams(next => {if(open) next.set("drawer", drawerTab); else next.delete("drawer");});
  };
  const openDrawerMessage = (id: string) => updateSearchParams(next => {next.set("message", id); if(matchMedia("(max-width: 1100px)").matches) next.delete("drawer");});
  const {
    api,
    activeOperator,
    approvals,
    assets,
    coreState,
    workspaceState,
    createObservation,
    deleteObservation,
    engagement,
    engagements,
    evidence,
    observations,
    resourceStatus,
    harnesses: workspaceHarnesses,
    refreshHarnesses,
    applyHarnessToolSharing,
    ingestKnowledgeUrlSource,
    knowledgeSources,
    libraryItems,
    providers,
    applyProviderToolSharing,
    refreshProvider,
    reverifyProvider,
    resolveApproval,
    updateProvider,
    setupStatus,
    startMission,
    uploadEvidence,
    updateObservation,
  } = useWorkspace();
  const projectHold = useProjectHold(api, engagement?.id);
  const evidenceLinkOptions = useMemo(() => evidence.map((item) => ({ id: item.id, label: item.title })), [evidence]);
  const assetLinkOptions = useMemo(() => assets.map((item) => ({ id: item.id, label: item.displayName })), [assets]);
  // The editor's IndexedDB recovery is keyed by this draft identity. Keep the
  // identity through reloads and scope it to the project workspace.
  const editorDraftStorageKey = engagement ? `nebula.editor.draft-key.${engagement.id}` : "";
  const activeEditorDraftKey = useMemo(() => editorDraftStorageKey
    ? readStorage(editorDraftStorageKey) || draftEditorKey
    : draftEditorKey, [draftEditorKey, editorDraftStorageKey]);
  const editorDraftSessionKey = engagement ? `${engagement.id}:${activeEditorDraftKey}` : activeEditorDraftKey;
  useEffect(() => {
    if (editorDraftStorageKey) writeStorage(editorDraftStorageKey, activeEditorDraftKey);
  }, [activeEditorDraftKey, editorDraftStorageKey]);
  const assistantDefaultsRef = useRef<{ projectId: string; value: AssistantDefaults } | undefined>(undefined);
  const assistantDefaultsSaveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const assistantDefaultsGenerationRef = useRef(0);
  if (engagement && assistantDefaultsRef.current?.projectId !== engagement.id) {
    assistantDefaultsRef.current = {
      projectId: engagement.id,
      value: engagement.assistantDefaults ?? emptyAssistantDefaults(),
    };
  }

  const rememberAssistantDefaults = (changes: Partial<AssistantDefaults>, requireSave = false): Promise<void> => {
    if (!api || !engagement || !Object.keys(changes).length) return Promise.resolve();
    const projectId = engagement.id;
    const current = assistantDefaultsRef.current?.projectId === projectId
      ? assistantDefaultsRef.current.value : engagement.assistantDefaults ?? emptyAssistantDefaults();
    assistantDefaultsRef.current = { projectId, value: { ...current, ...changes } };
    const generation = ++assistantDefaultsGenerationRef.current;
    const save = assistantDefaultsSaveQueueRef.current.then(() =>
      api.updateEngagementAssistantDefaults(projectId, changes));
    assistantDefaultsSaveQueueRef.current = save.then(() => undefined, () => undefined);
    return save.then((saved) => {
      if (assistantDefaultsRef.current?.projectId === projectId && assistantDefaultsGenerationRef.current === generation) {
        assistantDefaultsRef.current = { projectId, value: saved };
      }
    }).catch(async (error) => {
      if (assistantDefaultsRef.current?.projectId !== projectId || assistantDefaultsGenerationRef.current !== generation) {
        if (requireSave) throw error;
        return;
      }
      assistantDefaultsRef.current = {projectId, value: current};
      try {
        assistantDefaultsRef.current = { projectId, value: await api.getEngagementAssistantDefaults(projectId) };
      } catch (reloadError) {
        void logCaughtDiagnostic("interface.sessions.assistant_defaults_reload_failed", "Assistant defaults could not be reloaded.", reloadError, "assistant_settings");
      }
      if (requireSave) throw error;
      setAssistantSettingsError(`Could not remember this choice for new chats: ${error instanceof Error ? error.message : "try again."}`);
    });
  };
  const conversationMenuRef = useRef<HTMLDetailsElement>(null);
  const setSideView = useCallback((next?: ChatSide) => {
    updateSearchParams(params => {
      rememberChatSide(params.get("session") ?? "", next);
      rememberCompanionExpanded(params.get("session") ?? "", false);
      if (next) params.set("side", next);
      else params.delete("side");
      params.delete("companion");
      params.set("view", "chat");
    }, { replace: true });
    if (next) setChatTerminalOpen(false);
  }, [updateSearchParams, setChatTerminalOpen]);
  const setCompanionExpanded = useCallback((expanded: boolean) => {
    updateSearchParams(params => {
      rememberCompanionExpanded(params.get("session") ?? "", expanded);
      if (expanded) params.set("companion", "full");
      else params.delete("companion");
      params.set("view", "chat");
    }, { replace: true });
  }, [updateSearchParams]);

  const [sessions, setSessions] = useState<ChatSessionSummary[]>([]);
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const [sessionNextOffset, setSessionNextOffset] = useState<number>();
  const [loadingOlderSessions, setLoadingOlderSessions] = useState(false);
  const [loadingAllSessions, setLoadingAllSessions] = useState(false);
  const [bulkSelectionMode, setBulkSelectionMode] = useState(false);
  const [bulkSelectedIds, setBulkSelectedIds] = useState<Set<string>>(() => new Set());
  const [bulkAction, setBulkAction] = useState<ChatBulkAction>("archive");
  const [bulkActionBusy, setBulkActionBusy] = useState(false);
  const [bulkActionNotice, setBulkActionNotice] = useState<{ kind: "success" | "error"; text: string; error?: unknown }>();
  const [bulkLoadRetryKey, setBulkLoadRetryKey] = useState(0);
  const fullListProjectRef = useRef("");
  const activeEngagementIdRef = useRef(engagement?.id);
  activeEngagementIdRef.current = engagement?.id;
  const [sessionId, setSessionId] = useState("");
  const activeSessionIdRef = useRef(sessionId);
  activeSessionIdRef.current = sessionId;
  // Whether the chat this render shows is still the one open. An operation
  // that awaited asks this before it touches the transcript, composer or URL,
  // which may show another chat by then.
  const chatIsOpen = () => activeEngagementIdRef.current === engagement?.id && activeSessionIdRef.current === sessionId;
  // The chat open now, or none once this page was left: a Workbench opened
  // again since has its own instance, which owns the URL.
  const workbenchShownRef = useRef(true);
  useEffect(() => {
    workbenchShownRef.current = true;
    return () => { workbenchShownRef.current = false; };
  }, []);
  const openChatId = () => workbenchShownRef.current ? activeSessionIdRef.current : "";
  const attachedChatRequestRef = useRef(0);
  // The selection whose saved history was read, so an unread chat never counts as one without a message.
  const historyReadGenerationRef = useRef<number | undefined>(undefined);
  // A deep link can render the composer before its Core session is selected.
  // Keep it unavailable until the URL and active draft owner agree.
  const requestedSessionPending = Boolean(requestedSessionId && requestedSessionId !== sessionId);
  // A side chat may be rendered only beside the conversation that owns it.
  // Core is authoritative for that ownership; an unverified URL is never enough.
  const sideChatId = !embeddedSideChat && !shellOnly && requestedSessionId === sessionId
    && sideChatLookup !== undefined && sideChatLookup.engagementId === engagement?.id && sideChatLookup.parentId === sessionId
    && sideChatForConversation(sideChatLookup.items, sessionId, requestedSideChatId)?.id === requestedSideChatId
    ? requestedSideChatId : "";
  const sideChats = useMemo(() => !embeddedSideChat && sideChatLookup?.engagementId === engagement?.id && sideChatLookup?.parentId === sessionId
    ? sideChatsForConversation(sideChatLookup.items, sessionId) : [], [embeddedSideChat, engagement?.id, sessionId, sideChatLookup]);
  const sidePanelOpen = !shellOnly && view === "chat" && Boolean(sideChatId || activeToolTab);
  const [mountedTerminalProjectId, setMountedTerminalProjectId] = useState<string>();
  const [mountedEditorProjectId, setMountedEditorProjectId] = useState<string>();
  const [mountedNotebookProjectId, setMountedNotebookProjectId] = useState<string>();
  const notebookRequested = view === "notebook" || (view === "chat" && sideView === "notebook");
  const terminalRequested = view === "terminal" || (view === "chat" && chatTerminalOpen && !sidePanelOpen && !sideView && !compact);
  const editorRequested = view === "code" || sideView === "code";
  useEffect(() => {
    if (engagement && terminalRequested) setMountedTerminalProjectId(engagement.id);
  }, [engagement?.id, terminalRequested]);
  useEffect(() => {
    if (engagement && editorRequested) setMountedEditorProjectId(engagement.id);
  }, [engagement?.id, editorRequested]);
  useEffect(() => {
    if (engagement && notebookRequested) setMountedNotebookProjectId(engagement.id);
  }, [engagement?.id, notebookRequested]);
  useEffect(() => {
    const selected = sessions.find(session => session.id === sessionId);
    const parent = selected?.isSubagent ? sessions.find(session => session.id === selected.parentSessionId) : undefined;
    if (selected?.archivedAt || parent?.archivedAt) setArchivedGroupOpen(true);
    if (!selected?.isSubagent || !selected.parentSessionId) return;
    setExpandedSubagentParents(current => current.has(selected.parentSessionId!)
      ? current : new Set([...current, selected.parentSessionId!]));
  }, [sessionId, sessions]);
  const [conversationOpen, setConversationOpen] = useState(Boolean(requestedSessionId));
  const [projectSnapshot, setProjectSnapshot] = useState<"closed" | "floating" | "minimized">("closed");
  const [handoffUrl, setHandoffUrl] = useState<string>();
  const projectSnapshotButtonRef = useRef<HTMLButtonElement>(null);
  // Older links to the retired visuals tab land on the project's snapshot.
  useEffect(() => {
    if (requestedDrawer !== "visuals") return;
    setProjectSnapshot("floating");
    updateSearchParams(next => {next.delete("drawer");}, {replace: true});
  }, [requestedDrawer, updateSearchParams]);

  const [providerId, setProviderId] = useState("");
  const [runtimeKind, setRuntimeKind] = useState<"provider" | "harness">("provider");
  const harnesses = useMemo(() => workspaceHarnesses.filter(profile => profile.enabled && !profile.hold), [workspaceHarnesses]);
  // Delegation is opt-in per conversation; Core remembers the choice. A
  // harness chat also picks the provider model its subagents run on.
  const [allowSubagents, setAllowSubagents] = useState(false);
  const [allowAgentMessaging, setAllowAgentMessaging] = useState(true);
  const [subagentProviderId, setSubagentProviderId] = useState("");
  const [subagentHarnessId, setSubagentHarnessId] = useState("");
  const [subagentModel, setSubagentModel] = useState("");
  // How many subagents may run at once; undefined is no limit.
  const [subagentLimit, setSubagentLimit] = useState<number>();
  const [subagentReasoningEffort, setSubagentReasoningEffort] = useState<SubagentEffort>();

  const harnessesLoaded = resourceStatus.harnesses.state !== "loading";
  const runtimeProfilesLoading = workspaceState === "bootstrapping"
    && (!harnessesLoaded || resourceStatus.providers.state === "loading");
  // Standing tool-sharing consent lives on the runtime profile; publish the saved
  // answer to the shared catalog so later turns stop asking too.
  const rememberToolSharingRuntime = useCallback((saved: ToolSharingRuntime) => {
    if (saved.kind === "harness") {
      applyHarnessToolSharing(saved.profile);
      return;
    }
    applyProviderToolSharing(saved.profile);
  }, [applyProviderToolSharing, applyHarnessToolSharing]);
  const [harnessSessions, setHarnessSessions] = useState<HarnessSessionSummary[]>([]);
  const [harnessActivity, setHarnessActivity] = useState<HarnessSessionActivity>();
  const [harnessActivityError, setHarnessActivityError] = useState<string>();
  const [harnessProgress, setHarnessProgress] = useState<HarnessProgress>();
  const [harnessId, setHarnessId] = useState("");
  const [harnessSessionId, setHarnessSessionId] = useState("");
  const [harnessMode, setHarnessMode] = useState("");
  const [planningEnabled, setPlanningEnabled] = useState(false);
  const [taskPlans, setTaskPlans] = useState<ChatTaskPlan[]>([]);
  const [planDirectives, setPlanDirectives] = useState<ChatPlanDirective[]>([]);
  const [harnessReasoningEffort, setHarnessReasoningEffort] = useState("");
  // Provider-side reasoning level. "" means the model's own default, which is
  // what most turns want; Core remembers whatever the operator chose here.
  const [reasoningEffort, setReasoningEffort] = useState<ReasoningEffort | "">("");
  const [harnessServiceTier, setHarnessServiceTier] = useState("");
  const [harnessCyberAccessProgram, setHarnessCyberAccessProgram] = useState<"" | "standard" | "daybreakBlue" | "daybreakRed">("");
  const [harnessSkills, setHarnessSkills] = useState<HarnessSkillSummary[]>([]);
  const [harnessSkillPath, setHarnessSkillPath] = useState("");
  const [harnessSkillsLoading, setHarnessSkillsLoading] = useState(false);
  const [harnessSkillError, setHarnessSkillError] = useState<string>();
  const [skillToken, setSkillToken] = useState<HarnessSkillTokenRange>();
  const [skillMenuIndex, setSkillMenuIndex] = useState(0);
  // Hooks and skills are files the operator edits in Code or on the host; re-read them
  // when the chat or its settings come back into view instead of trusting the first load.
  const [hookExecutions, setHookExecutions] = useState<NativeHookExecution[]>([]);
  const [model, setModel] = useState("");
  const [toolCards, setToolCards] = useState<ToolLifecycleCard[]>([]);
  const [activityItems, setActivityItems] = useState<HarnessActivityItem[]>([]);
  const [harnessInteractions, setHarnessInteractions] = useState<HarnessInteraction[]>([]);
  const [historicalActivityState, setHistoricalActivityState] = useState<Record<string, "loading" | "loaded" | "failed">>({});
  const [historicalActivityErrors, setHistoricalActivityErrors] = useState<Record<string, string>>({});
  const [interactionAnswers, setInteractionAnswers] = useState<Record<string, string>>({});
  const [harnessControlBusy, setHarnessControlBusy] = useBusyInChat(sessionId);
  const [artifactInspector, setArtifactInspector] = useState<ToolLifecycleCard>();
  const [artifactQuery, setArtifactQuery] = useState("");
  const [artifactSearch, setArtifactSearch] = useState<ToolOutputSearchResult>();
  // The query the shown matches answer; a further page continues this query.
  const [artifactSearchQuery, setArtifactSearchQuery] = useState("");
  const [artifactRead, setArtifactRead] = useState<ToolOutputReadResult>();
  const artifactReadNext = artifactRead ? readContinuation(artifactRead) : undefined;
  const [artifactBusy, setArtifactBusy] = useState(false);
  const [artifactError, setArtifactError] = useState<string>();
  // Names the newest request of the open artifact panel; an older one that
  // finishes later, also for an earlier panel, is ignored.
  const artifactRequestRef = useRef(0);
  const artifactPanelRef = useRef<string | undefined>(undefined);
  artifactPanelRef.current = artifactInspector?.toolCallId;
  const beginArtifactRequest = () => {
    const request = artifactRequestRef.current += 1;
    setArtifactBusy(true); setArtifactError(undefined);
    return () => artifactRequestRef.current === request;
  };
  const [pendingResponse, setPendingResponse] = useState<PendingChatResponse>();
  const [waitingCallback, setWaitingCallback] = useState<{ turnId: string; assistantId: string; resultsUrl?: string; processId?: string; toolCallId: string; summary: string; kind?: ChatWaitKind }>();
  const [interruptedRecovery, setInterruptedRecovery] = useState<InterruptedChatRecovery>();
  const [failedProviderRecovery, setFailedProviderRecovery] = useState<FailedProviderRecovery>();
  const interruptedRevisionRef = useRef<number | undefined>(undefined);
  interruptedRevisionRef.current = interruptedRecovery?.turn.revision;
  useEffect(() => {
    if (!api || !sessionId || !interruptedRecovery) return;
    const controller = new AbortController();
    const turnId = interruptedRecovery.turn.id;
    const generation = sessionSelectionGenerationRef.current;
    // A hidden page waits; it reads again as soon as it is visible.
    startVisiblePoll({
      intervalMs: 5_000,
      immediate: false,
      signal: controller.signal,
      read: async () => {
        void api.listChatHookExecutions(turnId, controller.signal).then((items) => {
          if (!controller.signal.aborted && sessionSelectionGenerationRef.current === generation) {
            setHookExecutions((current) => sameJson(current, items) ? current : items);
          }
        }).catch((error) => {
          if (!controller.signal.aborted) void logCaughtDiagnostic(
            "interface.sessions_page.recovery_hook_refresh_failed",
            "Interrupted hook outcomes could not be refreshed.",
            error,
            "sessions_page",
          );
        });
        // Only the turn's identity and revision decide what happens next; the
        // full summary is read when the revision moved.
        await api.getPendingChatTurnStatus(sessionId, controller.signal).then(async (pending) => {
          if (controller.signal.aborted || sessionSelectionGenerationRef.current !== generation) return;
          if (!pending || pending.id !== turnId || pending.status !== "interrupted") {
            void selectSession(sessionId, false);
            return;
          }
          if (pending.revision === interruptedRevisionRef.current) return;
          const turn = await api.getPendingChatTurn(sessionId, controller.signal);
          if (controller.signal.aborted || sessionSelectionGenerationRef.current !== generation || turn?.id !== turnId) return;
          setInterruptedRecovery((current) => current?.turn.id === turn.id
            && current.turn.revision !== turn.revision
            ? { ...current, turn }
            : current);
        }).catch((error) => {
          if (!controller.signal.aborted) void logCaughtDiagnostic(
            "interface.sessions_page.recovery_refresh_failed",
            "An interrupted response could not refresh its recovery state.",
            error,
            "sessions_page",
          );
        });
      },
    });
    return () => controller.abort();
  }, [api, sessionId, interruptedRecovery?.turn.id]);
  useEffect(() => {
    if (!api || !sessionId || !waitingCallback) return;
    const pollController = new AbortController();
    const selectionGeneration = sessionSelectionGenerationRef.current;
    const request: ChatCompletionRequest = { backend: "provider", sessionId, messages: [], toolsEnabled: true };
    // The wait only needs the turn's status. A hidden page stops asking and
    // reads again as soon as it is visible.
    let resolved = false;
    startVisiblePoll({ intervalMs: 1_500, immediate: false, signal: pollController.signal, read: async () => {
      if (resolved) return "stop";
      await api.getPendingChatTurnStatus(sessionId, pollController.signal).then((pending) => {
        if (pollController.signal.aborted || pending?.status === "waiting_callback") return;
        resolved = true;
        if (sessionSelectionGenerationRef.current !== selectionGeneration) return;
        // A callback may finish before the next poll, so no pending turn remains.
        // Terminal or newly blocked turns also need their durable transcript and
        // recovery controls restored instead of following an inactive stream.
        if (!pending || pending.id !== waitingCallback.turnId
          || !["routing", "finalizing"].includes(pending.status)) {
          void selectSession(sessionId, false);
          return;
        }
        // The follow owns the viewer transport (not the poll controller, which
        // this effect aborts as soon as the callback resolves), so switching
        // conversations detaches it and its replayed events stay out of the
        // next transcript.
        const stream = beginGuardedStream({ generation: sessionSelectionGenerationRef, abort: abortRef, backend: streamBackendRef }, "provider");
        // The follower replays this turn from its first event. Replace the
        // paused snapshot before applying those events to avoid duplicate text.
        liveWorkRef.current.delete(waitingCallback.assistantId);
        liveToolCountRef.current.delete(waitingCallback.assistantId);
        setMessages((current) => current.map((message) => message.id === waitingCallback.assistantId
          ? { ...message, content: "", reasoning: "", liveWork: undefined }
          : message));
        setWaitingCallback(undefined);
        setSending(true);
        void api.followChatTurn(
          waitingCallback.turnId,
          request,
          stream.guard((streamEvent) => applyChatEvent(streamEvent, waitingCallback.assistantId, "", request)),
          stream.controller.signal,
        ).catch((error) => {
          void logCaughtDiagnostic("interface.sessions_page.callback_follow_failed", "The response could not be followed after the command posted its results.", error, "sessions_page");
          if (stream.isCurrent() && !stream.controller.signal.aborted) setChatError(streamErrorNotice(error, "Could not follow the resumed response."));
        }).finally(() => {
          stream.release();
          if (stream.isCurrent()) setSending(false);
        });
      }).catch(() => { /* diagnostic-expected: callback wait retries until Core resumes. */ });
      return resolved ? "stop" : "active";
    } });
    return () => pollController.abort();
  }, [api, sessionId, waitingCallback?.turnId]);
  const [approvalDecisionBusy, setApprovalDecisionBusy] = useState(false);
  const [resolvedApproval, setResolvedApproval] = useState<{ id: string; status: string; turnId: string; harnessTurnId?: string }>();
  // Let the transcript read finish before starting the selected chat's other reads.
  // Active-turn restoration still controls when the composer is ready.
  const [historyRequestPending, setHistoryRequestPending] = useState(false);
  const {state: authoritativeState, error: stateSyncError, refresh: refreshSessionState} = useSessionState(api ?? undefined, sessionId, coreState === "online" && !historyRequestPending);
  const pendingResponseActive = Boolean(pendingResponse && isPendingRequest(authoritativeState, pendingResponse.approval.id));
  const approvalRestorationRef = useRef<string | undefined>(undefined);
  // Cyber access chosen for a chat that has no saved session yet. Project
  // defaults never carry it, so saving a new harness must keep it here.
  const newChatCyberAccessRef = useRef<{ projectId: string; harnessId: string; model: string; program: typeof harnessCyberAccessProgram }>(undefined);
  const [messages, setMessages] = useState<ConversationMessage[]>([]);
  const [showInheritedHistory, setShowInheritedHistory] = useState(false);
  const [sideChatBusy, setSideChatBusy] = useBusyInChat(sessionId);
  const [sideChatError, setSideChatError] = useState<string>();
  useEffect(() => setShowInheritedHistory(false), [sessionId]);
  const [replacedMessages, setReplacedMessages] = useState<PersistedChatMessage[]>([]);
  const [messageEdit, setMessageEdit] = useState<MessageEdit>();
  const [draft, setDraft] = useState("");
  const sentMessages = useMemo(() => messages.filter((message) => message.role === "user" && message.content).map((message) => message.content), [messages]);
  const composerHistoryKey = useComposerHistory({ entries: sentMessages, draft, setDraft, resetKey: sessionId });
  const [queuedFollowUps, setQueuedFollowUps] = useState<ChatFollowUp[]>([]);
  const coreQueue = useChatQueue(api, sessionId, !historyRequestPending);
  const [providerGoal, setProviderGoal] = useState<ChatGoal>();
  const [liveGoalTokenEstimate, setLiveGoalTokenEstimate] = useState(0);
  const [providerGoalLoading, setProviderGoalLoading] = useState(false);
  // Nonzero while the goal read waits for the project's idle or starting worker.
  const [goalRuntimeWait, setGoalRuntimeWait] = useState(0);
  const goalLoading = providerGoalLoading || goalRuntimeWait > 0;
  const [providerGoalError, setProviderGoalError] = useState<string>();
  const [expandedContextIndex, setExpandedContextIndex] = useState<number>();
  const [contextStatus, setContextStatus] = useState<ContextStatus>();
  const [contextStatusError, setContextStatusError] = useState<string>();
  const [contextStatusLoading, setContextStatusLoading] = useState(false);
  const [contextRefreshKey, setContextRefreshKey] = useState(0);
  const [messageActionStatus, setMessageActionStatus] = useState<string>();
  const [sending, setSending] = useState(false);
  const subagentState = useChatSubagents(api, sessionId, {
    enabled: Boolean(sessionId) && !historyRequestPending,
    live: sending && allowSubagents,
  });
  const pendingSubagentApproval = subagentState.subagents.some((item) => item.status === "waiting_approval");
  const subagentResultsByMessage = useMemo(
    () => new Map(
      subagentState.subagents
        .filter((item) => item.resultMessageId)
        .map((item) => [item.resultMessageId!, item]),
    ),
    [subagentState.subagents],
  );
  const [loadingHistory, setLoadingHistory] = useState(false);
  const sideChatMeasuredIdRef = useRef("");
  const [historyBeforeId, setHistoryBeforeId] = useState<string>();
  const [hasOlderHistory, setHasOlderHistory] = useState(false);
  const [olderHistoryLoading, setOlderHistoryLoading] = useState(false);
  const [olderHistoryError, setOlderHistoryError] = useState<string>();
  // Nonzero while the open conversation waits for its project's idle or starting
  // worker; it reads again, keeping any cached messages, when the worker answers.
  const [transcriptRuntimeWait, setTranscriptRuntimeWait] = useState(0);
  const transcriptRuntimeSessionRef = useRef<string | undefined>(undefined);
  const [sideChatRuntimeWait, setSideChatRuntimeWait] = useState(0);
  const [sideChatRestoreAttempt, setSideChatRestoreAttempt] = useState(0);
  // Project catalogs (skills, hooks, command runtime, context, capabilities)
  // read once per project. A read that found the worker away re-runs them all
  // once it answers, instead of showing a discovery error.
  const [projectReadsRuntimeWait, setProjectReadsRuntimeWait] = useState(0);
  const [projectReadsEpoch, setProjectReadsEpoch] = useState(0);
  const awaitProjectReads = useCallback(() => setProjectReadsRuntimeWait(value => value || 1), []);
  useProjectRuntimeRecovery(api, projectReadsRuntimeWait, () => { setProjectReadsRuntimeWait(0); setProjectReadsEpoch(value => value + 1); });
  // Another project never inherits this one's wait for its worker.
  useEffect(() => { setProjectReadsRuntimeWait(0); }, [engagement?.id]);
  // The selection whose earlier messages are being read; another one can read its own.
  const olderHistoryReadRef = useRef<number | undefined>(undefined);
  const [sessionReadReady, setSessionReadReady] = useState(true);
  const chatPreviews = useMemo(() => new ChatPreviewCache<{
    messages: ConversationMessage[];
    toolCards: ToolLifecycleCard[];
    scrollTop: number;
    scrollHeight: number;
    followBottom: boolean;
  }>(), [api, engagement?.id]);
  const chatImagePreviews = useMemo(() => new ChatImagePreviewCache(), [api, engagement?.id]);
  const imageBuildsRef = useRef(new Map<string, {key: string; controller: AbortController}>());
  const [activeImagePreview, setActiveImagePreview] = useState<ChatImagePreview>();
  const imageRevealRef = useRef<{image: ChatImagePreview; scrollTop: number} | undefined>(undefined);
  const imageInitialScrollRef = useRef<{sessionId: string; scrollTop: number} | undefined>(undefined);
  const previewOwnerRef = useRef("");
  const restoredScrollRef = useRef<{scrollTop: number; scrollHeight: number; followBottom: boolean} | undefined>(undefined);
  useEffect(() => () => {
    imageBuildsRef.current.forEach(({controller}) => controller.abort());
    imageBuildsRef.current.clear();
    chatImagePreviews.clear();
  }, [chatImagePreviews]);
  const [reloadingConversation, setReloadingConversation] = useState(false);
  const [chatError, setChatError] = useState<unknown>();
  const [chatReconnecting, setChatReconnecting] = useState(false);
  const [assistantSettingsOpen, setAssistantSettingsOpen] = useState(false);
  const requestedAssistantSettings = searchParams.get("assistantSettings") === "open";
  useEffect(() => {
    if (!requestedAssistantSettings || embeddedSideChat || view !== "chat"
      || (requestedSessionId && (requestedSessionPending || loadingHistory || !sessionReadReady))) return;
    setAssistantSettingsOpen(true);
    updateSearchParams(params => params.delete("assistantSettings"), {replace: true});
  }, [embeddedSideChat, loadingHistory, requestedAssistantSettings, requestedSessionId, requestedSessionPending, sessionReadReady, updateSearchParams, view]);
  const [assistantSettingsStatus, setAssistantSettingsStatus] = useState("");
  const [assistantSettingsError, setAssistantSettingsError] = useState<string>();
  const [assistantSettingsBusy, setAssistantSettingsBusy] = useState(false);
  const assistantSettingsSaveRef = useRef(false);
  const assistantSettingsOwner = JSON.stringify([engagement?.id, sessionId || requestedSessionId || null]);
  const [assistantSettingsDraft, setAssistantSettingsDraft] = useState<AssistantSettingsDraft>();
  const settingsChanges = assistantSettingsDraft?.owner === assistantSettingsOwner ? assistantSettingsDraft.settings : undefined;
  useEffect(() => {
    setAssistantSettingsDraft(current => current?.owner === assistantSettingsOwner ? current : undefined);
    setAssistantSettingsError(undefined);
    setAssistantSettingsStatus("");
  }, [assistantSettingsOwner]);
  const [discoveringProviderId, setDiscoveringProviderId] = useState<string>();
  const abortRef = useRef<AbortController | undefined>(undefined);
  const streamBackendRef = useRef<ChatCompletionRequest["backend"] | undefined>(undefined);
  const activeProviderTurnIdRef = useRef<string | undefined>(undefined);
  // Provider turns whose end this page saw on a stream it followed or a stop
  // it made, and the last snapshot the follow authority acted on.
  const finishedProviderTurnsRef = useRef(new Set<string>());
  const providerFollowKeyRef = useRef("");
  useEffect(() => {
    if (runtimeKind !== "provider" || authoritativeState?.execution !== "cancelled") return;
    const activeTurnId = activeProviderTurnIdRef.current;
    if (activeTurnId && authoritativeState.turn_id && activeTurnId !== authoritativeState.turn_id) return;
    // Core is authoritative even when another tab stopped the turn or this
    // viewer missed the final stream event. Never leave a terminal turn's
    // temporary bubble presenting itself as active provider work.
    abortRef.current?.abort();
    setMessages((current) => cancelActiveAssistantMessage(current));
    setPendingResponse(undefined);
    setWaitingCallback(undefined);
    setInterruptedRecovery(undefined);
    setChatReconnecting(false);
    setSending(false);
    activeProviderTurnIdRef.current = undefined;
  }, [runtimeKind, authoritativeState?.execution, authoritativeState?.revision, authoritativeState?.turn_id]);
  const detachedStreamsRef = useRef(new WeakSet<AbortController>());
  const harnessFollowDetachRef = useRef<(() => void) | undefined>(undefined);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  useChatComposerAnchor(composerRef, (view === "chat" || view === "browser") && conversationOpen, view === "browser" && window.matchMedia(BROWSER_ASSISTANT_SHEET_QUERY).matches ? "browser-sheet" : view);
  const imageInputRef = useRef<HTMLInputElement>(null);
  const chatViewportRef = useRef<HTMLDivElement>(null);
  const chatNavigation = useChatNavigation(api ?? undefined, engagement?.id, sessionId, !historyRequestPending);
  const subagentResultMessageIds = [...subagentResultsByMessage.keys()].sort().join("\u0000");
  useEffect(() => {
    const messageId = searchParams.get("message");
    if (!messageId || loadingHistory) return;
    const index = transcriptItemIndexByMessageId.get(messageId);
    if (index !== undefined) {
      chatFollowBottomRef.current = false;
      transcriptVirtualizer.scrollToIndex(index + virtualMessageOffset, {align: "center"});
      const frame = requestAnimationFrame(() => document.getElementById(`chat-message-${messageId}`)?.focus({preventScroll: true}));
      return () => cancelAnimationFrame(frame);
    }
    if (hasOlderHistory && olderHistoryReadRef.current !== sessionSelectionGenerationRef.current) void loadOlderHistory(messageId);
  }, [searchParams, loadingHistory, messages.length, hasOlderHistory, subagentResultMessageIds]);
  const chatFollowBottomRef = useRef(true);
  const initialTailSessionRef = useRef<string | undefined>(undefined);
  const chatScrollJumpRef = useRef<"turn" | "bottom" | "reading" | null>(null);
  const chatTurnJumpMessageIdRef = useRef<string | undefined>(undefined);
  const alignCurrentTurn = () => {
    const viewport = chatViewportRef.current;
    const messageId = chatTurnJumpMessageIdRef.current;
    const itemIndex = messageId ? transcriptItemIndexByMessageId.get(messageId) : undefined;
    const item = itemIndex !== undefined ? transcriptItems[itemIndex] : undefined;
    const row = messageId && (document.getElementById(`chat-message-${messageId}`)
      ?? (item?.kind === "subagent_results" ? document.getElementById(`chat-subagent-group-${item.key}`) : null));
    if (!viewport || !row) return false;
    const top = row.getBoundingClientRect().top - viewport.getBoundingClientRect().top
      - parseFloat(getComputedStyle(viewport).paddingTop);
    if (Math.abs(top) > 2) viewport.scrollTop += top;
    return true;
  };
  const chatScrollGeometryRef = useRef<ChatScrollGeometry | undefined>(undefined);
  const chatReadingPositionRef = useRef<{sessionId: string; scrollTop: number; followBottom: boolean}>({sessionId: "", scrollTop: 0, followBottom: true});
  const conversationPanelReadingPositionRef = useRef<{sessionId: string; scrollTop: number; scrollHeight: number; followBottom: boolean} | undefined>(undefined);
  const [hasNewerMessages, setHasNewerMessages] = useState(false);
  const [hasOlderMessages, setHasOlderMessages] = useState(false);
  const chatTouchYRef = useRef<number | undefined>(undefined);
  const previousChatSendingRef = useRef(false);
  const providerGoalSettledRef = useRef(false);

  // Core advances a goal on every turn it dispatches — step, usage, elapsed
  // time and therefore its revision — so a goal read once at open is stale as
  // soon as the model works. Reading it again is what keeps the panel honest
  // and keeps an operator's Pause/Cancel from failing on a stale revision.
  const readProviderGoal = useCallback(async (signal?: AbortSignal): Promise<ChatGoal | undefined> => {
    if (!api || !sessionId) return undefined;
    try {
      const goal = await api.getChatGoal(sessionId, signal);
      if (activeSessionIdRef.current !== sessionId) return undefined;
      setProviderGoal((current) => sameJson(current, goal) ? current : goal);
      setProviderGoalError(undefined);
      return goal;
    } catch (caught) {
      if (signal?.aborted || activeSessionIdRef.current !== sessionId) return undefined; // diagnostic-expected: superseded by a newer session load
      if (caught instanceof ApiError && caught.status === 404) {
        setProviderGoal(undefined); // diagnostic-expected: this conversation has no goal yet
        return undefined;
      }
      // diagnostic-expected: the client recorded this read; the goal reads again when the project runtime answers.
      if (isProjectRuntimeUnavailable(caught)) { setGoalRuntimeWait(value => value || 1); return undefined; }
      void logCaughtDiagnostic("interface.sessions.goal_load_failed", "The conversation goal could not be loaded.", caught, "goal");
      setProviderGoalError(caught instanceof Error ? caught.message : "Goal could not be loaded.");
      return undefined;
    }
  }, [api, runtimeKind, sessionId]);

  useEffect(() => {
    if (!api || !sessionId || historyRequestPending) {
      setProviderGoal(undefined); setLiveGoalTokenEstimate(0); setProviderGoalError(undefined); setProviderGoalLoading(false); return;
    }
    const controller = new AbortController();
    setProviderGoalLoading(true); setProviderGoalError(undefined); setGoalRuntimeWait(0);
    void readProviderGoal(controller.signal).finally(() => { if (!controller.signal.aborted) setProviderGoalLoading(false); });
    return () => controller.abort();
  }, [api, historyRequestPending, readProviderGoal, runtimeKind, sessionId]);

  // A running goal changes while the model works, and again when the turn
  // ends. Both are read back so the panel's numbers and its revision track
  // Core rather than the moment the conversation was opened.
  useEffect(() => {
    if (!api || !sessionId) return;
    if (historyRequestPending || (providerGoal?.status !== "running" && !sending)) return;
    const controller = new AbortController();
    // A hidden page waits and reads the goal again as soon as it is visible.
    startVisiblePoll({
      intervalMs: GOAL_REFRESH_MS,
      immediate: false,
      signal: controller.signal,
      read: async (signal) => { await readProviderGoal(signal); },
    });
    return () => controller.abort();
  }, [api, historyRequestPending, providerGoal?.status, readProviderGoal, runtimeKind, sending, sessionId]);

  useEffect(() => {
    if (!providerGoalSettledRef.current) { providerGoalSettledRef.current = true; return; }
    if (historyRequestPending || sending || !providerGoal) return;
    const controller = new AbortController();
    void readProviderGoal(controller.signal);
    return () => controller.abort();
    // A finished turn is the moment the goal's step and usage are final.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sending]);
  const lastModelDiscoveryProviderIdRef = useRef<string | undefined>(undefined);
  const attemptedToolVerificationRef = useRef(new Set<string>());
  const runtimeDefaultEngagementRef = useRef<string | undefined>(undefined);
  const explicitNewConversationRef = useRef(false);
  const pendingSessionNavigationRef = useRef<string | undefined>(undefined);
  const chatToolsRestorationRef = useRef<string | undefined>(undefined);
  const sessionSelectionGenerationRef = useRef(0);
  const chatSwitchMeasuresRef = useRef<ChatSwitchMeasure[]>([]);
  const reconciledTerminalHarnessTurnsRef = useRef(new Set<string>());
  const reconcilingTerminalHarnessTurnsRef = useRef(new Set<string>());
  const sessionLoadAbortRef = useRef<AbortController | undefined>(undefined);
  const historicalActivityAbortRef = useRef(new Map<string, AbortController>());
  const assistantSettingsButtonRef = useRef<HTMLButtonElement>(null);
  const sideChatButtonRef = useRef<HTMLButtonElement>(null);
  const assistantSettingsPanelRef = useRef<HTMLElement>(null);
  const sessionActionsButtonRef = useRef<HTMLButtonElement>(null);
  const sessionActionsMenuRef = useRef<HTMLDivElement>(null);
  const streamDeltaRef = useRef(new Map<string, string>());
  const streamReasoningRef = useRef(new Map<string, string>());
  // The order thinking, prose and tool calls arrived in, per live assistant message.
  const liveWorkRef = useRef(new Map<string, LiveWorkSegment[]>());
  const liveToolCountRef = useRef(new Map<string, Set<string>>());
  // UTF-8 bytes a goal turn has streamed so far. Each chunk adds its own
  // length and the estimate is published with the next frame's text, so a
  // long turn costs neither a render nor a re-encode per network chunk.
  const liveGoalStreamBytesRef = useRef(0);
  const liveGoalStreamDirtyRef = useRef(false);
  const streamFrameRef = useRef<number | undefined>(undefined);
  const draftStorageKeyRef = useRef("");
  const [draftStorageNotice, setDraftStorageNotice] = useState<string>();
  const storageScope = api?.getContinuityScope();
  const scopedChatStorage = useMemo(() => chatStorageForScope(storageScope ?? {key: "unconnected", persistent: false}), [storageScope?.key]);
  const draftStore = useMemo(() => new ChatDraftStore(scopedChatStorage, setDraftStorageNotice), [scopedChatStorage]);
  // What the composer's current draft key names, and the store it was saved in.
  const draftIdentityRef = useRef<ChatDraftIdentity | undefined>(undefined);
  const draftStoreRef = useRef(draftStore);
  const lastPersistentDraftScopeRef = useRef<string | undefined>(undefined);
  // The chat this composer's own first send just named, or a failed first
  // send just gave up; only the next key change may use them.
  const draftNamedSessionRef = useRef<string | undefined>(undefined);
  const draftAbandonedSessionRef = useRef<string | undefined>(undefined);
  const followUpStorageKeyRef = useRef("");
  const followUpAutoDrainRef = useRef(false);
  const followUpDrainIdRef = useRef<string | undefined>(undefined);
  const inheritedMessageCount = embeddedSideChat
    ? sessions.find(item => item.id === sessionId)?.inheritedMessageCount
      ?? (hasOlderHistory ? undefined : messages.filter(message => message.sourceMessageId).length)
    : 0;
  const visibleMessages = useMemo(() => embeddedSideChat && !showInheritedHistory
    ? messages.filter(message => !message.sourceMessageId)
    : messages, [embeddedSideChat, messages, showInheritedHistory]);
  const {items: transcriptItems, indexByMessageId: transcriptItemIndexByMessageId} = useMemo(
    () => groupSubagentTranscriptMessages(visibleMessages, new Set(subagentResultsByMessage.keys())),
    [visibleMessages, subagentResultMessageIds],
  );
  useLayoutEffect(() => {
    chatScrollGeometryRef.current = undefined;
    chatScrollJumpRef.current = null;
    chatTurnJumpMessageIdRef.current = undefined;
    const position = restoredScrollRef.current;
    chatFollowBottomRef.current = position?.followBottom ?? true;
    setHasNewerMessages(!chatFollowBottomRef.current);
    setHasOlderMessages(false);
    if (!position) return;
    const restore = () => {
      chatFollowBottomRef.current = position.followBottom;
      setHasNewerMessages(!position.followBottom);
      if (chatViewportRef.current && !position.followBottom) {
        const viewport = chatViewportRef.current;
        const imageTop = activeImagePreview
          ? position.scrollTop / Math.max(1, position.scrollHeight - viewport.clientHeight)
            * Math.max(0, activeImagePreview.height - viewport.clientHeight)
          : position.scrollTop;
        viewport.scrollTop = imageTop;
        if (activeImagePreview) imageInitialScrollRef.current = {sessionId, scrollTop: viewport.scrollTop};
        if (!activeImagePreview) transcriptVirtualizer.scrollToOffset(position.scrollTop);
      }
      setHasOlderMessages((chatViewportRef.current?.scrollTop ?? 0) > 24);
    };
    restore();
    const frame = requestAnimationFrame(restore);
    return () => cancelAnimationFrame(frame);
  }, [conversationOpen, sessionId, activeImagePreview]);
  useLayoutEffect(() => {
    const runStarted = sending && !previousChatSendingRef.current;
    previousChatSendingRef.current = sending;
    if (runStarted) chatFollowBottomRef.current = true;
    if ((view !== "chat" && view !== "browser") || !conversationOpen || !chatFollowBottomRef.current) return;
    const viewport = chatViewportRef.current;
    if (!viewport) return;
    const scrollToLatest = () => {
      if (chatFollowBottomRef.current) viewport.scrollTop = viewport.scrollHeight;
    };
    scrollToLatest();
    const frame = globalThis.requestAnimationFrame?.(scrollToLatest);
    return () => {
      if (frame !== undefined) globalThis.cancelAnimationFrame?.(frame);
    };
  }, [conversationOpen, loadingHistory, messages, sending, sessionId, view]);
  useEffect(() => {
    if (!import.meta.env.DEV || (view !== "chat" && view !== "browser") || !conversationOpen || !chatViewportRef.current) return;
    return attachChatScrollTrace(chatViewportRef.current);
  }, [conversationOpen, sessionId, view]);
  const activityItemsByAssistantId = useMemo(
    () => groupByAssistantId(activityItems.filter(shouldShowActivityItem)),
    [activityItems],
  );
  const toolCardsByAssistantId = useMemo(
    () => groupByAssistantId(toolCards),
    [toolCards],
  );
  useLayoutEffect(() => {
    const ids = new Set(messages.map((message) => message.id));
    chatSwitchMeasuresRef.current = chatSwitchMeasuresRef.current.filter((measure) => {
      if (measure.generation !== sessionSelectionGenerationRef.current || measure.sessionId !== sessionId) return false;
      if (!measure.expectedMessageIds.every((id) => ids.has(id))) return true;
      finishChatSwitchMeasure(measure.phase);
      return false;
    });
  }, [messages, sessionId]);
  useLayoutEffect(() => {
    if (!embeddedSideChat || !sessionId || sessionId !== requestedSessionId || loadingHistory || !sessionReadReady
      || sideChatMeasuredIdRef.current === sessionId) return;
    sideChatMeasuredIdRef.current = sessionId;
    if (!performance.getEntriesByName("nebula.side_chat.open_start", "mark").length) return;
    performance.mark("nebula.side_chat.ready");
    performance.measure("nebula.side_chat.open", "nebula.side_chat.open_start", "nebula.side_chat.ready");
  }, [embeddedSideChat, loadingHistory, requestedSessionId, sessionId, sessionReadReady]);
  const activeDraftStorageKey = engagement
    ? chatDraftStorageKey(engagement.id, sessionId || undefined, storageScope?.key)
    : "";
  const activeDraftIdentity: ChatDraftIdentity | undefined = engagement
    ? { scope: storageScope?.key ?? "unscoped", persistent: Boolean(storageScope?.persistent), engagementId: engagement.id, sessionId: sessionId || "" }
    : undefined;
  const activeFollowUpStorageKey = engagement
    ? chatFollowUpStorageKey(engagement.id, sessionId || undefined, storageScope?.key)
    : "";
  const submissionsRef = useRef(new Set<string>());
  const shownSubmissionsRef = useRef<Array<() => void>>([]);
  const [, renderSubmission] = useReducer((count: number) => count + 1, 0);
  const submittingMessage = submissionsRef.current.has(activeDraftStorageKey);
  useEffect(() => { shownSubmissionsRef.current.splice(0).forEach((release) => release()); });
  const imageDrafts = useChatImageDrafts(activeDraftStorageKey);
  const pendingImages = imageDrafts.images;
  const uploadingImage = imageDrafts.uploading;
  useEffect(() => {
    if (!activeDraftStorageKey || draftStorageKeyRef.current !== activeDraftStorageKey) return;
    draftStore.write(activeDraftStorageKey, draft);
  }, [activeDraftStorageKey, draft, draftStore]);
  useEffect(() => {
    const previousKey = draftStorageKeyRef.current;
    const previousStore = draftStoreRef.current;
    const previous = draftIdentityRef.current;
    const next = activeDraftIdentity;
    let nextDraft = activeDraftStorageKey ? draftStore.read(activeDraftStorageKey) : "";
    let carried = false;
    if (previousKey && previousKey !== activeDraftStorageKey) {
      const sameChat = draftFollowsKeyChange(previous, next, {
        lastPersistentScope: lastPersistentDraftScopeRef.current,
        namedSessionId: draftNamedSessionRef.current,
        abandonedSessionId: draftAbandonedSessionRef.current,
      });
      if (sameChat) imageDrafts.move(previousKey, activeDraftStorageKey);
      carried = Boolean(draft) && sameChat;
      if (carried) {
        // The same conversation was re-keyed while it loaded: the text being
        // typed stays in the composer and is saved under the new key. A new
        // chat's key gives it up, so it never reappears in the next new chat.
        if (previous?.sessionId !== next?.sessionId) previousStore.clear(previousKey);
        draftStore.write(activeDraftStorageKey, draft);
        nextDraft = draft;
      } else {
        // Saved in the store that owns the old key, never in the new scope's.
        previousStore.write(previousKey, draft);
      }
      draftNamedSessionRef.current = undefined;
      draftAbandonedSessionRef.current = undefined;
    }
    if (next?.persistent) lastPersistentDraftScopeRef.current = next.scope;
    draftStorageKeyRef.current = activeDraftStorageKey;
    draftStoreRef.current = draftStore;
    draftIdentityRef.current = next;
    setDraft(nextDraft);
    if (!carried) {
      setSkillToken(undefined);
      setHarnessSkillPath("");
    }
  // The outgoing draft is intentionally captured at the identity boundary.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeDraftStorageKey, draftStore]);
  useEffect(() => {
    if (!activeFollowUpStorageKey || followUpStorageKeyRef.current !== activeFollowUpStorageKey) return;
    if (!writeChatFollowUps(scopedChatStorage, activeFollowUpStorageKey, queuedFollowUps)) {
      setDraftStorageNotice("Queued drafts could not be saved on this device. Keep this window open or copy the text before closing it.");
    }
  }, [activeFollowUpStorageKey, queuedFollowUps]);
  useEffect(() => {
    const previousKey = followUpStorageKeyRef.current;
    let recovered = activeFollowUpStorageKey ? readChatFollowUps(scopedChatStorage, activeFollowUpStorageKey) : [];
    const movingFromUnattachedConversation = bindsUnattachedFollowUps(previousKey, activeFollowUpStorageKey,
      engagement ? chatFollowUpStorageKey(engagement.id, undefined, storageScope?.key) : "");
    if (movingFromUnattachedConversation) {
      const unattached = readChatFollowUps(scopedChatStorage, previousKey);
      if (unattached.length) {
        recovered = [...recovered, ...unattached]
          .sort((left, right) => left.createdAt.localeCompare(right.createdAt))
          .slice(0, maxChatFollowUps());
        if (writeChatFollowUps(scopedChatStorage, activeFollowUpStorageKey, recovered)) clearChatFollowUps(scopedChatStorage, previousKey);
      }
    }
    followUpStorageKeyRef.current = activeFollowUpStorageKey;
    setQueuedFollowUps(recovered);
    if (activeFollowUpStorageKey !== previousKey && !movingFromUnattachedConversation) {
      // Queued items recovered after navigation or reload require an explicit
      // operator action. Only items accepted during this mounted active turn
      // are drained automatically.
      followUpAutoDrainRef.current = false;
      followUpDrainIdRef.current = undefined;
    }
  }, [activeFollowUpStorageKey]);
  const savedConversations = useMemo(() => sessions.filter(session => !session.isSideChat), [sessions]);
  const hasChildProjects = useMemo(() => Boolean(engagement && engagements?.some(project => project.parentEngagementId === engagement.id)), [engagements, engagement]);
  const [linkedChatMatches, setLinkedChatMatches] = useState(false);
  useEffect(() => {
    if (!sessionId) return;
    const byId = new Map(savedConversations.map(item => [item.id, item]));
    const selected = byId.get(sessionId);
    if (!selected) return;
    const owners: string[] = [];
    const parent = selected.isSubagent && selected.parentSessionId ? byId.get(selected.parentSessionId) : undefined;
    if (parent) owners.push(parent.id);
    const butlerChild = selected.isButlerInitiated ? selected : parent?.isButlerInitiated ? parent : undefined;
    if (butlerChild) {
      const opener = isButlerCaseChat(butlerChild) && butlerChild.parentSessionId ? byId.get(butlerChild.parentSessionId) : undefined;
      const isButler = (item: ChatSessionSummary) => item.engagementId === butlerChild.engagementId && isProjectButlerChat(item);
      const butler = (opener && isProjectButlerChat(opener) ? opener : undefined)
        ?? savedConversations.find(item => isButler(item) && !item.archivedAt)
        ?? savedConversations.find(isButler);
      if (butler) {
        owners.push(butler.id);
        if (butlerChild.archivedAt) setExpandedButlerArchives(current => current.has(butler.id) ? current : new Set([...current, butler.id]));
      }
    }
    if (owners.length) setExpandedSubagentParents(current => {
      if (owners.every(id => current.has(id))) return current;
      return new Set([...current, ...owners]);
    });
  }, [sessionId, savedConversations, setExpandedSubagentParents]);
  // A Butler case chat whose case needs the operator lists as waiting for them.
  const listActivity = useMemo(() => sidebarActivity(savedConversations, sessionActivity), [savedConversations, sessionActivity]);
  const sidebarConversations = useMemo(() => groupSidebarConversations(
    savedConversations, listActivity, sessionQuery, expandedSubagentParents, Date.now(), expandedButlerArchives,
  ), [savedConversations, listActivity, sessionQuery, expandedSubagentParents, expandedButlerArchives]);
  const bulkMatches = useMemo(() => savedConversations.filter(session => conversationMatchesSearch(session, sessionQuery)), [savedConversations, sessionQuery]);
  const bulkListReady = fullListProjectRef.current === engagement?.id && !loadingAllSessions;
  const activeArchivedSession = sessionId ? sessions.find((item) => item.id === sessionId && item.archivedAt) : undefined;
  // A chat hold covers its chat and the subagent and goal-child chats under it, never a fork or side chat.
  const chatHoldOf = (id: string | undefined): ChatHold | undefined => chatHoldFor(projectHold.chatHolds, id, (current) => {
    const item = sessions.find((entry) => entry.id === current);
    return item?.parentSessionId && !item.forkedFromMessageId && !item.isSideChat ? item.parentSessionId : undefined;
  });
  const activeChatHold = projectHold.held ? undefined : chatHoldOf(sessionId);
  const activeChatSession = sessionId ? sessions.find((item) => item.id === sessionId) : undefined;
  const pendingRuntimeSwitch = activeChatSession?.pendingRuntimeSwitch;
  useEffect(() => {
    if (!api || !sessionId || pendingRuntimeSwitch?.status !== "waiting_for_idle") return;
    const controller = new AbortController();
    let reading = false;
    const refresh = async () => {
      if (reading) return;
      reading = true;
      try {
        const saved = await api.getChatSession(sessionId, controller.signal);
        if (controller.signal.aborted) return;
        setSessions(items => items.map(item => item.id === saved.id ? saved : item));
        if (!saved.pendingRuntimeSwitch) {
          setRuntimeKind(saved.backend);
          setProviderId(saved.providerId ?? "");
          setHarnessId(saved.harnessProfileId ?? "");
          setHarnessSessionId(saved.harnessSessionId ?? "");
          setModel(saved.model ?? "");
          setHarnessMode(saved.assistantConfig?.harnessMode ?? "");
        }
        if (saved.pendingRuntimeSwitch?.status !== "waiting_for_idle") {
          const status = saved.pendingRuntimeSwitch
            ? "Review the saved runtime selection."
            : "Assistant settings saved. Applies to your next message.";
          setAssistantSettingsStatus(current => current === "Saved · applies after current work." ? status : current);
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          void logCaughtDiagnostic("interface.sessions.runtime_switch_refresh_failed", "The pending runtime switch could not be refreshed.", error, "assistant_settings");
        }
      } finally { reading = false; }
    };
    const timer = window.setInterval(() => void refresh(), 1000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [api, sessionId, pendingRuntimeSwitch?.id, pendingRuntimeSwitch?.status]);

  // A saved provider chat is bound by Core. Local picker state can still have
  // the former harness model while an asynchronous session refresh settles.
  const boundProviderSession = runtimeKind === "provider" && activeChatSession?.backend === "provider"
    ? activeChatSession : undefined;
  const runtimeProviderId = boundProviderSession?.providerId ?? providerId;
  const runtimeModel = boundProviderSession?.model ?? model;
  useEffect(() => {
    if (!api || !sessionId || historyRequestPending) return;
    const controller = new AbortController();
    const refreshPlans = () => {
      if (document.visibilityState === "hidden") return;
      void api.getChatTaskPlans(sessionId, controller.signal).then(result => {
        if (!controller.signal.aborted) {
          setTaskPlans(current => sameJson(current, result.plans) ? current : result.plans);
          setPlanDirectives(current => sameJson(current, result.directives) ? current : result.directives);
        }
      }).catch(error => {
        // diagnostic-expected: an idle project answers later; the next read shows its plans.
        if (isProjectRuntimeUnavailable(error)) return;
        if (!controller.signal.aborted) void logCaughtDiagnostic("interface.chat.task_plans_refresh_failed", "Task plan activity could not be refreshed.", error, "chat-planning");
      });
    };
    refreshPlans();
    const interval = window.setInterval(refreshPlans, 10_000);
    window.addEventListener("focus", refreshPlans);
    return () => { controller.abort(); window.clearInterval(interval); window.removeEventListener("focus", refreshPlans); };
  }, [api, historyRequestPending, sessionId]);
  const notebookPath = view === "chat" && sideView === "notebook" && activeChatSession?.notebookPath
    ? activeChatSession.notebookPath : searchParams.get("notebook") ?? undefined;
  const chooseNotebookPath = useCallback((next: string) => updateSearchParams(params => { if (next) params.set("notebook", next); else params.delete("notebook"); }, {replace: true}), [updateSearchParams]);
  const pinNotebook = async (next: string | null) => {
    if (!api || !sessionId) throw new Error("Save a conversation before pinning a notebook beside it.");
    const current = await api.getChatSession(sessionId);
    const saved = await api.pinChatNotebook(sessionId, next, current.revision);
    setSessions(items => items.map(item => item.id === saved.id ? saved : item));
    if (next && workbenchShownRef.current && chatIsOpen()) chooseNotebookPath(next);
  };
  useEffect(() => {
    if (!activeChatSession) return;
    const next = activeChatSession.assistantConfig;
    setPlanningEnabled(next?.planningEnabled ?? activeChatSession.planningEnabled === true);
    setAllowAgentMessaging(next?.allowAgentMessaging ?? activeChatSession.allowAgentMessaging === true);
    setAllowSubagents(next?.allowSubagents ?? activeChatSession.allowSubagents === true);
    setSubagentProviderId(next?.subagentProviderId ?? activeChatSession.subagentProviderId ?? "");
    setSubagentHarnessId(next?.subagentHarnessProfileId ?? activeChatSession.subagentHarnessId ?? "");
    setSubagentModel(next?.subagentModel ?? activeChatSession.subagentModel ?? "");
    setSubagentLimit(next?.maxActiveSubagents ?? activeChatSession.subagentLimit);
    setSubagentReasoningEffort(next?.subagentReasoningEffort ?? activeChatSession.subagentReasoningEffort);
    setSelectedMcpIds(next?.mcpServerIds ?? activeChatSession.mcpServerIds);
    setMcpContextMode(next?.mcpContextMode ?? activeChatSession.mcpContextMode ?? "on_demand");
    setSelectedHookIds(next?.hookIds ?? activeChatSession.hookIds);
    if ((next?.backend ?? activeChatSession.backend) === "provider") {
      setReasoningEffort(next?.reasoningEffort ?? activeChatSession.reasoningEffort ?? "");
    }
  }, [activeChatSession?.id, activeChatSession?.revision]);
  const activeContextStatus = contextStatus?.ownerId === sessionId ? contextStatus : undefined;
  const contextPercent = contextUsePercent(activeContextStatus);
  const enabledProviders = useMemo(() => providers.filter((provider) => provider.enabled && !provider.hold), [providers]);
  const selectedProvider = enabledProviders.find((provider) => provider.id === runtimeProviderId);
  const selectedHarness = harnesses.find((harness) => harness.id === harnessId);
  const runtimeReady = !runtimeProfilesLoading && (runtimeKind === "provider" ? Boolean(selectedProvider) : Boolean(selectedHarness));
  useEffect(() => {
    if (embeddedSideChat || !engagement || !runtimeReady) return;
    registerAssistantSnapshot({
      engagementId: engagement.id, sessionId: sessionId || undefined,
      backend: runtimeKind, providerId: runtimeKind === "provider" ? runtimeProviderId : undefined,
      harnessProfileId: runtimeKind === "harness" ? harnessId : undefined, model: runtimeModel.trim(),
      includeKnowledge: false,
    });
  }, [embeddedSideChat, engagement?.id, sessionId, runtimeKind, runtimeProviderId, harnessId, runtimeModel, runtimeReady, registerAssistantSnapshot]);
  const selectedHarnessSkill = harnessSkills.find((skill) => skill.path === harnessSkillPath);
  const matchingHarnessSkills = useMemo(() => {
    const query = skillToken?.query.toLocaleLowerCase() ?? "";
    return harnessSkills.filter((skill) => skill.name.toLocaleLowerCase().includes(query));
  }, [harnessSkills, skillToken?.query]);
  const selectedHarnessSession = harnessSessions.find((item) => item.id === harnessSessionId);
  const selectedHarnessModelOptions = (selectedHarness?.modelOptions ?? []).find((item) => item.model === model);
  const settingsBackend = settingsChanges?.backend ?? runtimeKind;
  const settingsProfileId = settingsChanges?.profileId ?? (settingsBackend === "provider" ? runtimeProviderId : harnessId);
  const settingsModel = settingsChanges?.model ?? (settingsBackend === "provider" ? runtimeModel : model);
  const settingsProvider = enabledProviders.find(item => item.id === settingsProfileId && settingsBackend === "provider");
  const settingsHarness = harnesses.find(item => item.id === settingsProfileId && settingsBackend === "harness");
  const settingsHarnessSession = settingsChanges?.harnessSessionId ?? harnessSessionId;
  const settingsHarnessModel = settingsHarness?.modelOptions?.find(item => item.model === settingsModel);
  const settingsHarnessModels = [...new Set([...(settingsHarness?.models ?? []), ...(settingsModel ? [settingsModel] : [])])];
  const settingsHarnessEfforts = settingsHarnessModel?.reasoningEfforts ?? [];
  const settingsHarnessTiers = settingsHarnessModel?.serviceTiers ?? [];
  const settingsCyberPrograms = settingsHarness?.kind === "codex_app_server" ? settingsHarnessModel?.cyberAccessPrograms : undefined;
  const settingsReasoningEffort = settingsChanges?.reasoningEffort === undefined ? reasoningEffort : settingsChanges.reasoningEffort ?? "";
  const settingsHarnessEffort = settingsChanges?.harnessReasoningEffort === undefined ? harnessReasoningEffort : settingsChanges.harnessReasoningEffort ?? "";
  const settingsHarnessSpeed = settingsChanges?.harnessServiceTier === undefined ? harnessServiceTier : settingsChanges.harnessServiceTier ?? "";
  const settingsHarnessMode = settingsChanges?.harnessMode === undefined ? harnessMode : settingsChanges.harnessMode ?? "";
  const settingsCyberAccess = settingsChanges?.harnessCyberAccessProgram ?? (harnessCyberAccessProgram || "automatic");
  const settingsPlanning = settingsChanges?.planningEnabled ?? planningEnabled;
  const settingsAgentMessaging = settingsChanges?.allowAgentMessaging ?? allowAgentMessaging;
  const settingsMcpIds = settingsChanges?.mcpServerIds ?? selectedMcpIds;
  const settingsExcludedMcpIds = settingsChanges?.excludedMcpServerIds ?? activeChatSession?.assistantConfig?.excludedMcpServerIds ?? [];
  const settingsHookIds = settingsChanges?.hookIds ?? selectedHookIds;
  const settingsMcpMode = settingsChanges?.mcpContextMode ?? mcpContextMode;
  const settingsSubagents = {
    enabled: settingsChanges?.allowSubagents ?? allowSubagents,
    providerId: settingsChanges?.subagentProviderId === undefined ? subagentProviderId : settingsChanges.subagentProviderId ?? "",
    harnessId: settingsChanges?.subagentHarnessProfileId === undefined ? subagentHarnessId : settingsChanges.subagentHarnessProfileId ?? "",
    model: settingsChanges?.subagentModel === undefined ? subagentModel : settingsChanges.subagentModel ?? "",
    limit: settingsChanges?.maxActiveSubagents === undefined ? subagentLimit : settingsChanges.maxActiveSubagents ?? undefined,
    reasoningEffort: settingsChanges?.subagentReasoningEffort === undefined ? subagentReasoningEffort : settingsChanges.subagentReasoningEffort ?? undefined,
  };
  const settingsDisabled = assistantSettingsBusy || Boolean(activeChatSession?.archivedAt || activeChatSession?.isSideChat || requestedSessionPending);
  const providerIsLocal = selectedProvider?.kind === "local" || selectedProvider?.privacy === "local_only";
  const imageInputEnabled = runtimeKind === "provider"
    ? Boolean(selectedProvider?.capabilities.includes("vision"))
    : Boolean(selectedHarnessModelOptions?.imageInput);
  const harnessIsLocal = selectedHarness?.localOnly === true;
  const runtimePermitsKnowledge = runtimeKind === "harness"
    ? harnessIsLocal || selectedHarness?.permitsSensitiveData === true
    : providerIsLocal || selectedProvider?.permitsSensitiveData === true;
  const knowledgeItemCount = knowledgeSources.length + libraryItems.length;
  const canUseKnowledge = Boolean(knowledgeItemCount > 0 && runtimePermitsKnowledge);
  const modelVerification = providerModelVerification(selectedProvider, runtimeModel);
  const modelVerified = modelVerification?.status === "verified";
  const subagentProvider = enabledProviders.find((provider) => provider.id === subagentProviderId);
  const subagentModelVerification = providerModelVerification(subagentProvider, subagentModel);
  const subagentHarness = harnesses.find((harness) => harness.id === subagentHarnessId && harness.enabled && !harness.hold);
  // Only a checked model can run subagents; Core refuses anything else.
  const harnessSubagentsReady = Boolean(
    allowSubagents && subagentModel && (
      subagentHarness
        ? (subagentHarness.models.length === 0 || subagentHarness.models.includes(subagentModel))
        : subagentProvider && subagentModelVerification?.status === "verified"
    ),
  );
  const commandRuntimeAvailable = Boolean(modelVerified && commandRuntimeReady && !toolRuntimeReason);
  const defaultRuntime = useMemo(
    () => defaultModelRuntime(enabledProviders, harnesses),
    [enabledProviders, harnesses],
  );

  const applyDefaultRuntime = () => {
    const currentDefaults = assistantDefaultsRef.current;
    const saved = currentDefaults && engagement && currentDefaults.projectId === engagement.id
      ? currentDefaults.value : engagement?.assistantDefaults ?? emptyAssistantDefaults();
    const runtime = preferredAssistantRuntime(saved, enabledProviders, harnesses);
    if (!runtime) return false;
    setRuntimeKind(runtime.kind);
    setModel(runtime.model);
    setHarnessSessionId("");
    setSelectedMcpIds(saved.mcpServerIds);
    setMcpContextMode(saved.mcpContextMode ?? "on_demand");
    setSelectedHookIds(saved.hookIds);
    setReasoningEffort(saved.reasoningEffort ?? "");
    setHarnessReasoningEffort(saved.harnessReasoningEffort ?? "");
    setHarnessServiceTier(saved.harnessServiceTier ?? "");
    setHarnessCyberAccessProgram("");
    newChatCyberAccessRef.current = undefined;
    setHarnessMode(saved.harnessMode ?? "");
    setPlanningEnabled(false);
    setAllowSubagents(saved.allowSubagents);
    setSubagentProviderId(saved.subagentProviderId ?? "");
    setSubagentHarnessId(saved.subagentHarnessId ?? "");
    setSubagentModel(saved.subagentModel ?? "");
    setSubagentLimit(saved.maxActiveSubagents ?? undefined);
    setSubagentReasoningEffort(saved.subagentReasoningEffort ?? undefined);
    setAllowAgentMessaging(saved.allowAgentMessaging);
    if (runtime.kind === "harness") setHarnessId(runtime.id);
    else setProviderId(runtime.id);
    return true;
  };

  const detachActiveChatStream = () => {
    setChatReconnecting(false);
    // A turn can be known without a stream (its viewer ended, or a decision
    // was only recorded). Kept here, the next chat's Stop would cancel it.
    activeProviderTurnIdRef.current = undefined;
    const controller = abortRef.current;
    if (!detachChatStream(
      controller,
      streamBackendRef.current,
      detachedStreamsRef.current,
    )) return false;
    abortRef.current = undefined;
    streamBackendRef.current = undefined;
    return true;
  };
  const commandRuntimeReason = !modelVerified
    ? runtimeModel ? `Tool calling is unverified for ${runtimeModel}.` : "Select a model to verify tool calling."
    : toolRuntimeReason ?? (!commandRuntimeReady ? "The command runtime is not ready." : undefined);
  const canUseTools = commandRuntimeAvailable;
  const commandRuntimeUnavailableReason = commandRuntimeReason;

  useEffect(() => {
    if (!fullScreen && !mobileMoreOpen) return;
    const exitFullScreen = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || (event.target instanceof Element && event.target.closest('[role="dialog"]'))) return;
      event.preventDefault();
      if (mobileMoreOpen) setMobileMoreOpen(false);
      else setFullScreen(false);
    };
    window.addEventListener("keydown", exitFullScreen);
    return () => window.removeEventListener("keydown", exitFullScreen);
  }, [fullScreen, mobileMoreOpen]);

  useEffect(() => {
    if (embeddedSideChat) return;
    const workbenchFocused = fullScreen && focusedWorkbenchViews.has(view);
    let frame = 0;
    if (workbenchFocused) {
      document.documentElement.dataset.nebulaWorkbenchFocus = "true";
      frame = requestAnimationFrame(() => document.querySelector<HTMLButtonElement>(
        ".sessions-page.workbench-focus .workbench-full-screen-toggle"
      )?.focus({ preventScroll: true }));
    } else {
      delete document.documentElement.dataset.nebulaWorkbenchFocus;
      if (workbenchFocusWasActive.current) frame = requestAnimationFrame(() => {
        const selector = window.matchMedia("(max-width: 760px)").matches
          ? 'button[aria-label="More workbench views"], .mobile-workbench-focus button[aria-label="Full screen"]'
          : 'button[aria-label="Full screen"]';
        [...document.querySelectorAll<HTMLButtonElement>(selector)]
          .find((button) => button.getClientRects().length > 0 && getComputedStyle(button).visibility !== "hidden")?.focus({ preventScroll: true });
      });
    }
    workbenchFocusWasActive.current = workbenchFocused;
    return () => { cancelAnimationFrame(frame); delete document.documentElement.dataset.nebulaWorkbenchFocus; };
  }, [embeddedSideChat, fullScreen, view]);

  useEffect(() => {
    if (!mobileConversationMenuOpen && !mobileListOpen) return;
    const closeOnOutsidePointer = (event: PointerEvent) => {
      if (!mobileConversationMenuOpen || !(event.target instanceof Node) || mobileConversationMenuRef.current?.contains(event.target)) return;
      setMobileConversationMenuOpen(false);
    };
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (mobileConversationMenuOpen) {
        setMobileConversationMenuOpen(false);
        return;
      }
      // Rename fields, row menus and confirmations inside the drawer own their Escape.
      if (event.target instanceof Element && event.target.closest("input, textarea, [role=menu], [role=dialog]")) return;
      if (compact) setMobileListOpen(false);
    };
    document.addEventListener("pointerdown", closeOnOutsidePointer);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOnOutsidePointer);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [compact, mobileConversationMenuOpen, mobileListOpen]);


  useEffect(() => {
    if (embeddedSideChat || runtimeKind !== "provider" || coreState !== "online" || (view !== "chat" && view !== "browser") || !selectedProvider || !runtimeModel.trim() || modelVerification) return;
    const key = `${selectedProvider.id}:${runtimeModel.trim()}`;
    if (attemptedToolVerificationRef.current.has(key)) return;
    attemptedToolVerificationRef.current.add(key);
    void reverifyProvider(selectedProvider.id, runtimeModel).catch((caughtError) => { void logCaughtDiagnostic("interface.sessions_page.caught_failure_01", "A handled interface operation failed.", caughtError, "sessions_page"); return undefined; });
  }, [coreState, embeddedSideChat, runtimeModel, modelVerification, reverifyProvider, runtimeKind, selectedProvider, view]);

  useEffect(() => {
    if (!allowSubagents || coreState !== "online" || !subagentProvider || !subagentModel.trim() || subagentModelVerification) return;
    const key = `${subagentProvider.id}:${subagentModel.trim()}`;
    if (attemptedToolVerificationRef.current.has(key)) return;
    attemptedToolVerificationRef.current.add(key);
    void reverifyProvider(subagentProvider.id, subagentModel).catch((caughtError) => { void logCaughtDiagnostic("interface.sessions_page.subagent_model_verification_failed", "The subagent model could not be checked for tool support.", caughtError, "sessions_page"); return undefined; });
  }, [allowSubagents, coreState, reverifyProvider, runtimeKind, subagentModel, subagentModelVerification, subagentProvider]);

  useEffect(() => {
    if (embeddedSideChat || !assistantDrafts.length) return;
    if (view === "terminal") setTerminalAssistantOpen(true);
    setExpandedContextIndex(undefined);
    setConversationOpen(true);
    globalThis.requestAnimationFrame?.(() => composerRef.current?.focus());
  }, [assistantDrafts, embeddedSideChat, view]);

  useComposerAutosize(composerRef, draft, CHAT_COMPOSER_MAX_HEIGHT, `${view}:${conversationOpen}:${sessionId ?? "new"}`);

  useEffect(() => {
    if (!executionDraft) return;
    let active = true;
    void sha256(executionDraft.text).then((sourceSha256) => {
      if (!active) return;
      setRunCandidate({
        source: executionDraft.text,
        language: "bash",
        declaredLanguage: "bash",
        origin: {
          kind: "selection",
          sourceKind: executionDraft.source.kind,
          sourceId: executionDraft.source.id,
          sourceLabel: executionDraft.source.label,
          sourceSha256,
        },
      });
      clearExecutionDraft();
    });
    return () => { active = false; };
  }, [clearExecutionDraft, executionDraft]);

  useEffect(() => {
    if (embeddedSideChat || !api || coreState !== "online" || !engagement) {
      setCommandRuntimeReady(false);
      setToolRuntimeReason("Command runtime configuration is unavailable.");
      return;
    }
    let active = true;
    void api.getAutomationRuntime(undefined, engagement?.id).then((runtime) => {
      if (!active) return;
      setCommandRuntimeReady(runtime.ready);
      setToolRuntimeReason(runtime.ready ? undefined : runtime.detail);
    }).catch((caughtError) => {
      if (!active) return;
      setCommandRuntimeReady(false);
      // diagnostic-expected: the client recorded this read; the runtime configuration reads again when the project's worker answers.
      if (isProjectRuntimeUnavailable(caughtError)) { awaitProjectReads(); return; }
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_02", "A handled interface operation failed.", caughtError, "sessions_page");
      setToolRuntimeReason("Command runtime configuration is unavailable.");
    });
    return () => { active = false; };
  }, [api, awaitProjectReads, coreState, embeddedSideChat, engagement, projectReadsEpoch]);

  useEffect(() => {
    const controller = new AbortController();
    if (!api || !engagement || !assistantSettingsOpen || settingsBackend !== "harness" || !settingsProfileId) {
      setExternalHarnessSessions([]);
      setExternalSessionsError(undefined);
      setExternalSessionsLoading(false);
      return () => controller.abort();
    }
    setExternalSessionsLoading(true);
    setExternalSessionsError(undefined);
    void api.listExternalHarnessSessions(settingsProfileId, engagement.id, controller.signal)
      .then(items => {
        setExternalHarnessSessions(items);
        const namesByInternalId = new Map(items
          .filter(item => item.internalSessionId)
          .map(item => [item.internalSessionId as string, item.displayName]));
        setHarnessSessions(current => current.map(item => {
          const reconciledName = namesByInternalId.get(item.id);
          return reconciledName ? {...item, displayName: reconciledName} : item;
        }));
      })
      .catch(error => {
        if (controller.signal.aborted) return;
        void logCaughtDiagnostic("interface.sessions_page.external_sessions_load_failed", "External harness sessions could not be loaded.", error, "sessions_page");
        setExternalHarnessSessions([]);
        setExternalSessionsError(error instanceof Error ? error.message : "External sessions could not be loaded.");
      })
      .finally(() => { if (!controller.signal.aborted) setExternalSessionsLoading(false); });
    return () => controller.abort();
  }, [api, engagement, assistantSettingsOpen, settingsBackend, settingsProfileId]);

  const selectHarnessSession = async (value: string, profileId: string, selectedModel: string) => {
    if (!value.startsWith("external:")) return value;
    if (!api || !engagement || !profileId) throw new Error("Choose a harness before resuming a session.");
    const externalId = value.slice("external:".length);
    const external = externalHarnessSessions.find(item => item.externalSessionId === externalId);
    if (!external) throw new Error("This session is unavailable. Choose another session or try again.");
    if (external.internalSessionId) return external.internalSessionId;
    setExternalSessionsLoading(true);
    setExternalSessionsError(undefined);
    try {
      const imported = await api.importExternalHarnessSession(profileId, {
        engagementId: engagement.id,
        externalSessionId: external.externalSessionId,
        displayName: external.displayName,
        model: selectedModel || external.model,
      });
      setHarnessSessions(current => [imported, ...current.filter(item => item.id !== imported.id)]);
      setExternalHarnessSessions(current => current.map(item => item.externalSessionId === externalId
        ? {...item, internalSessionId: imported.id}
        : item));
      return imported.id;
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.external_session_import_failed", "An external harness session could not be imported.", error, "sessions_page");
      throw error;
    } finally {
      setExternalSessionsLoading(false);
    }
  };

  useEffect(() => {
    if (!api || coreState !== "online" || !engagement || view !== "browser") {
      setBrowserScope(undefined);
      setBrowserScopeLoading(false);
      return;
    }
    let active = true;
    setBrowserScope(undefined);
    setBrowserScopeLoading(true);
    void api.getEngagementScope(engagement.id).then((next) => {
      if (active) setBrowserScope(next);
    }).catch((caughtError) => {
      void logCaughtDiagnostic("interface.workbench_browser.scope_load_failed", "Project scope could not be loaded for the Browser.", caughtError, "workbench_browser");
      if (active) setBrowserScope(undefined);
    }).finally(() => {
      if (active) setBrowserScopeLoading(false);
    });
    return () => { active = false; };
  }, [api, coreState, engagement?.id, view]);

  useEffect(() => {
    if (!api || coreState !== "online" || runtimeKind !== "harness" || !harnessSessionId) {
      setHarnessActivity(undefined);
      setHarnessActivityError(undefined);
      return;
    }
    return startHarnessActivityPolling({
      read: signal => api.getHarnessSessionActivity(harnessSessionId, signal),
      activeTurn: sending,
      onValue: next => {
        setHarnessActivity((current) => isSameHarnessSessionActivity(current, next) ? current : next);
        setHarnessActivityError(undefined);
      },
      onError: error => {
        // diagnostic-expected: the project is starting, which the page already says; this poll reads again.
        if (isProjectRuntimeUnavailable(error)) return;
        void logCaughtDiagnostic("interface.sessions_page.harness_activity", "Harness session activity could not be refreshed.", error, "sessions_page");
        setHarnessActivityError(error instanceof Error ? error.message : "Harness activity is unavailable.");
      },
    });
  }, [api, coreState, harnessSessionId, runtimeKind, sending]);

  useEffect(() => {
    if (!api || !sessionId || !harnessActivity?.lastTurnId
      || harnessActivity.lastTurnOrigin !== "chat" || harnessActivity.lastTurnStatus !== "complete") return;
    const turnId = harnessActivity.lastTurnId;
    if (sending && harnessProgress?.turnId !== turnId) return;
    const key = `${sessionId}:${turnId}`;
    if (reconciledTerminalHarnessTurnsRef.current.has(key)
      || reconcilingTerminalHarnessTurnsRef.current.has(key)) return;
    const generation = sessionSelectionGenerationRef.current;
    reconcilingTerminalHarnessTurnsRef.current.add(key);
    void readRecentChatHistory(api, sessionId).then(async recent => {
      const authoritative = recent.active;
      if (!authoritative.some(message => message.role === "assistant"
        && message.harnessTurnId === turnId)) return;
      const recovered = await recoverHarnessHistory(
        authoritative.map(persistedMessage), turnId => api.getHarnessTurn(turnId),
      );
      if (sessionSelectionGenerationRef.current !== generation) return;
      setHistoryBeforeId(recent.beforeId);
      setHasOlderHistory(recent.hasOlder);
      setReplacedMessages(recent.replaced);
      setMessages(current => sessionSelectionGenerationRef.current === generation
        ? reconcileAuthoritativeMessages(current, recovered) : current);
      if (harnessProgress?.turnId === turnId) {
        setSending(false);
        setChatReconnecting(false);
      }
      reconciledTerminalHarnessTurnsRef.current.add(key);
    }).catch(error => {
      void logCaughtDiagnostic("interface.sessions_page.terminal_harness_reconcile_failed",
        "A completed harness turn could not be read from Core.", error, "sessions_page");
    }).finally(() => reconcilingTerminalHarnessTurnsRef.current.delete(key));
  }, [api, sessionId, harnessActivity, sending, harnessProgress?.turnId]);

  useEffect(() => {
    if (!harnessActivity) return;
    if (resolvedApproval?.harnessTurnId === harnessActivity.turnId && harnessActivity.turnStatus
      && ["running", "finalizing", "complete", "failed", "cancelled", "interrupted"].includes(harnessActivity.turnStatus)) {
      setResolvedApproval(undefined);
      setHarnessProgress(current => current?.phase === "decision_recorded" ? undefined : current);
    }
    if (harnessActivity.live) return;
    const terminal = harnessActivity.turnStatus
      ? ["complete", "failed", "cancelled", "interrupted"].includes(harnessActivity.turnStatus)
      : !harnessActivity.busy;
    if (!terminal) return;
    if (abortRef.current && !harnessActivityOwnsStream(
      harnessActivity, streamBackendRef.current, harnessProgress?.turnId,
    )) return;
    setResolvedApproval(undefined);
    detachActiveChatStream();
    harnessFollowDetachRef.current?.();
    harnessFollowDetachRef.current = undefined;
    setHarnessProgress(undefined);
    setPendingResponse(undefined);
    setInterruptedRecovery(undefined);
    setSending(false);
  }, [harnessActivity, resolvedApproval, harnessProgress?.turnId]);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    if (!api || coreState !== "online" || !engagement) {
      setHarnessSessions([]);
      setMcpServers([]);
      return () => { active = false; };
    }
    void readWhenProjectReady(api.projectRuntime, () => api.listHarnessSessions(engagement.id), controller.signal).then((nextSessions) => {
      if (active) setHarnessSessions(nextSessions.filter((item) => item.status !== "closed"));
    }).catch((caughtError) => {
      if (controller.signal.aborted) return; // diagnostic-expected: the page moved to another project while this one started.
      void logCaughtDiagnostic("interface.sessions_page.harness_sessions", "Harness sessions could not be loaded.", caughtError, "sessions_page");
      if (active) setHarnessSessions([]);
    });
    if (!embeddedSideChat) {
      void loadProjectMcpServers(api, engagement.id).then((nextServers) => {
        if (active) setMcpServers(nextServers);
      }).catch((caughtError) => {
        void logCaughtDiagnostic("interface.sessions_page.mcp_servers", "MCP servers could not be loaded.", caughtError, "sessions_page");
        if (active) setMcpServers([]);
      });
    }
    return () => { active = false; controller.abort(); };
  }, [api, coreState, embeddedSideChat, engagement]);

  useEffect(() => {
    if (!harnessesLoaded || sessionId || requestedSessionId) return;
    setHarnessId(current => harnesses.some(profile => profile.id === current) ? current : harnesses[0]?.id ?? "");
  }, [harnesses, harnessesLoaded, requestedSessionId, sessionId]);

  useEffect(() => {
    if (
      !harnessesLoaded
      || !engagement
      || sessionId
      || requestedSessionId
      || runtimeDefaultEngagementRef.current === engagement.id
    ) return;
    if (applyDefaultRuntime()) runtimeDefaultEngagementRef.current = engagement.id;
  }, [defaultRuntime, engagement, harnessesLoaded, requestedSessionId, sessionId]);

  useEffect(() => {
    // A provider-backed conversation has no saved harness selection. When the
    // operator switches it to a harness, normalize the newly selected runtime
    // just as we do for an unsaved chat. Keep an existing harness conversation's
    // saved model untouched while its history is loading.
    if (runtimeKind !== "harness" || (sessionId && activeChatSession?.backend === "harness")) return;
    const attached = harnessSessions.find((item) => item.id === harnessSessionId);
    const profile = harnesses.find((item) => item.id === (attached?.harnessProfileId ?? harnessId));
    if (attached) setHarnessId(attached.harnessProfileId);
    setModel(current => attached?.model
      ?? (profile?.models.includes(current) ? current : undefined)
      ?? (profile?.defaultModel?.trim() || profile?.models[0]) ?? "");
  }, [activeChatSession?.backend, harnessId, harnessSessionId, harnessSessions, harnesses, runtimeKind, sessionId]);
  useEffect(() => {
    // The choice belongs to one chat; an opened or created session owns its own.
    if (sessionId) newChatCyberAccessRef.current = undefined;
  }, [sessionId]);
  useEffect(() => {
    if (selectedHarnessSession && !activeChatSession?.assistantConfig) setSelectedMcpIds(selectedHarnessSession.mcpServerIds);
  }, [selectedHarnessSession?.id]);
  useEffect(() => {
    if (runtimeKind !== "harness") return;
    const newChatCyberAccess = newChatCyberAccessRef.current;
    const currentDefaults = assistantDefaultsRef.current;
    const saved = !sessionId && currentDefaults && engagement && currentDefaults.projectId === engagement.id
      && currentDefaults.value.backend === "harness"
      && currentDefaults.value.harnessId === harnessId
      && currentDefaults.value.model === model
      ? currentDefaults.value : undefined;
    setHarnessReasoningEffort(
      (activeChatSession?.assistantConfig?.backend === "harness" && activeChatSession.assistantConfig.model === model ? activeChatSession.assistantConfig.harnessReasoningEffort : undefined)
      ?? (selectedHarnessSession?.harnessProfileId === harnessId && selectedHarnessSession?.model === model ? selectedHarnessSession.reasoningEffort : undefined)
      ?? saved?.harnessReasoningEffort
      ?? selectedHarnessModelOptions?.defaultReasoningEffort
      ?? "",
    );
    setHarnessServiceTier(
      (activeChatSession?.assistantConfig?.backend === "harness" && activeChatSession.assistantConfig.model === model ? activeChatSession.assistantConfig.harnessServiceTier : undefined)
      ?? (selectedHarnessSession?.harnessProfileId === harnessId && selectedHarnessSession?.model === model ? selectedHarnessSession.serviceTier : undefined)
      ?? saved?.harnessServiceTier
      ?? selectedHarnessModelOptions?.defaultServiceTier
      ?? "",
    );
    setHarnessCyberAccessProgram(
      (activeChatSession?.assistantConfig?.backend === "harness" && activeChatSession.assistantConfig.model === model
        ? activeChatSession.assistantConfig.harnessCyberAccessProgram === "automatic" ? "" : activeChatSession.assistantConfig.harnessCyberAccessProgram
        : undefined)
      ?? (selectedHarnessSession?.harnessProfileId === harnessId && selectedHarnessSession?.model === model
        ? selectedHarnessSession.cyberAccessProgram : undefined)
      ?? (!sessionId && newChatCyberAccess?.projectId === engagement?.id && newChatCyberAccess?.harnessId === harnessId
        && newChatCyberAccess.model === model ? newChatCyberAccess.program : undefined) ?? "",
    );
  }, [
    model,
    engagement?.id,
    harnessId,
    runtimeKind,
    selectedHarness?.id,
    activeChatSession?.assistantConfig,
    selectedHarnessModelOptions,
    selectedHarnessSession?.id,
    selectedHarnessSession?.reasoningEffort,
    selectedHarnessSession?.serviceTier,
    selectedHarnessSession?.cyberAccessProgram,
  ]);
  const harnessModesKey = (selectedHarness?.capabilities?.modes ?? []).join("\n");
  useEffect(() => {
    // A different runtime, harness or project invalidates the operator's skill choice.
    // Catalog refreshes (projectCatalogKey) must not: they would erase a skill being typed.
    const modes = harnessModesKey ? harnessModesKey.split("\n") : [];
    setHarnessMode((current) => modes.includes(current) ? current : "");
    setHarnessSkillPath("");
    setSkillToken(undefined);
  }, [engagement?.id, harnessModesKey, runtimeKind, selectedHarness?.id]);
  useEffect(() => {
    setHarnessSkillError(undefined);
    const harnessSkillsAvailable = runtimeKind === "harness"
      && Boolean(selectedHarness?.capabilities?.skillInvocation)
      && Boolean(selectedHarness?.nativeCapabilities.skills);
    if (embeddedSideChat || !api || !engagement || (runtimeKind === "harness" && !harnessSkillsAvailable)) {
      setHarnessSkills([]);
      setHarnessSkillsLoading(false);
      return;
    }
    const controller = new AbortController();
    setHarnessSkillsLoading(true);
    const request = runtimeKind === "provider"
      ? api.listSkills(engagement.id, controller.signal)
      : api.listHarnessSkills(selectedHarness!.id, engagement.id, controller.signal);
    void request
      .then((skills) => {
        setHarnessSkills(skills);
        setHarnessSkillError(undefined);
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        // diagnostic-expected: the client recorded this read; skills are discovered again when the project's worker answers.
        if (isProjectRuntimeUnavailable(error)) { awaitProjectReads(); return; }
        logCaughtDiagnostic("interface.chat.skills_list_failed", "Skills could not be discovered.", error, "chat-skills");
        setHarnessSkills([]);
        setHarnessSkillError(error instanceof Error ? error.message : "Skills could not be discovered.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setHarnessSkillsLoading(false);
      });
    return () => controller.abort();
  }, [api, awaitProjectReads, embeddedSideChat, engagement, runtimeKind, selectedHarness, projectCatalogKey, projectReadsEpoch]);
  useEffect(() => {
    if (embeddedSideChat || !api || !engagement) {
      setNativeHooks([]);
      setSelectedHookIds([]);
      setNativeHookError(undefined);
      return;
    }
    const controller = new AbortController();
    void api.listNativeHooks(engagement.id, controller.signal).then(items => {
      setNativeHooks(items);
      setSelectedHookIds(current => current.filter(id => items.some(item => item.id === id)));
      setNativeHookError(undefined);
    }).catch(error => {
      if (controller.signal.aborted) return; // diagnostic-expected: superseded by a newer project load
      // diagnostic-expected: the client recorded this read; hooks are discovered again when the project's worker answers.
      if (isProjectRuntimeUnavailable(error)) { awaitProjectReads(); return; }
      void logCaughtDiagnostic("interface.sessions.hooks_load_failed", "Project lifecycle hooks could not be discovered.", error, "hooks");
      setNativeHooks([]);
      setNativeHookError(error instanceof Error ? error.message : "Hooks could not be discovered.");
    });
    return () => controller.abort();
  }, [api, awaitProjectReads, embeddedSideChat, engagement, runtimeKind, projectCatalogKey, projectReadsEpoch]);
  useEffect(() => {
    if (runtimeKind !== "provider" || runtimeProfilesLoading) return;
    if (!enabledProviders.length) {
      setProviderId("");
      setModel("");
      return;
    }
    if (enabledProviders.some((provider) => provider.id === providerId)) return;
    const provider = enabledProviders.find(
      (item) => item.state === "healthy" || item.state === "unchecked",
    );
    setProviderId(provider?.id ?? "");
    setModel(providerDefaultModel(provider));
  }, [enabledProviders, providerId, runtimeKind, runtimeProfilesLoading]);

  useEffect(() => {
    if (runtimeKind !== "provider" || !selectedProvider || sessionId) return;
    const models = selectedProvider.models;
    if (!models.length) {
      if (!discoveringProviderId && model) setModel("");
      return;
    }
    if (model && models.includes(model)) return;
    setModel(providerDefaultModel(selectedProvider));
  }, [discoveringProviderId, model, runtimeKind, selectedProvider, sessionId]);

  useEffect(() => {
    if (runtimeKind !== "provider" || !providerId) {
      lastModelDiscoveryProviderIdRef.current = undefined;
      return;
    }
    // Existing conversations discover models when the operator opens Assistant settings.
    if (coreState !== "online" || (sessionId && !assistantSettingsOpen)) return;
    if (lastModelDiscoveryProviderIdRef.current === providerId) return;
    lastModelDiscoveryProviderIdRef.current = providerId;
    setDiscoveringProviderId(providerId);
    void refreshProvider(providerId).finally(() => {
      setDiscoveringProviderId((current) => current === providerId ? undefined : current);
    });
  }, [assistantSettingsOpen, coreState, providerId, refreshProvider, runtimeKind, sessionId]);

  useEffect(() => {
    sessionLoadAbortRef.current?.abort();
    sessionSelectionGenerationRef.current += 1;
    previewOwnerRef.current = "";
    restoredScrollRef.current = undefined;
    setActiveImagePreview(undefined);
    setSessionReadReady(true);
    setHistoryRequestPending(false);
    historicalActivityAbortRef.current.forEach((controller) => controller.abort());
    historicalActivityAbortRef.current.clear();
    detachActiveChatStream();
    harnessFollowDetachRef.current?.();
    harnessFollowDetachRef.current = undefined;
    setSending(false);
    setSessions([]);
    setBulkSelectionMode(false);
    setBulkSelectedIds(new Set());
    setBulkActionNotice(undefined);
    setBulkActionBusy(false);
    pendingSessionNavigationRef.current = undefined;
    setSessionId("");
    setConversationOpen(Boolean(assistantDrafts.length || requestedSessionId));
    setHarnessSessionId("");
    setHarnessMode("");
    setHarnessSkillPath("");
    setSkillToken(undefined);
    setHarnessActivity(undefined);
    setHarnessActivityError(undefined);
    setHarnessProgress(undefined);
    setMessages([]);
    setReplacedMessages([]);
    setChatError(undefined);
    setFailedProviderRecovery(undefined);
    setRunCandidate(undefined);
    setToolCards([]);
    setActivityItems([]);
    setHarnessInteractions([]);
    setHistoricalActivityState({});
    setHistoricalActivityErrors({});
    setPendingResponse(undefined);
    setInterruptedRecovery(undefined);
  }, [engagement?.id]);

  useEffect(() => {
    if (!api || coreState !== "online" || !sessionId || sending || historyRequestPending) {
      if (!sessionId) {
        setContextStatus(undefined);
        setContextStatusError(undefined);
      }
      return;
    }
    const controller = new AbortController();
    setContextStatusLoading(true);
    setContextStatusError(undefined);
    void api.getChatContext(sessionId, controller.signal).then((status) => {
      if (controller.signal.aborted) return;
      if (!isReadableContextStatus(status, sessionId)) throw new Error("Core returned an unreadable context status.");
      setContextStatus(status);
    }).catch((error) => {
      if (controller.signal.aborted) return;
      // diagnostic-expected: the client recorded this read; context status reads again when the project's worker answers.
      if (isProjectRuntimeUnavailable(error)) { awaitProjectReads(); return; }
      void logCaughtDiagnostic("interface.sessions_page.context_status", "Assistant context status could not be loaded.", error, "sessions_page");
      setContextStatusError(error instanceof Error ? error.message : "Context status is unavailable.");
    }).finally(() => {
      if (!controller.signal.aborted) setContextStatusLoading(false);
    });
    return () => controller.abort();
  }, [api, awaitProjectReads, contextRefreshKey, coreState, historyRequestPending, projectReadsEpoch, sending, sessionId]);

  useEffect(() => {
    if (embeddedSideChat || !api || coreState !== "online" || !engagement) {
      setExecutionCapabilities(undefined);
      return;
    }
    const controller = new AbortController();
    void api.executionCapabilities(engagement.id, controller.signal)
      .then(setExecutionCapabilities)
      .catch((caughtError) => {
        if (controller.signal.aborted) return;
        setExecutionCapabilities(undefined);
        // diagnostic-expected: the client recorded this read; capabilities read again when the project's worker answers.
        if (isProjectRuntimeUnavailable(caughtError)) { awaitProjectReads(); return; }
        void logCaughtDiagnostic("interface.sessions_page.caught_failure_04", "A handled interface operation failed.", caughtError, "sessions_page");
      });
    return () => controller.abort();
  }, [api, awaitProjectReads, coreState, embeddedSideChat, engagement, projectReadsEpoch]);

  const sideRequestedSessionId = embeddedSideChat ? requestedSessionId : "";
  useEffect(() => {
    if (!api || !engagement) {
      setSessions([]);
      setSessionNextOffset(undefined);
      return;
    }
    // The chat list is durable and globally readable. While Core reconnects,
    // keep showing this project's last list instead of blanking it.
    if (coreState !== "online") return;
    const controller = new AbortController();
    const projectId = engagement.id;
    fullListProjectRef.current = "";
    // Keep this project's list visible while it reloads. The reload replaces
    // it as a fresh read would; only chats added meanwhile are kept.
    const shown = new Set(sessionsRef.current.filter(item => item.engagementId === projectId).map(item => item.id));
    setSessions(current => current.filter(item => item.engagementId === projectId));
    void (async () => {
      if (!embeddedSideChat) return listWorkbenchConversationPage(api, projectId, 0, controller.signal);
      if (!sideRequestedSessionId) return { items: [], nextOffset: undefined };
      // The focused pane needs its own durable session, not a second copy of
      // the project's conversation catalog. This also survives a refresh.
      const side = await api.getChatSession(sideRequestedSessionId, controller.signal);
      if (!side.isSideChat || side.engagementId !== projectId) {
        if (!controller.signal.aborted) onSideChatUnavailable?.();
        return { items: [], nextOffset: undefined };
      }
      return { items: [side], nextOffset: undefined };
    })()
      .then((page) => {
        if (controller.signal.aborted || activeEngagementIdRef.current !== projectId || fullListProjectRef.current === projectId) return;
        setSessions((current) => embeddedSideChat
          ? page.items
          : mergeRecentListedSessions(current.filter(item => item.engagementId === projectId && !shown.has(item.id)), page.items, !page.nextOffset));
        setSessionNextOffset(page.nextOffset);
      })
      .catch((error) => {
        if (embeddedSideChat && !controller.signal.aborted && error instanceof ApiError && error.status === 404) { onSideChatUnavailable?.(); return; }
        void logCaughtDiagnostic("interface.sessions_page.caught_failure_05", "A handled interface operation failed.", error, "sessions_page");
        if (!controller.signal.aborted) setChatError(error instanceof Error ? error.message : "Could not load conversations.");
      });
    return () => controller.abort();
  }, [api, coreState, engagement?.id, embeddedSideChat, sideRequestedSessionId]);

  const searchingAllConversations = Boolean(sessionQuery.trim()) || bulkSelectionMode;
  useEffect(() => {
    if (!searchingAllConversations || embeddedSideChat || !api || coreState !== "online" || !engagement
      || (!conversationPanelOpen && !mobileListOpen) || fullListProjectRef.current === engagement.id) return;
    const controller = new AbortController();
    const projectId = engagement.id;
    setLoadingAllSessions(true);
    void api.listChatSessions(projectId, controller.signal, true).then((page) => {
      if (controller.signal.aborted || activeEngagementIdRef.current !== projectId) return;
      fullListProjectRef.current = projectId;
      setSessions((current) => reconcileListedSessions(current, page.items));
      setSessionNextOffset(undefined);
    }).catch((error) => {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.sessions_page.conversation_search_failed", "Conversation search could not load saved history.", error, "sessions_page");
      if (bulkSelectionMode) setBulkActionNotice({ kind: "error", text: "Could not load all conversations. Retry loading before selecting chats." });
      else setChatError(error instanceof Error ? error.message : "Could not search all conversations. Try again.");
    }).finally(() => {
      if (!controller.signal.aborted) setLoadingAllSessions(false);
    });
    return () => controller.abort();
  }, [api, coreState, engagement?.id, embeddedSideChat, searchingAllConversations, conversationPanelOpen, mobileListOpen, bulkLoadRetryKey]);

  useEffect(() => {
    setSideChatRuntimeWait(0);
    if (embeddedSideChat || !api || !engagement || !sessionId || historyRequestPending
      || requestedSessionId !== sessionId || view !== "chat") return;
    const parentId = sessionId;
    const engagementId = engagement.id;
    const controller = new AbortController();
    void api.listConversationSideChats(parentId, controller.signal).then((items) => {
      if (controller.signal.aborted || activeEngagementIdRef.current !== engagementId) return;
      // A later successful restore retires this effect's own earlier failure.
      setChatError((current: unknown) => current === SIDE_CHAT_RESTORE_ERROR ? undefined : current);
      setSideChatLookup({engagementId, parentId, items});
      const current = latestSearchParams();
      if (current.get("session") !== parentId) return;
      // An explicit Back to main chat keeps the durable side chats available
      // without immediately restoring one over the mobile conversation menu.
      if (current.get("sideChat") === "none") return;
      const selected = sideChatForConversation(items, parentId, current.get("sideChat"));
      if ((current.get("sideChat") ?? "") === (selected?.id ?? "")) return;
      updateSearchParams(params => {
        if (params.get("session") !== parentId) return;
        if (selected) params.set("sideChat", selected.id);
        else params.delete("sideChat");
      }, {replace: true});
    }).catch((error) => {
      if (controller.signal.aborted) return;
      // diagnostic-expected: the client recorded this read; side chats restore when the project runtime answers.
      if (isProjectRuntimeUnavailable(error)) { setSideChatRuntimeWait(value => value || 1); return; }
      void logCaughtDiagnostic("interface.sessions_page.side_chat_restore", "The side chat for this conversation could not be loaded.", error, "sessions_page");
      setChatError(SIDE_CHAT_RESTORE_ERROR);
    });
    return () => controller.abort();
  }, [api, coreState, embeddedSideChat, engagement?.id, historyRequestPending, requestedSessionId, sessionId, sideChatRestoreAttempt, updateSearchParams, view]);
  useProjectRuntimeRecovery(api, sideChatRuntimeWait, () => { setSideChatRuntimeWait(0); setSideChatRestoreAttempt(value => value + 1); });

  useEffect(() => {
    return () => {
      sessionLoadAbortRef.current?.abort();
      historicalActivityAbortRef.current.forEach((controller) => controller.abort());
      historicalActivityAbortRef.current.clear();
      detachActiveChatStream();
    };
  }, []);

  useEffect(() => {
    return () => harnessFollowDetachRef.current?.();
  }, []);

  useEffect(() => () => {
    if (streamFrameRef.current !== undefined) cancelAnimationFrame(streamFrameRef.current);
  }, []);

  useEffect(() => {
    if (!messageActionStatus) return;
    const timeout = window.setTimeout(() => setMessageActionStatus(undefined), 3_000);
    return () => window.clearTimeout(timeout);
  }, [messageActionStatus]);

  const flushStreamDeltas = () => {
    streamFrameRef.current = undefined;
    const pending = streamDeltaRef.current;
    const pendingReasoning = streamReasoningRef.current;
    if (liveGoalStreamDirtyRef.current) {
      liveGoalStreamDirtyRef.current = false;
      setLiveGoalTokenEstimate(estimateTokensFromBytes(liveGoalStreamBytesRef.current));
    }
    if (!pending.size && !pendingReasoning.size) return;
    streamDeltaRef.current = new Map();
    streamReasoningRef.current = new Map();
    setMessages((current) => current.map((message) => {
      const delta = pending.get(message.id);
      const reasoningDelta = pendingReasoning.get(message.id);
      if (!delta && !reasoningDelta) return message;
      const segments = liveWorkRef.current.get(message.id);
      return {
        ...message,
        content: delta ? message.content + delta : message.content,
        reasoning: reasoningDelta ? (message.reasoning ?? "") + reasoningDelta : message.reasoning,
        liveWork: segments ? segments.map((segment) => ({ ...segment })) : message.liveWork,
      };
    }));
  };

  const recordLiveWork = (assistantId: string, kind: LiveWorkSegment["kind"], delta: string) => {
    const segments = liveWorkRef.current.get(assistantId) ?? [];
    const afterTools = liveToolCountRef.current.get(assistantId)?.size ?? 0;
    const last = segments.at(-1);
    if (last && last.kind === kind && last.afterTools === afterTools) last.chars += delta.length;
    else segments.push({ kind, chars: delta.length, afterTools });
    liveWorkRef.current.set(assistantId, segments);
  };

  const queueStreamDelta = (assistantId: string, delta: string) => {
    recordLiveWork(assistantId, "update", delta);
    streamDeltaRef.current.set(assistantId, (streamDeltaRef.current.get(assistantId) ?? "") + delta);
    if (streamFrameRef.current === undefined) {
      streamFrameRef.current = requestAnimationFrame(flushStreamDeltas);
    }
  };

  const queueStreamReasoning = (assistantId: string, delta: string) => {
    recordLiveWork(assistantId, "thought", delta);
    streamReasoningRef.current.set(assistantId, (streamReasoningRef.current.get(assistantId) ?? "") + delta);
    if (streamFrameRef.current === undefined) {
      streamFrameRef.current = requestAnimationFrame(flushStreamDeltas);
    }
  };

  const refreshSessions = async (selectedId?: string) => {
    if (!api || !engagement) return;
    const requestedEngagementId = engagement.id;
    const selectionGeneration = sessionSelectionGenerationRef.current;
    const parentSessionAtRead = searchParams.get("session");
    const ownsSideSelection = () => {
      const current = latestSearchParams();
      return window.location.pathname === projectSurface(requestedEngagementId, "workbench")
        && current.get("session") === parentSessionAtRead && current.get("sideChat") === requestedSessionId;
    };
    if (embeddedSideChat && !ownsSideSelection()) return;
    const listed = embeddedSideChat
      ? { items: requestedSessionId ? [await api.getChatSession(requestedSessionId)] : [], nextOffset: undefined }
      : await listWorkbenchConversationPage(api, requestedEngagementId);
    if (activeEngagementIdRef.current !== requestedEngagementId) return;
    // A completed side turn may finish this read after Back closed its pane.
    // The current URL owns that intent even after this component unmounts.
    if (embeddedSideChat && !ownsSideSelection()) return;
    // A read that started before a save may answer after it; keep the newer copy.
    setSessions((current) => mergeRecentListedSessions(current, listed.items, !listed.nextOffset));
    if (fullListProjectRef.current !== requestedEngagementId) setSessionNextOffset((current) => current === undefined ? listed.nextOffset : current);
    if (selectedId && sessionSelectionGenerationRef.current === selectionGeneration) {
      setSessionId(selectedId);
      openSessionChatView(selectedId, true);
    }
  };

  const loadOlderConversations = async () => {
    if (!api || !engagement || sessionNextOffset === undefined || loadingOlderSessions) return;
    const projectId = engagement.id;
    setLoadingOlderSessions(true);
    try {
      const page = await listWorkbenchConversationPage(api, projectId, sessionNextOffset);
      if (activeEngagementIdRef.current !== projectId) return;
      setSessions((current) => mergeRecentListedSessions(current, page.items));
      setSessionNextOffset(page.nextOffset);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.older_conversations_failed", "Older conversations could not be loaded.", error, "sessions_page");
      if (activeEngagementIdRef.current === projectId) setChatError(error instanceof Error ? error.message : "Could not load older conversations. Try again.");
    } finally {
      setLoadingOlderSessions(false);
    }
  };

  // Core names a conversation after its first durable message, independently
  // of a long-running reply. Follow that optional task until it settles.
  useEffect(() => {
    if (!api || !engagement || !hasRecentPendingTitle(sessions)) return;
    const timer = window.setInterval(() => {
      if (hasRecentPendingTitle(sessions)) void refreshSessions();
      else window.clearInterval(timer);
    }, 5_000);
    return () => window.clearInterval(timer);
  }, [api, engagement, sessions]);

  // A new conversation for a goal, with the composer's assistant settings.
  const startGoalConversation = async (draft: ProviderGoalDraft) => {
    if (!api || !engagement) throw new Error("Select a project before adding a goal.");
    if (runtimeProfilesLoading) throw new Error("Wait for the assistant runtime to load before adding a goal.");
    if (!runtimeModel.trim() || (runtimeKind === "provider" ? !runtimeProviderId : !harnessId)) throw new Error("Choose an assistant and model before adding a goal.");
    return api.createChatGoalConversation({
      engagementId: engagement.id,
      backend: runtimeKind,
      providerId: runtimeKind === "provider" ? runtimeProviderId : undefined,
      harnessProfileId: runtimeKind === "harness" ? harnessId : undefined,
      model: runtimeModel.trim(),
      toolsEnabled: runtimeKind === "harness" ? true : canUseTools,
      planningEnabled,
      mcpServerIds: selectedMcpIds,
      mcpContextMode: runtimeKind === "provider" ? mcpContextMode : undefined,
      hookIds: selectedHookIds,
      // The goal's first turn is one Core starts, and it reads these from
      // the conversation; without them the new chat unchecks Subagents.
      reasoningEffort: runtimeKind === "provider" ? reasoningEffort || undefined : undefined,
      harnessReasoningEffort: runtimeKind === "harness" ? harnessReasoningEffort || undefined : undefined,
      harnessServiceTier: runtimeKind === "harness" ? harnessServiceTier || undefined : undefined,
      harnessCyberAccessProgram: runtimeKind === "harness" ? harnessCyberAccessProgram || undefined : undefined,
      subagentProviderId: allowSubagents ? subagentProviderId || undefined : undefined,
      subagentHarnessId: allowSubagents ? subagentHarnessId || undefined : undefined,
      subagentModel: allowSubagents ? subagentModel || undefined : undefined,
      allowSubagents,
      allowAgentMessaging,
      maxActiveSubagents: allowSubagents ? subagentLimit : undefined,
      subagentReasoningEffort: allowSubagents ? subagentReasoningEffort : undefined,
      ...draft,
    });
  };

  const createGoalConversation = async (draft: ProviderGoalDraft): Promise<ChatGoal> => {
    const created = await startGoalConversation(draft);
    const open = chatIsOpen();
    if (open) setProviderGoal(created.goal);
    await refreshSessions(open ? created.session.id : undefined);
    return created.goal;
  };

  // Clone: the open chat keeps its goal; the copy starts at once in its own
  // new chat, which then opens. A failed start leaves the new chat with the
  // goal as a draft the operator can start there.
  const cloneGoalToConversation = async (draft: ProviderGoalDraft): Promise<void> => {
    if (!api) throw new Error("Nebula Core is not connected.");
    const created = await startGoalConversation(draft);
    let goal = created.goal;
    let startError: unknown;
    try {
      goal = await api.writeChatGoal(created.session.id, { expectedRevision: created.goal.revision, action: "start" });
    } catch (error) {
      startError = error;
      void logCaughtDiagnostic("interface.sessions_page.goal_clone_start_failed", "A cloned goal was saved in a new chat but could not start.", error, "sessions_page");
    }
    // The new chat opens only from the chat it was cloned in; otherwise it waits in the list.
    const open = chatIsOpen();
    if (open) setProviderGoal(goal);
    await refreshSessions(open ? created.session.id : undefined);
    if (startError) setChatError(`The goal was copied to ${open ? "this" : "a"} new chat but did not start: ${startError instanceof Error ? startError.message : "try Start again"}.`);
  };

  // Core answers 304 while the project's activity is unchanged, and the page
  // keeps the same object, so the conversation list does not re-render.
  const sessionActivityReadRef = useRef<{engagementId: string; etag?: string; value: Record<string, ChatSessionActivity["state"]>} | undefined>(undefined);
  // Working chats whose turn Core's state auditor could not prove, and since when.
  const [unconfirmedActivity, setUnconfirmedActivity] = useState<Record<string, string>>({});
  const refreshSessionActivity = useCallback(async (signal?: AbortSignal): Promise<PollOutcome> => {
    if (!api || !engagement) return "stop";
    const requestedEngagementId = engagement.id;
    const known = sessionActivityReadRef.current?.engagementId === requestedEngagementId ? sessionActivityReadRef.current : undefined;
    try {
      const answer = await api.listChatSessionActivityIfChanged(requestedEngagementId, known?.etag, signal);
      if (activeEngagementIdRef.current !== requestedEngagementId) return "idle";
      if (!answer) return known && Object.values(known.value).includes("working") ? "active" : "idle";
      const next = Object.fromEntries(answer.items.map(item => [item.sessionId, item.state]));
      const changed = !known || !sameJson(known.value, next);
      sessionActivityReadRef.current = {engagementId: requestedEngagementId, etag: answer.etag, value: changed ? next : known.value};
      if (changed) setSessionActivity(next);
      const unconfirmed = Object.fromEntries(answer.items.flatMap(item => item.unconfirmedSince ? [[item.sessionId, item.unconfirmedSince]] : []));
      setUnconfirmedActivity(current => sameJson(current, unconfirmed) ? current : unconfirmed);
      return changed || answer.items.some(item => item.state === "working") ? "active" : "idle";
    } catch (error) {
      if (signal?.aborted) return "stop"; // diagnostic-expected: the list closed or the project changed
      void logCaughtDiagnostic("interface.sessions_page.activity_status", "Conversation activity status could not be refreshed.", error, "sessions_page");
      return "active";
    }
  }, [api, engagement]);

  const sessionActivityPollRef = useRef<VisiblePoll | undefined>(undefined);
  useEffect(() => {
    if (embeddedSideChat || (!conversationPanelOpen && !mobileListOpen) || view !== "chat") return;
    const controller = new AbortController();
    const poll = startVisiblePoll({
      intervalMs: SESSION_ACTIVITY_POLL_MS,
      maxIntervalMs: SESSION_ACTIVITY_IDLE_POLL_MS,
      signal: controller.signal,
      read: refreshSessionActivity,
    });
    sessionActivityPollRef.current = poll;
    window.addEventListener("focus", poll.poke);
    return () => { controller.abort(); sessionActivityPollRef.current = undefined; window.removeEventListener("focus", poll.poke); };
  }, [conversationPanelOpen, embeddedSideChat, mobileListOpen, refreshSessionActivity, view]);

  // Subagent conversations are saved while the parent turn is still running.
  // The inspector follows their runtime state; the visible sidebar must also
  // follow Core's durable conversation list, including background parents.
  useEffect(() => {
    if (embeddedSideChat || !api || !engagement || coreState !== "online" || view !== "chat" || (!conversationPanelOpen && !mobileListOpen)) return;
    const controller = new AbortController();
    const requestedEngagementId = engagement.id;
    const poll = startVisiblePoll({
      intervalMs: SESSION_ACTIVITY_POLL_MS,
      maxIntervalMs: SESSION_ACTIVITY_IDLE_POLL_MS,
      signal: controller.signal,
      immediate: false,
      read: async (signal): Promise<PollOutcome> => {
        try {
          const page = await listWorkbenchConversationPage(api, requestedEngagementId, 0, signal);
          if (signal.aborted || activeEngagementIdRef.current !== requestedEngagementId) return "stop";
          setSessions(current => {
            const next = mergeRecentListedSessions(current, page.items, !page.nextOffset);
            return sameJson(current, next) ? current : next;
          });
          return Object.values(sessionActivityReadRef.current?.value ?? {}).includes("working") ? "active" : "idle";
        } catch (error) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.sessions_page.sidebar_refresh_failed", "Conversations could not be refreshed.", error, "sessions_page");
          return "active";
        }
      },
    });
    window.addEventListener("focus", poll.poke);
    return () => { controller.abort(); window.removeEventListener("focus", poll.poke); };
  }, [api, engagement, coreState, embeddedSideChat, view, conversationPanelOpen, mobileListOpen]);

  const resetConversation = (open: boolean, options: { discardDraft?: boolean } = {}) => {
    previewOwnerRef.current = "";
    restoredScrollRef.current = undefined;
    setActiveImagePreview(undefined);
    setSessionReadReady(true);
    sessionSelectionGenerationRef.current += 1;
    setApprovalDecisionBusy(false);
    pendingSessionNavigationRef.current = undefined;
    sessionLoadAbortRef.current?.abort();
    sessionLoadAbortRef.current = undefined;
    historicalActivityAbortRef.current.forEach((controller) => controller.abort());
    historicalActivityAbortRef.current.clear();
    followUpAutoDrainRef.current = false;
    followUpDrainIdRef.current = undefined;
    detachActiveChatStream();
    harnessFollowDetachRef.current?.();
    harnessFollowDetachRef.current = undefined;
    setSending(false);
    setLoadingHistory(false);
    setHistoryRequestPending(false);
    setAssistantSettingsOpen(false);
    setAssistantSettingsDraft(undefined);
    setAssistantSettingsError(undefined);
    setAssistantSettingsStatus("");
    setSessionId("");
    setConversationOpen(open);
    setHarnessSessionId("");
    setHarnessActivity(undefined);
    setHarnessActivityError(undefined);
    setHarnessProgress(undefined);
    setTaskPlans([]);
    setPlanDirectives([]);
    setMessages([]);
    setReplacedMessages([]);
    // The draft-key effect flushes the outgoing composer text under the
    // previous conversation's key when the key changes, so the composer is
    // only cleared here when that conversation was deleted; a batched empty
    // draft would otherwise erase the unsent text of the chat just left.
    if (options.discardDraft) setDraft("");
    setChatError(undefined);
    setMobileListOpen(false);
    setToolCards([]);
    setActivityItems([]);
    setHarnessInteractions([]);
    setHistoricalActivityState({});
    setHistoricalActivityErrors({});
    setPendingResponse(undefined);
    setInterruptedRecovery(undefined);
    setWaitingCallback(undefined);
  };

  const newConversation = () => {
    const nextDraftEditorKey = newEditorBufferId();
    if (editorDraftStorageKey) writeStorage(editorDraftStorageKey, nextDraftEditorKey);
    setDraftEditorKey(nextDraftEditorKey);
    setResolvedApproval(undefined);
    // URL navigation and state updates are committed on separate React turns.
    // Suppress the old URL session during that gap so it cannot immediately
    // re-select the conversation the operator just detached from.
    explicitNewConversationRef.current = true;
    resetConversation(true);
    if (applyDefaultRuntime() && engagement) runtimeDefaultEngagementRef.current = engagement.id;
    openUnattachedChatView();
  };

  // A list action's failure shows beside the open chat, so one about another
  // conversation names it.
  const setListActionError = (session: ChatSessionSummary, message: string) =>
    setChatError(openChatId() === session.id ? message : `${session.title}: ${message}`);

  const deleteConversation = async (session: ChatSessionSummary) => {
    if (!api || deletingSessionId || deletingAllSessions) return;
    const approved = await confirm({
      title: `Delete ${session.title}?`,
      message: "This permanently deletes the conversation, its messages, and its saved working memory.",
      confirmLabel: "Delete conversation",
      tone: "danger",
    });
    if (!approved) return;
    setDeletingSessionId(session.id);
    setChatError(undefined);
    try {
      try {
        await api.deleteChatSession(session.id);
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
        // Core is authoritative. A conversation that disappeared before this
        // request is already in the operator's requested end state.
      }
      chatPreviews.delete(session.id);
      chatImagePreviews.delete(session.id);
      if (engagement) {
        draftStore.clear(chatDraftStorageKey(engagement.id, session.id, storageScope?.key));
        imageDrafts.discard(chatDraftStorageKey(engagement.id, session.id, storageScope?.key));
        clearChatFollowUps(scopedChatStorage, chatFollowUpStorageKey(engagement.id, session.id, storageScope?.key));
      }
      setSessions((current) => current.filter((item) => item.id !== session.id));
      if (openChatId() === session.id) {
        resetConversation(false, { discardDraft: true });
        openUnattachedChatView();
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_06", "A handled interface operation failed.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : "Could not delete the conversation.");
    } finally {
      setDeletingSessionId(undefined);
    }
  };

  const deleteAllConversations = async () => {
    if (!api || !engagement || deletingSessionId || deletingAllSessions || !sessions.length || sending || pendingResponse) return;
    setDeletingAllSessions(true);
    let targets: ChatSessionSummary[];
    try {
      targets = (await api.listChatSessions(engagement.id, undefined, true)).items;
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.bulk_delete_list_failed", "The complete conversation list could not be loaded for deletion.", error, "sessions_page");
      setChatError(error instanceof Error ? error.message : "Could not check all saved conversations. Try again.");
      setDeletingAllSessions(false);
      return;
    }
    const approved = await confirm({
      title: "Delete all conversations?",
      message: `This permanently deletes all ${targets.length} saved conversation${targets.length === 1 ? "" : "s"}, including every message and saved working memory.`,
      confirmLabel: "Delete all conversations",
      tone: "danger",
    });
    if (!approved) { setDeletingAllSessions(false); return; }
    setChatError(undefined);
    const results = await Promise.allSettled(targets.map((session) => api.deleteChatSession(session.id)));
    const failures = targets.flatMap((session, index) => {
      const result = results[index];
      if (!result || result.status === "fulfilled") return [];
      if (result.reason instanceof ApiError && result.reason.status === 404) return [];
      return [{ session, error: result.reason }];
    });
    const failedIds = new Set(failures.map(({ session }) => session.id));
    const deletedIds = new Set(targets.filter((session) => !failedIds.has(session.id)).map((session) => session.id));
    deletedIds.forEach(id => { chatPreviews.delete(id); chatImagePreviews.delete(id); });
    if (engagement) {
      for (const deletedId of deletedIds) {
        draftStore.clear(chatDraftStorageKey(engagement.id, deletedId, storageScope?.key));
        imageDrafts.discard(chatDraftStorageKey(engagement.id, deletedId, storageScope?.key));
        clearChatFollowUps(scopedChatStorage, chatFollowUpStorageKey(engagement.id, deletedId, storageScope?.key));
      }
    }
    let authoritativeSessions: ChatSessionSummary[] | undefined;
    try {
      if (engagement) {
        const page = await api.listChatSessions(engagement.id, undefined, true);
        authoritativeSessions = page.items.sort((left, right) => right.updatedAt.localeCompare(left.updatedAt));
        setSessions(authoritativeSessions);
        fullListProjectRef.current = engagement.id;
        setSessionNextOffset(undefined);
      } else {
        setSessions((current) => current.filter((session) => !deletedIds.has(session.id)));
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.bulk_delete_refresh_failed", "The conversation list could not be refreshed after bulk deletion.", error, "sessions_page");
      setSessions((current) => current.filter((session) => !deletedIds.has(session.id)));
      if (!failures.length) setChatError(error instanceof Error ? error.message : "Conversations were deleted, but the list could not be refreshed.");
    }
    const openId = openChatId();
    // A chat opened since may be newer than the list just read.
    const openConversationGone = deletedIds.has(openId)
      || (openId === sessionId && authoritativeSessions && !authoritativeSessions.some((session) => session.id === openId));
    if (openId && openConversationGone) {
      resetConversation(false, { discardDraft: true });
      openUnattachedChatView();
    }
    if (failures.length) {
      for (const failure of failures) {
        void logCaughtDiagnostic("interface.sessions_page.caught_failure_21", "One conversation could not be deleted during a bulk delete.", failure.error, "sessions_page");
      }
      const primary = failures[0];
      const primaryError = primary.error;
      const detail = primaryError instanceof Error ? primaryError.message : "Core rejected the delete request.";
      setChatError({
        message: `${failures.length} of ${targets.length} conversations could not be deleted. ${primary.session.title}: ${detail.replace(/\s*Reference:\s*(?:err|req)_[A-Za-z0-9._:-]+\.?\s*$/i, "")}`,
        errorId: primaryError instanceof ApiError ? primaryError.errorId : undefined,
        requestId: primaryError instanceof ApiError ? primaryError.requestId : undefined,
        retryable: primaryError instanceof ApiError ? primaryError.retryable : undefined,
        code: primaryError instanceof ApiError ? primaryError.code : undefined,
        reasonCode: primaryError instanceof ApiError ? primaryError.reasonCode : undefined,
        operatorDetail: primaryError instanceof ApiError ? primaryError.operatorDetail : undefined,
        impact: primaryError instanceof ApiError ? primaryError.impact : undefined,
        recoveryAction: primaryError instanceof ApiError ? primaryError.recoveryAction : undefined,
        recoveryDestination: primaryError instanceof ApiError ? primaryError.recoveryDestination : undefined,
      });
    }
    setDeletingAllSessions(false);
  };

  const setConversationArchived = async (session: ChatSessionSummary, archived: boolean) => {
    if (!api || archivingSessionId) return;
    setSessionActionsId(undefined);
    setArchivingSessionId(session.id);
    setChatError(undefined);
    try {
      const updated = await api.setChatSessionArchived(session.id, archived, session.revision);
      setSessions((current) => current.map((item) => item.id === updated.id ? updated : item));
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_22", "A conversation could not be archived or restored.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : `Could not ${archived ? "archive" : "unarchive"} the conversation.`);
    } finally {
      setArchivingSessionId(undefined);
    }
  };

  // Hold sets this chat's current work aside while the rest of the project keeps working; release resumes what it paused and this chat's own paused goal.
  const setConversationHold = async (session: ChatSessionSummary, hold: boolean) => {
    if (!api || !engagement || prioritySessionId) return;
    setSessionActionsId(undefined);
    setPrioritySessionId(session.id);
    setChatError(undefined);
    try {
      if (hold) await api.projectHolds.holdChats(engagement.id, { sessionIds: [session.id] });
      else {
        const holder = chatHoldOf(session.id)?.sessionId ?? session.id;
        // Releasing this chat's own hold also resumes its goal paused before the hold.
        const { restoredGoals } = await api.projectHolds.releaseChats(engagement.id, { sessionIds: [holder], resumePaused: holder === session.id });
        const stayed = restoredGoals.find((item) => item.outcome.startsWith("left paused"));
        if (stayed) setListActionError(session, `Released, but the goal stayed paused: ${stayed.outcome.replace(/^left paused:\s*/, "")}`);
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.hold_failed", "A conversation could not be held or released.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : hold ? "Could not hold this conversation. Try again." : "Could not release this conversation. Try again.");
    } finally {
      setPrioritySessionId(undefined);
    }
  };
  const releaseAndSend = async () => {
    if (!api || !engagement || !activeChatHold) return;
    setChatError(undefined);
    try {
      await api.projectHolds.releaseChats(engagement.id, { sessionIds: [activeChatHold.sessionId] });
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.release_send_failed", "A held conversation could not be released before sending.", error, "sessions_page");
      setChatError(`${error instanceof Error ? error.message : "Could not release this conversation."} Your draft is kept.`);
      return;
    }
    await submit();
  };

  const [runtimePinBusy, setRuntimePinBusy] = useState(false);
  const [runtimePinShown, setRuntimePinShown] = useState<boolean>();
  const setRuntimePin = async (session: ChatSessionSummary, pinned: boolean) => {
    if (!api || runtimePinBusy) return;
    setRuntimePinBusy(true);
    setRuntimePinShown(pinned);
    setChatError(undefined);
    try {
      await routeGoalRuntime(api, session.id, pinned ? "release" : "auto", "Assistant settings");
      const updated = await api.getChatSession(session.id);
      setSessions(current => current.map(item => item.id === updated.id ? updated : item));
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.runtime_pin_failed", "A goal's runtime pin could not be saved.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : `Could not ${pinned ? "pin" : "unpin"} this goal's model. Try again.`);
    } finally {
      setRuntimePinShown(undefined);
      setRuntimePinBusy(false);
    }
  };

  const setConversationPriority = async (
    session: ChatSessionSummary,
    changes: { pinned?: boolean; flagColor?: ChatSessionSummary["flagColor"] | null; priority?: "high" | "normal" },
  ) => {
    if (!api || prioritySessionId) return;
    setSessionActionsId(undefined);
    setPrioritySessionId(session.id);
    setChatError(undefined);
    try {
      const updated = await withFreshSessionRevision(api, session.id, session.revision, revision => api.setChatSessionPriority(session.id, changes, revision));
      setSessions(current => current.map(item => item.id === updated.id ? updated : item));
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.priority_failed", "A conversation pin or flag could not be saved.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : "Could not save conversation priority. Try again.");
    } finally {
      setPrioritySessionId(undefined);
    }
  };

  const toggleBulkConversation = (id: string) => {
    setBulkSelectedIds(current => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
    setBulkActionNotice(undefined);
  };

  const applySelectedConversationAction = async () => {
    if (!api || !engagement || !bulkListReady || bulkActionBusy || !bulkSelectedIds.size) return;
    const ids = [...bulkSelectedIds];
    const action = bulkAction;
    const projectId = engagement.id;
    if (action === "delete") {
      const titles = ids.slice(0, 3).map(id => savedConversations.find(session => session.id === id)?.title ?? "Conversation");
      const approved = await confirm({
        title: `Delete ${ids.length} selected conversation${ids.length === 1 ? "" : "s"}?`,
        message: `This permanently deletes their messages and saved working memory. ${titles.join(", ")}${ids.length > 3 ? `, and ${ids.length - 3} more` : ""}.`,
        confirmLabel: `Delete ${ids.length} conversation${ids.length === 1 ? "" : "s"}`,
        tone: "danger",
      });
      if (!approved || activeEngagementIdRef.current !== projectId) return;
    }
    setBulkActionBusy(true);
    setBulkActionNotice(undefined);
    try {
      const result = await applyChatBulkAction(api, projectId, ids, action);
      if (activeEngagementIdRef.current !== projectId) return;
      setSessions(result.sessions.sort((left, right) => right.updatedAt.localeCompare(left.updatedAt)));
      fullListProjectRef.current = projectId;
      setSessionNextOffset(undefined);
      if (action === "delete") {
        for (const id of result.succeededIds) {
          chatPreviews.delete(id);
          chatImagePreviews.delete(id);
          draftStore.clear(chatDraftStorageKey(projectId, id, storageScope?.key));
          imageDrafts.discard(chatDraftStorageKey(projectId, id, storageScope?.key));
          clearChatFollowUps(scopedChatStorage, chatFollowUpStorageKey(projectId, id, storageScope?.key));
        }
        const openId = openChatId();
        if (openId && result.succeededIds.includes(openId)) {
          resetConversation(false, { discardDraft: true });
          openUnattachedChatView();
        }
      }
      setBulkSelectedIds(new Set(result.failures.map(failure => failure.id)));
      if (result.failures.length) {
        const first = result.failures[0];
        for (const failure of result.failures) {
          void logCaughtDiagnostic("interface.sessions_page.bulk_item_failed", `Could not update ${failure.title} during a selected conversation action.`, failure.error, "sessions_page");
        }
        setBulkActionNotice({ kind: "error", text: `${result.failures.length} of ${ids.length} conversations could not be updated. ${first.title} remains selected for retry.`, error: first.error });
      } else {
        const verb = action === "delete" ? "deleted" : action === "archive" ? "archived" : action === "restore" ? "restored"
          : action === "pin" ? "pinned" : action === "unpin" ? "unpinned" : action === "clear-flag" ? "cleared of flags"
            : action === "priority:high" ? "marked high priority" : action === "priority:normal" ? "set to normal priority" : "flagged";
        setBulkActionNotice({ kind: "success", text: `${ids.length} conversation${ids.length === 1 ? "" : "s"} ${verb}.` });
      }
    } catch (error) {
      if (activeEngagementIdRef.current === projectId) {
        void logCaughtDiagnostic("interface.sessions_page.bulk_action_failed", "Selected conversations could not be updated or verified.", error, "sessions_page");
        setBulkActionNotice({ kind: "error", text: `Could not verify the selected conversations in Core. ${error instanceof Error ? error.message : "Refresh the list and try again."}` });
      }
    } finally {
      if (activeEngagementIdRef.current === projectId) setBulkActionBusy(false);
    }
  };

  const toggleConversationPanel = () => {
    if (sidePanelOpen && matchMedia("(max-width: 1100px)").matches) {
      setMobileListOpen((current) => !current);
      return;
    }
    if (!conversationPanelOpen && sessionId && chatViewportRef.current) {
      const viewport = chatViewportRef.current;
      conversationPanelReadingPositionRef.current = {
        sessionId, scrollTop: viewport.scrollTop, scrollHeight: viewport.scrollHeight,
        followBottom: chatFollowBottomRef.current,
      };
    }
    setConversationPanelOpen((current) => {
      const next = !current;
      writeConversationPanelOpen(localStorage, next);
      return next;
    });
  };

  useLayoutEffect(() => {
    const saved = conversationPanelReadingPositionRef.current;
    if (conversationPanelOpen || !saved || saved.sessionId !== sessionId || !chatViewportRef.current) return;
    chatFollowBottomRef.current = saved.followBottom;
    chatViewportRef.current.scrollTop = saved.scrollTop;
    conversationPanelReadingPositionRef.current = undefined;
  }, [conversationPanelOpen, sessionId]);

  const closeConversationPanel = () => {
    setMobileListOpen(false);
    if (conversationPanelOpen) {
      setConversationPanelOpen(false);
      writeConversationPanelOpen(localStorage, false);
    }
  };

  const renamingSessionIdRef = useRef(renamingSessionId);
  renamingSessionIdRef.current = renamingSessionId;
  const startRenamingConversation = (session: ChatSessionSummary) => {
    setSessionActionsId(undefined);
    setRenamingSessionId(session.id);
    setRenameDraft(session.title);
    setRenameError(undefined);
  };

  const cancelRenamingConversation = () => {
    const cancelledSessionId = renamingSessionId;
    setRenamingSessionId(undefined);
    setRenameDraft("");
    setRenameError(undefined);
    if (cancelledSessionId) requestAnimationFrame(() => document.getElementById(`conversation-actions-trigger-${cancelledSessionId}`)?.focus());
  };

  const renameConversation = async (event: FormEvent, session: ChatSessionSummary) => {
    event.preventDefault();
    // A second submit while the first is in flight would reuse the same
    // expected revision and surface a false conflict.
    if (!api || renamingBusy || renamingSessionId !== session.id) return;
    const title = renameDraft.trim();
    if (!title) return;
    if (title === session.title) {
      cancelRenamingConversation();
      return;
    }
    setRenameError(undefined);
    setRenamingBusy(true);
    try {
      const updated = await withFreshSessionRevision(api, session.id, session.revision, revision => api.renameChatSession(session.id, {
        title,
        expectedRevision: revision,
      }));
      setSessions((current) => current.map((item) => item.id === updated.id ? updated : item));
      // A name field opened since on another conversation keeps its text.
      if (renamingSessionIdRef.current === session.id) {
        setRenamingSessionId(undefined);
        setRenameDraft("");
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_07", "A handled interface operation failed.", error, "sessions_page");
      if (renamingSessionIdRef.current === session.id) setRenameError(error instanceof Error ? error.message : "Could not rename the conversation.");
    } finally {
      setRenamingBusy(false);
    }
  };

  const exportConversation = async (session: ChatSessionSummary) => {
    if (!api || !engagement || exportingSessionId) return;
    setSessionActionsId(undefined);
    const approved = await confirm({
      title: `Export ${session.title}?`,
      message: "The Markdown transcript can contain sensitive prompts, responses, citations, and selected-context hashes. Tool artifacts and raw evidence stay in the project evidence bundle.",
      confirmLabel: "Export transcript",
    });
    if (!approved) return;
    setExportingSessionId(session.id);
    setChatError(undefined);
    try {
      const authoritative = await api.listChatMessages(session.id);
      const blob = new Blob([formatChatTranscript({
        session,
        engagementName: engagement.name,
        messages: authoritative,
      })], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = chatTranscriptFilename(session);
      anchor.click();
      globalThis.setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.transcript_export", "A saved assistant transcript could not be exported.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : "Could not export the saved transcript.");
    } finally {
      setExportingSessionId(undefined);
    }
  };

  const copyConversationLink = async (session: ChatSessionSummary) => {
    setSessionActionsId(undefined);
    const url = new URL(window.location.origin + window.location.pathname);
    url.searchParams.set("view", "chat");
    url.searchParams.set("session", session.id);
    try {
      await copySelectionText(url.toString());
      setMessageActionStatus("Conversation link copied without authentication material.");
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.link_copy", "A conversation link could not be copied.", error, "sessions_page");
      setListActionError(session, error instanceof Error ? error.message : "Could not copy the conversation link.");
    }
  };

  const stageAssistantSettings = (changes: AssistantSettingsPatch) => {
    setAssistantSettingsDraft(current => {
      if (current?.owner === assistantSettingsOwner) {
        return {...current, settings: {...current.settings, ...changes}};
      }
      return {
        owner: assistantSettingsOwner,
        revision: activeChatSession?.revision,
        baseline: {
          mcpServerIds: selectedMcpIds,
          excludedMcpServerIds: activeChatSession?.assistantConfig?.excludedMcpServerIds,
          mcpContextMode,
          hookIds: selectedHookIds,
        },
        settings: changes,
      };
    });
    setAssistantSettingsError(undefined);
    setAssistantSettingsStatus("");
  };

  const chooseSettingsRuntime = (backend: "provider" | "harness", profileId?: string) => {
    const profile = backend === "provider"
      ? enabledProviders.find(item => item.id === (profileId ?? runtimeProviderId)) ?? enabledProviders[0]
      : harnesses.find(item => item.id === (profileId ?? harnessId)) ?? harnesses[0];
    const nextModel = backend === "provider"
      ? providerDefaultModel(enabledProviders.find(item => item.id === profile?.id))
      : profile?.defaultModel?.trim() || profile?.models[0] || "";
    if (backend === "provider" && settingsBackend === "provider") {
      stageAssistantSettings({profileId: profile?.id ?? "", model: nextModel});
      return;
    }
    stageAssistantSettings({
      backend, profileId: profile?.id ?? "", model: nextModel,
      mcpServerIds: [], excludedMcpServerIds: [], hookIds: [],
      reasoningEffort: null, harnessReasoningEffort: null, harnessServiceTier: null,
      harnessMode: null, harnessCyberAccessProgram: "automatic", harnessSessionId: "",
      ...(backend !== settingsBackend ? {
        allowSubagents: false, subagentProviderId: null, subagentHarnessProfileId: null,
        subagentModel: null, subagentReasoningEffort: null, maxActiveSubagents: null,
        toolsEnabled: false,
      } : {}),
    });
  };

  const chooseSettingsModel = (next: string) => {
    if (settingsBackend === "provider") {
      stageAssistantSettings({model: next, profileId: settingsProfileId});
      return;
    }
    const options = settingsHarness?.modelOptions?.find(item => item.model === next);
    stageAssistantSettings({
      model: next, profileId: settingsProfileId, harnessSessionId: "",
      harnessReasoningEffort: options?.reasoningEfforts.some(item => item.id === settingsHarnessEffort) ? settingsHarnessEffort : null,
      harnessServiceTier: options?.serviceTiers.some(item => item.id === settingsHarnessSpeed) ? settingsHarnessSpeed : null,
      harnessCyberAccessProgram: settingsCyberAccess !== "automatic" && options?.cyberAccessPrograms?.includes(settingsCyberAccess)
        ? settingsCyberAccess : "automatic",
    });
  };

  const updateSettingsMcp = (nextIds: string[]) => {
    const excluded = new Set(settingsExcludedMcpIds);
    for (const id of settingsMcpIds) if (!nextIds.includes(id)) excluded.add(id);
    for (const id of nextIds) excluded.delete(id);
    stageAssistantSettings({
      mcpServerIds: nextIds,
      ...(settingsBackend === "provider" ? {excludedMcpServerIds: [...excluded]} : {}),
    });
  };

  const ensureNotebookConsent = async (nextIds: string[], currentIds: string[]): Promise<boolean> => {
    if (!api || !engagement) return false;
    const notebook = mcpServers.find(item => item.projectId === engagement.id && nextIds.includes(item.id) && !currentIds.includes(item.id));
    if (!notebook) return true;
    const policy = await api.getAutomationPolicy(engagement.id);
    if (policy.executionMode !== "host" || policy.hostAccessAcknowledged) return true;
    const approved = await confirm({title: `Allow Host notebooks in ${engagement.name}?`, message: "Python cells will run as the Nebula server's OS user and can access files and networks allowed by that account. This one-time project approval is also shown in Project settings.", confirmLabel: "Allow Host access"});
    if (!approved) return false;
    await api.updateAutomationPolicy(engagement.id, {executionMode: "host", hostAccessAcknowledged: true, approvalPolicy: policy.approvalPolicy, networkEnabled: policy.networkEnabled, runnerProfileId: policy.runnerProfileId, vpnProfileId: policy.vpnProfileId, maxTimeoutMs: policy.maxTimeoutMs, expectedRevision: policy.revision});
    return true;
  };

  const saveAssistantSettings = async () => {
    if (!api || !engagement || !settingsChanges || !settingsProfileId || !settingsModel || assistantSettingsSaveRef.current) return;
    const targetSessionId = sessionId || requestedSessionId;
    const generation = sessionSelectionGenerationRef.current;
    // Reloading the same conversation, as after another client's turn, keeps this save current.
    const isCurrent = () => activeEngagementIdRef.current === engagement.id && (sessionSelectionGenerationRef.current === generation
      || Boolean(targetSessionId) && activeSessionIdRef.current === targetSessionId);
    const {harnessSessionId: editedHarnessSession, ...patch} = settingsChanges;
    const draftBaseline = assistantSettingsDraft?.baseline;
    assistantSettingsSaveRef.current = true;
    setAssistantSettingsBusy(true);
    setAssistantSettingsError(undefined);
    setAssistantSettingsStatus("Saving settings…");
    try {
      const current = targetSessionId ? await api.getChatSession(targetSessionId) : undefined;
      if (!isCurrent()) return;
      if (current && current.engagementId !== engagement.id) throw new Error("The conversation belongs to another project.");
      if (current && draftBaseline && current.revision !== assistantSettingsDraft?.revision && patch.backend === undefined) {
        const selections = rebaseAssistantSelections(draftBaseline, {
          mcpServerIds: patch.mcpServerIds ?? draftBaseline.mcpServerIds,
          excludedMcpServerIds: patch.excludedMcpServerIds ?? undefined,
          mcpContextMode: patch.mcpContextMode ?? undefined,
          hookIds: patch.hookIds ?? draftBaseline.hookIds,
        }, current.assistantConfig ?? {
          mcpServerIds: current.mcpServerIds,
          hookIds: current.hookIds,
          mcpContextMode: current.mcpContextMode ?? "on_demand",
        });
        delete patch.mcpServerIds;
        delete patch.excludedMcpServerIds;
        delete patch.mcpContextMode;
        delete patch.hookIds;
        if (settingsBackend === "harness") delete selections.excludedMcpServerIds;
        Object.assign(patch, selections);
      }
      if (patch.mcpServerIds && !await ensureNotebookConsent(patch.mcpServerIds, current?.mcpServerIds ?? selectedMcpIds)) {
        if (isCurrent()) setAssistantSettingsStatus("");
        return;
      }
      if (!isCurrent()) return;
      const runtimeChanged = current && patch.model !== undefined && (
        current.backend !== settingsBackend || (current.providerId ?? current.harnessProfileId) !== settingsProfileId || current.model !== settingsModel
      );
      if (settingsBackend === "provider" && settingsProvider && (patch.model !== undefined || patch.profileId !== undefined)) {
        await allowSettingsModel(settingsProvider, settingsModel);
      }
      if (!isCurrent()) return;
      let confirmationToken: string | undefined;
      if (runtimeChanged && settingsBackend === "provider") {
        setAssistantSettingsStatus("Checking model…");
        const toolsEnabled = patch.toolsEnabled ?? Boolean(current.assistantConfig?.toolsEnabled ?? current.toolsEnabled);
        const check = () => api.preflightChatRuntimeSwitch(current.id, {
          providerId: settingsProfileId, model: settingsModel, toolsEnabled, expectedSessionRevision: current.revision,
        });
        let review = await check();
        if (review.reasonCode === "model_not_tool_verified" || current.isControlAssistant) {
          if (providerModelVerification(settingsProvider, settingsModel)?.status !== "verified") {
            if (!isCurrent()) return;
            setAssistantSettingsStatus("Verifying model tools…");
            await reverifyProvider(settingsProfileId, settingsModel);
            review = await check();
          }
        }
        if (!isCurrent()) return;
        if (!review.compatible) throw new Error(review.reason ?? "This model cannot serve the conversation.");
        if (review.requiresCompactionConfirmation && !await confirm({
          title: "Switch model and compact context?",
          message: `${settingsModel} has room for ${review.targetInputTokens?.toLocaleString() ?? "fewer"} active input tokens. This conversation currently uses about ${review.estimatedActiveInputTokens.toLocaleString()}. Nebula keeps the full transcript and compacts the active context before the next message.`,
          confirmLabel: "Switch and compact",
        })) {
          if (isCurrent()) setAssistantSettingsStatus("");
          return;
        }
        confirmationToken = review.confirmationToken;
      }
      if (!isCurrent()) return;
      setAssistantSettingsStatus("Saving settings…");
      let saved: ChatSessionSummary | undefined;
      let attachedHarnessSession: string | undefined;
      const defaults = assistantSettingsDefaults(patch, settingsBackend);
      if (current) {
        const result = Object.keys(patch).length
          ? await api.updateChatAssistantConfig(current.id, current.revision, patch, {confirmationToken, preserveSelection: true})
          : undefined;
        const observed = result ? result.session ?? await api.getChatSession(current.id) : current;
        saved = observed;
        if (isCurrent()) setSessions(items => mergeRecentListedSessions(items, [observed]));
      } else {
        if (editedHarnessSession !== undefined && isCurrent()) {
          attachedHarnessSession = await selectHarnessSession(editedHarnessSession, settingsProfileId, settingsModel);
        }
        await rememberAssistantDefaults(defaults, true);
      }
      if (!isCurrent()) return;
      if (!saved?.pendingRuntimeSwitch) {
        if (engagement) runtimeDefaultEngagementRef.current = engagement.id;
        setRuntimeKind(saved?.backend ?? settingsBackend);
        setProviderId(saved?.providerId ?? (settingsBackend === "provider" ? settingsProfileId : ""));
        setHarnessId(saved?.harnessProfileId ?? (settingsBackend === "harness" ? settingsProfileId : ""));
        if (saved) setHarnessSessionId(saved.harnessSessionId ?? "");
        else if (attachedHarnessSession !== undefined) setHarnessSessionId(attachedHarnessSession);
        setModel(saved?.model ?? settingsModel);
        setHarnessMode(saved?.assistantConfig?.harnessMode ?? settingsHarnessMode);
        if (!saved) {
          setReasoningEffort(settingsReasoningEffort);
          setHarnessReasoningEffort(settingsHarnessEffort);
          setHarnessServiceTier(settingsHarnessSpeed);
          const program = settingsCyberAccess === "automatic" ? "" : settingsCyberAccess;
          newChatCyberAccessRef.current = { projectId: engagement.id, harnessId: settingsProfileId, model: settingsModel, program };
          setHarnessCyberAccessProgram(program);
          setPlanningEnabled(settingsPlanning);
          setAllowAgentMessaging(settingsAgentMessaging);
          setAllowSubagents(settingsSubagents.enabled);
          setSubagentProviderId(settingsSubagents.providerId);
          setSubagentHarnessId(settingsSubagents.harnessId ?? "");
          setSubagentModel(settingsSubagents.model);
          setSubagentLimit(settingsSubagents.limit);
          setSubagentReasoningEffort(settingsSubagents.reasoningEffort);
          setSelectedMcpIds(settingsMcpIds);
          setMcpContextMode(settingsMcpMode);
          setSelectedHookIds(settingsHookIds);
        }
      }
      setAssistantSettingsDraft(undefined);
      setAssistantSettingsStatus(saved?.pendingRuntimeSwitch
        ? "Saved · applies after current work."
        : "Assistant settings saved. Applies to your next message.");
      if (saved && Object.keys(defaults).length) void rememberAssistantDefaults(defaults);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions.assistant_settings_save_failed", "Assistant settings could not be saved.", error, "assistant_settings");
      if (isCurrent()) {
        setAssistantSettingsStatus("");
        setAssistantSettingsError(error instanceof Error ? error.message : "Could not save Assistant settings. Try again.");
      }
    } finally {
      assistantSettingsSaveRef.current = false;
      setAssistantSettingsBusy(false);
    }
  };

  const modelDiscoveryInProgress = settingsBackend === "provider" && discoveringProviderId === settingsProfileId;
  const selectedModelIsUnavailable = Boolean(settingsModel && settingsProvider && !settingsProvider.models.includes(settingsModel));
  const selectedModelSummary = modelCatalogSummary(settingsModel, settingsProvider?.modelDescriptors);
  const unlistedProviderModels = settingsProvider?.modelAllowlist.length
    ? (settingsProvider.availableModels ?? []).filter(item => !settingsProvider.models.includes(item))
    : [];
  const modelDescriptions = new Map(settingsProvider?.modelDescriptors?.map(item => [item.id, item.description]) ?? []);
  const providerPickerOptions: ModelPickerOption[] = [
    ...(selectedModelIsUnavailable && !unlistedProviderModels.includes(settingsModel) ? [{ id: settingsModel, label: `${settingsModel} · saved model`, group: "saved" as const }] : []),
    ...(settingsProvider?.models ?? []).map(id => ({ id, label: modelOptionLabel(id, settingsProvider?.modelDescriptors), searchText: modelDescriptions.get(id), group: "allowed" as const })),
    ...unlistedProviderModels.map(id => ({ id, label: modelOptionLabel(id, settingsProvider?.modelDescriptors), searchText: modelDescriptions.get(id), group: "more" as const })),
  ];

  const allowSettingsModel = async (provider: NonNullable<typeof settingsProvider>, nextModel: string) => {
    if (!provider.modelAllowlist.length || provider.modelAllowlist.includes(nextModel)) return;
    await updateProvider(provider.id, {
      name: provider.name,
      providerType: provider.providerType,
      endpoint: provider.endpoint,
      local: provider.local,
      defaultModel: provider.defaultModel,
      modelAllowlist: [...provider.modelAllowlist, nextModel],
      credentialEnv: provider.credentialRef ? undefined : provider.credentialEnv,
      credentialRef: provider.credentialRef,
      permitsSensitiveData: provider.permitsSensitiveData,
      autoShareToolResults: provider.autoShareToolResults,
      retention: provider.retention,
      residency: provider.residency,
      options: provider.options,
      metadata: provider.metadata,
      expectedRevision: provider.revision,
    });
  };
  const modelPlaceholder = modelDiscoveryInProgress
    ? "Discovering models…"
    : providerPickerOptions.length ? "Select model" : settingsProvider ? "No models discovered" : "Select provider first";

  const loadHistoricalHarnessActivity = async (message: ConversationMessage) => {
    const turnId = message.harnessTurnId;
    if (!api || !turnId || historicalActivityAbortRef.current.has(turnId) || historicalActivityState[turnId] === "loaded") return;
    const selectionGeneration = sessionSelectionGenerationRef.current;
    const controller = new AbortController();
    historicalActivityAbortRef.current.set(turnId, controller);
    setHistoricalActivityState((current) => ({ ...current, [turnId]: "loading" }));
    setHistoricalActivityErrors((current) => {
      const next = { ...current };
      delete next[turnId];
      return next;
    });
    try {
      const [page, interactions] = await Promise.all([
        api.getHarnessTurnEvents(turnId, 0, controller.signal),
        api.listHarnessInteractions(turnId, controller.signal),
      ]);
      if (controller.signal.aborted || sessionSelectionGenerationRef.current !== selectionGeneration) return;
      if (message.recoveredHarnessTurn) {
        const partial = page.events.filter(event => event.type === "message_delta").map(event => event.delta ?? "").join("");
        setMessages(current => current.map(row => row.id === message.id && row.recoveredHarnessTurn ? { ...row, content: partial } : row));
      }
      const restored = page.events.reduce(
        (items, event) => isTimelineActivity(event)
          ? reduceHarnessActivity(items, event, message.id)
          : items,
        [] as HarnessActivityItem[],
      );
      setActivityItems((current) => [
        ...current.filter((item) => item.turnId !== turnId),
        ...restored,
      ]);
      setHarnessInteractions((current) => [
        ...current.filter((interaction) => interaction.harnessTurnId !== turnId),
        ...interactions,
      ]);
      setHistoricalActivityState((current) => ({ ...current, [turnId]: "loaded" }));
    } catch (error) {
      if (controller.signal.aborted || sessionSelectionGenerationRef.current !== selectionGeneration) return;
      void logCaughtDiagnostic("interface.sessions_page.historical_activity", "Historical harness activity could not be loaded.", error, "sessions_page");
      setHistoricalActivityState((current) => ({ ...current, [turnId]: "failed" }));
      setHistoricalActivityErrors((current) => ({
        ...current,
        [turnId]: error instanceof Error ? error.message : "Could not load this turn's work details.",
      }));
    } finally {
      if (historicalActivityAbortRef.current.get(turnId) === controller) historicalActivityAbortRef.current.delete(turnId);
    }
  };

  useEffect(() => {
    // Read recent durable work so empty greetings do not retain placeholder cards.
    // Older turns remain explicitly discoverable through Inspect saved work.
    if (!api || loadingHistory || coreState !== "online") return;
    for (const message of messages.slice(-20)) {
      if (message.role === "assistant" && (message.durable || message.recoveredHarnessTurn) && message.harnessTurnId && !historicalActivityState[message.harnessTurnId]) void loadHistoricalHarnessActivity(message);
    }
  }, [api, sessionId, messages.length, loadingHistory, coreState]);

  const prepareChatImage = (id: string, settled: ConversationMessage[]) => {
    const viewport = chatViewportRef.current;
    if (!viewport || !settled.length || embeddedSideChat) return;
    const width = chatImageWidth(viewport);
    if (width < 160) return;
    const palette = chatImagePalette(viewport);
    const key = chatImageKey(settled, width, palette);
    const revision = sessions.find((item) => item.id === id)?.revision;
    if (chatImagePreviews.get(id)?.key === key && chatImagePreviews.get(id)?.revision === revision) return;
    const previous = imageBuildsRef.current.get(id);
    if (previous?.key === key) return;
    previous?.controller.abort();
    const controller = new AbortController();
    imageBuildsRef.current.set(id, {key, controller});
    void renderChatImagePreview(settled, width, palette, revision, controller.signal).then((image) => {
      if (!image) return;
      if (controller.signal.aborted || imageBuildsRef.current.get(id)?.controller !== controller) image.dispose();
      else {
        chatImagePreviews.set(id, image);
        performance.mark(`nebula.chat_image.ready:${id}`);
      }
    }).catch((error) => {
      void logCaughtDiagnostic("interface.chat.image_preview_failed", "A conversation image preview could not be rendered.", error, "sessions_page");
    }).finally(() => {
      if (imageBuildsRef.current.get(id)?.controller === controller) imageBuildsRef.current.delete(id);
    });
  };

  useEffect(() => {
    if (!sessionId || loadingHistory || !sessionReadReady || sending || pendingResponse || waitingCallback || pendingSubagentApproval
      || harnessInteractions.some((item) => item.status === "pending") || embeddedSideChat || !messages.some((item) => item.durable)) return;
    const settled = messages.filter((item) => item.durable);
    // Text measurement is deferred until the operator is idle; a cold chat
    // switch never waits for rasterization.
    const timer = window.setTimeout(() => prepareChatImage(sessionId, settled), 500);
    return () => window.clearTimeout(timer);
  }, [sessionId, loadingHistory, sessionReadReady, sending, pendingResponse, waitingCallback, pendingSubagentApproval, harnessInteractions, messages, embeddedSideChat, sessions, chatImagePreviews]);

  const selectSession = async (id: string, updateUrl = true, preserveTranscript = false, intent: "operator" | "restore" = "operator", verifiedSummary?: ChatSessionSummary) => {
    explicitNewConversationRef.current = false;
    if (!id) {
      newConversation();
      return;
    }
    if (!api) return;
    if (previewOwnerRef.current === sessionId && !loadingHistory && sessionReadReady) {
      const durable = messages.filter(message => message.durable);
      const durableIds = new Set(durable.map(message => message.id));
      // The mobile Conversations drawer can shrink the transcript viewport to
      // a few pixels without making its clientHeight zero. Keep the last
      // reading position from before the drawer covered the transcript.
      const viewport = chatViewportRef.current;
      const lastPosition = chatReadingPositionRef.current.sessionId === sessionId ? chatReadingPositionRef.current : undefined;
      const beforePanel = conversationPanelOpen && conversationPanelReadingPositionRef.current?.sessionId === sessionId
        ? conversationPanelReadingPositionRef.current : undefined;
      const visibleViewport = !mobileListOpen && !beforePanel && Boolean(viewport?.clientHeight);
      const savedText = activeImagePreview && restoredScrollRef.current?.followBottom === false
        ? restoredScrollRef.current : undefined;
      const imageRange = savedText && viewport ? Math.max(1, activeImagePreview!.height - viewport.clientHeight) : 1;
      const textRange = savedText && viewport ? Math.max(1, savedText.scrollHeight - viewport.clientHeight) : 1;
      const initialImageTop = savedText && viewport
        ? imageInitialScrollRef.current?.sessionId === sessionId
          ? imageInitialScrollRef.current.scrollTop
          : savedText.scrollTop / textRange * imageRange
        : 0;
      const visibleTextTop = savedText && viewport
        ? Math.max(0, savedText.scrollTop + (viewport.scrollTop - initialImageTop) * textRange / imageRange)
        : viewport?.scrollTop ?? 0;
      chatPreviews.set(sessionId, {
        messages: durable,
        toolCards: toolCards.filter(card => durableIds.has(card.assistantId)),
        scrollTop: beforePanel?.scrollTop ?? (visibleViewport ? visibleTextTop : lastPosition?.scrollTop ?? 0),
        scrollHeight: beforePanel?.scrollHeight ?? (savedText?.scrollHeight ?? viewport?.scrollHeight ?? 0),
        followBottom: beforePanel?.followBottom ?? (visibleViewport ? chatFollowBottomRef.current : lastPosition?.followBottom ?? true),
      });
      conversationPanelReadingPositionRef.current = undefined;
      if (!sending && !pendingResponse && !waitingCallback && !pendingSubagentApproval
        && !harnessInteractions.some((item) => item.status === "pending")) prepareChatImage(sessionId, durable);
      else chatImagePreviews.delete(sessionId);
    }
    const preview = chatPreviews.get(id);
    imageRevealRef.current = undefined;
    imageInitialScrollRef.current = undefined;
    const listed = sessionsRef.current.find(session => session.id === id);
    const summary = listed && (!verifiedSummary || listed.revision >= verifiedSummary.revision)
      ? listed : verifiedSummary;
    initialTailSessionRef.current = undefined;
    const image = preview && !preserveTranscript ? chatImagePreviews.get(id) : undefined;
    const viewport = chatViewportRef.current;
    const imageWidth = image && viewport && mobileListOpen ? image.width : viewport ? chatImageWidth(viewport) : 0;
    const matchingImage = image && viewport && image.revision === summary?.revision
      && image.key === chatImageKey(preview!.messages, imageWidth, chatImagePalette(viewport)) ? image : undefined;
    setActiveImagePreview(matchingImage);
    restoredScrollRef.current = preview;
    previewOwnerRef.current = "";
    // Cached durable messages remain usable while Core reconciles authoritative
    // history and actionable state in the background.
    setSessionReadReady(Boolean(preview));
    const selectionGeneration = sessionSelectionGenerationRef.current + 1;
    sessionSelectionGenerationRef.current = selectionGeneration;
    const measureSwitch = id !== sessionId;
    if (measureSwitch) {
      beginChatSwitchMeasure();
      chatSwitchMeasuresRef.current = [{
        generation: selectionGeneration,
        sessionId: id,
        phase: "preview",
        expectedMessageIds: (preserveTranscript ? messages : preview?.messages ?? []).map((message) => message.id),
      }];
    }
    setApprovalDecisionBusy(false);
    const selectionIsCurrent = () => sessionSelectionGenerationRef.current === selectionGeneration;
    sessionLoadAbortRef.current?.abort();
    historicalActivityAbortRef.current.forEach((controller) => controller.abort());
    historicalActivityAbortRef.current.clear();
    const loadController = new AbortController();
    sessionLoadAbortRef.current = loadController;
    followUpAutoDrainRef.current = false;
    followUpDrainIdRef.current = undefined;
    detachActiveChatStream();
    setSending(false);
    setSessionId(id);
    setResolvedApproval(undefined);
    setConversationOpen(true);
    if (updateUrl) {
      if (intent === "restore") chatToolsRestorationRef.current = id;
      pendingSessionNavigationRef.current = id;
      openSessionChatView(id);
    }
    setLoadingHistory(true);
    setHistoryRequestPending(true);
    setHistoryBeforeId(undefined);
    setHasOlderHistory(false);
    setOlderHistoryLoading(false);
    setOlderHistoryError(undefined);
    setTranscriptRuntimeWait(0);
    transcriptRuntimeSessionRef.current = undefined;
    setChatError(undefined);
    setFailedProviderRecovery(undefined);
    setHarnessProgress(undefined);
    setTaskPlans([]);
    setPlanDirectives([]);
    setHarnessActivity(undefined);
    if (!preserveTranscript) { setMessages(preview?.messages ?? []); setReplacedMessages([]); }
    setToolCards(preview?.toolCards ?? []);
    // Restoring a URL session can finish after the operator opens the drawer.
    // Only a deliberate selection should dismiss it.
    if (updateUrl && intent === "operator") setMobileListOpen(false);
    setActivityItems([]);
    setHarnessInteractions([]);
    setPendingResponse(undefined);
    setInterruptedRecovery(undefined);
    setWaitingCallback(undefined);
    setHookExecutions([]);
    setHistoricalActivityState({});
    setHistoricalActivityErrors({});
    harnessFollowDetachRef.current?.();
    harnessFollowDetachRef.current = undefined;
    if (summary) {
      const next = summary.assistantConfig;
      setRuntimeKind(summary.backend);
      setProviderId(next?.backend === "provider" ? next.profileId : summary.providerId ?? "");
      setHarnessId(next?.backend === "harness" ? next.profileId : summary.harnessProfileId ?? "");
      setHarnessSessionId(summary.harnessSessionId ?? "");
      setModel(next?.backend === summary.backend ? next.model : summary.model ?? "");
      setSelectedMcpIds(next?.mcpServerIds ?? summary.mcpServerIds);
      setMcpContextMode(next?.mcpContextMode ?? summary.mcpContextMode ?? "on_demand");
      setSelectedHookIds(next?.hookIds ?? summary.hookIds);
      if (next) setHarnessMode(next.harnessMode ?? "");
      setPlanningEnabled(next?.planningEnabled ?? summary.planningEnabled === true);
    }
    let authoritativeHistoryLoaded = false;
    try {
      const prefetched = entry?.api === api && entry.projectId === engagement?.id && entry.sessionId === id
        ? entry.takeHistory(summary?.revision) : undefined;
      if (!selectionIsCurrent()) return;
      const earlyHistory = prefetched?.ready ?? (prefetched ? await prefetched.result : undefined);
      if (!selectionIsCurrent()) return;
      const recent = earlyHistory ?? await readRecentChatHistory(api, id, loadController.signal);
      if (!selectionIsCurrent()) return;
      const pendingTurnResult = api.getPendingChatTurn(id, loadController.signal).then(
        (turn) => ({turn} as const),
        (error: unknown) => ({error} as const),
      );
      setHistoryBeforeId(recent.beforeId);
      setHasOlderHistory(recent.hasOlder);
      const replacedHistory = recent.replaced;
      const activeHistory = recent.active;
      const readable = async (history: PersistedChatMessage[]) => {
        const savedMessages = history.map(persistedMessage);
        return savedMessages.some(message => message.role === "user" && message.harnessTurnId)
          ? recoverHarnessHistory(savedMessages, turnId => api.getHarnessTurn(turnId, loadController.signal))
          : savedMessages;
      };
      const recoveredHistory = await readable(activeHistory);
      if (!selectionIsCurrent()) return;
      const savedToolCards = (history: PersistedChatMessage[]): ToolLifecycleCard[] => history.flatMap((message) => message.role === "assistant"
        ? (message.toolResults ?? []).map((result) => ({
            assistantId: message.id,
            toolCallId: result.toolCallId,
            capability: result.capability,
            displayName: result.displayName,
            status: result.status,
            summary: result.summary,
            evidenceIds: result.evidenceIds,
            resultArtifactId: result.resultArtifactId,
            artifacts: [],
            receipt: result.receipt,
          }))
        : []);
      const restoredToolCards = savedToolCards(activeHistory);
      if (measureSwitch) {
        chatSwitchMeasuresRef.current.push({
          generation: selectionGeneration,
          sessionId: id,
          phase: "authoritative",
          expectedMessageIds: recoveredHistory.map((message) => message.id),
        });
      }
      if (matchingImage && chatViewportRef.current) imageRevealRef.current = {image: matchingImage, scrollTop: chatViewportRef.current.scrollTop};
      const showHistory = () => {
        setReplacedMessages(replacedHistory);
        setMessages(recoveredHistory);
        setToolCards(restoredToolCards);
        setActiveImagePreview(undefined);
        setHistoryRequestPending(false);
      };
      if (earlyHistory) {
        if (!sessionId && !embeddedSideChat && !preserveTranscript && !preview
          && !searchParams.has("message") && !searchParams.has("turn")) initialTailSessionRef.current = id;
        showHistory();
      } else startTransition(showHistory);
      authoritativeHistoryLoaded = true;
      historyReadGenerationRef.current = selectionGeneration;
      const pendingResult = await pendingTurnResult;
      if ("error" in pendingResult) {
        if (!loadController.signal.aborted) {
          void logCaughtDiagnostic("interface.sessions_page.caught_failure_08", "A handled interface operation failed.", pendingResult.error, "sessions_page");
        }
        throw pendingResult.error;
      }
      const pendingTurn = pendingResult.turn;
      // A turn that settled between the two reads is in neither: the history
      // still ends with its question, and no pending turn is left to follow.
      // Read once more and add its answer.
      const question = activeHistory.at(-1);
      if (!pendingTurn && question?.role === "user") {
        const settled = (await readRecentChatHistory(api, id, loadController.signal)).active;
        if (!selectionIsCurrent()) return;
        const later = settled.slice(settled.findIndex((message) => message.id === question.id) + 1);
        const nextQuestion = later.findIndex((message) => message.role === "user");
        const saved = nextQuestion < 0 ? later : later.slice(0, nextQuestion);
        if (saved.length && later.length < settled.length) {
          const answer = await readable(saved);
          if (!selectionIsCurrent()) return;
          // Anything sent during this read stays, below the answer.
          setMessages((current) => {
            const at = current.findIndex((message) => message.id === question.id);
            const added = answer.filter((message) => !current.some((item) => item.id === message.id));
            return at < 0 || !added.length ? current : [...current.slice(0, at + 1), ...added, ...current.slice(at + 1)];
          });
          setToolCards((current) => [...savedToolCards(saved), ...current]);
        }
      }
      // Restore the exact durable request, independently of the workspace catalog cache.
      // useSessionState owns the authoritative snapshot. Avoid issuing a second
      // state read here; the durable turn already carries the approval identity
      // needed for immediate restoration.
      const restoredApprovalId = pendingTurn?.approvalId;
      const approvalRecord = restoredApprovalId
        ? await api.getApproval(restoredApprovalId, loadController.signal)
        : undefined;
      if (!selectionIsCurrent()) return;
      const approval = approvalRecord?.status === "pending" ? approvalRecord : undefined;
      const decisionRecorded = approvalRecord && !approval && pendingTurn?.status === "waiting_approval";
      if (decisionRecorded) setResolvedApproval({ id: approvalRecord.id, status: approvalRecord.status, turnId: pendingTurn.id, harnessTurnId: pendingTurn.harnessTurnId });
      if (summary) {
        const hookLoader = pendingTurn
          ? api.listChatHookExecutions(pendingTurn.id, loadController.signal)
          : api.listSessionHookExecutions(id, loadController.signal);
        void hookLoader
          .then(items => { if (selectionIsCurrent()) setHookExecutions(items); })
          .catch(error => {
            if (!loadController.signal.aborted) void logCaughtDiagnostic("interface.chat.hook_outcomes_failed", "Hook outcomes could not be loaded.", error, "chat-hooks");
          });
      }
      if (pendingTurn && summary?.backend === "provider") {
        const assistantId = makeId("assistant-pending");
        const resumeRequest: ChatCompletionRequest = {
          backend: "provider",
          providerId: summary.providerId,
          engagementId: engagement?.id,
          sessionId: id,
          model: summary.model,
          messages: [],
          toolsEnabled: true,
        };
        setMessages((current) => [...withoutTurnOutcome(current, pendingTurn.id), {
          id: assistantId,
          role: "assistant",
          content: ["waiting_approval", "waiting_callback"].includes(pendingTurn.status) ? pendingTurn.content : "",
          reasoning: ["waiting_approval", "waiting_callback"].includes(pendingTurn.status) ? pendingTurn.reasoning : "",
          createdAt: pendingTurn.startedAt ?? new Date().toISOString(),
          citations: [],
          state: pendingTurn.status === "waiting_approval" ? "waiting_approval" : ["interrupted", "failed"].includes(pendingTurn.status) ? "error" : "streaming",
          detail: pendingTurn.status === "queued"
            ? `${pendingTurn.admissionReason ?? "Waiting for Core capacity"}${pendingTurn.queuePosition ? ` · position ${pendingTurn.queuePosition}` : ""}`
            : ["interrupted", "failed"].includes(pendingTurn.status) ? pendingTurn.error : undefined,
          interrupted: pendingTurn.status === "interrupted",
          durable: false,
        }]);
        const savedToolCalls = pendingTurn.toolCalls ?? [];
        const savedToolIds = new Set(savedToolCalls.map((call) => call.toolCallId));
        setToolCards([...restoredToolCards,
          ...savedToolCalls.map((call) => ({
            assistantId,
            toolCallId: call.toolCallId,
            capability: call.capability,
            displayName: call.displayName,
            arguments: call.arguments,
            status: call.status,
            summary: call.summary,
            evidenceIds: [],
            artifacts: [],
          })),
          ...pendingTurn.toolCallIds.filter((toolCallId) => !savedToolIds.has(toolCallId)).map((toolCallId) => ({
            assistantId,
            toolCallId,
            capability: "Command runtime",
            status: pendingTurn.status === "waiting_approval" ? "waiting_approval" : ["interrupted", "failed"].includes(pendingTurn.status) ? "failed" : "running",
            evidenceIds: [],
            artifacts: [],
          })),
        ]);
        if (pendingTurn.status === "failed") {
          setPendingResponse(undefined);
          setChatError(pendingTurn.error ?? "The provider did not return a final answer.");
          setFailedProviderRecovery({ turnId: pendingTurn.id, assistantId, request: resumeRequest });
        } else if (pendingTurn.status === "interrupted") {
          setPendingResponse(undefined);
          setInterruptedRecovery({ turn: pendingTurn, assistantId, request: resumeRequest });
        } else if (decisionRecorded) {
          activeProviderTurnIdRef.current = pendingTurn.id;
          setSending(true);
        } else if (pendingTurn.status === "waiting_approval") {
          setPendingResponse({
            turnId: pendingTurn.id,
            assistantId,
            userId: "",
            request: resumeRequest,
            approval: approval ?? { id: pendingTurn.approvalId },
          });
        } else if (pendingTurn.status === "waiting_callback") {
          const restoredWaitSummary = pendingTurn.waitSummary
            ?? (pendingTurn.waitKind === "subagents" ? "Waiting for delegated work."
              : pendingTurn.waitKind === "reply" ? "Waiting for the delegating assistant to reply."
                : "Waiting for the command to POST results.");
          setWaitingCallback({
            turnId: pendingTurn.id,
            assistantId,
            resultsUrl: pendingTurn.resultsUrl,
            processId: pendingTurn.processId,
            toolCallId: pendingTurn.toolCallIds[0] ?? "",
            // A subagent wait saved its own status line; only a command
            // callback falls back to the command's.
            summary: pendingTurn.waitKind === "subagents"
              ? delegatedWaitSummary(restoredWaitSummary)
              : restoredWaitSummary,
            kind: pendingTurn.waitKind,
          });
        } else {
          setPendingResponse(undefined);
          activeProviderTurnIdRef.current = pendingTurn.id;
          setSending(true);
          // The follow owns the viewer transport until it ends, so the page
          // knows when no viewer is attached to Core's active turn.
          const restore = beginGuardedStream({ generation: sessionSelectionGenerationRef, abort: abortRef, backend: streamBackendRef }, "provider");
          void api.followChatTurn(
            pendingTurn.id,
            resumeRequest,
            restore.guard((streamEvent) => applyChatEvent(streamEvent, assistantId, "", resumeRequest)),
            restore.controller.signal,
          ).then(async (response) => {
            if (restore.isCurrent() && response?.sessionId) await refreshSessions(response.sessionId);
          }).catch((error) => {
            void logCaughtDiagnostic("interface.sessions_page.caught_failure_09", "A handled interface operation failed.", error, "sessions_page");
            if (!restore.isCurrent() || restore.controller.signal.aborted) return;
            if (error instanceof ApiError && error.status === 409) {
              // Core has no stream to replay for this turn in this process:
              // it runs without one (a scheduled occurrence) or it has just
              // settled. The bubble keeps showing work, and the session
              // snapshot reloads the transcript once the turn settles.
              refreshSessionState();
              return;
            }
            setChatError(streamErrorNotice(error, "Could not restore the pending response."));
          }).finally(() => {
            restore.release();
            if (restore.isCurrent()) { setSending(false); setChatReconnecting(false); }
          });
        }
      } else if (pendingTurn?.harnessTurnId && summary?.backend === "harness") {
        const assistantId = makeId("assistant-harness-pending");
        const turnId = pendingTurn.harnessTurnId;
        const page = await api.getHarnessTurnEvents(turnId, 0, loadController.signal);
        if (!selectionIsCurrent()) return;
        // The harness can ask for approval just before Core copies it to the chat turn.
        // The follow stream starts after these events, so take the request from here.
        const requestedApprovalId = approvalRecord ? undefined
          : page.events.filter((event) => event.type === "approval_required" && event.approvalId).at(-1)?.approvalId;
        const requestedApproval = requestedApprovalId
          ? await api.getApproval(requestedApprovalId, loadController.signal) : undefined;
        if (!selectionIsCurrent()) return;
        const waitingApproval = approval ?? (requestedApproval?.status === "pending" ? requestedApproval : undefined);
        const turnWaits = pendingTurn.status === "waiting_approval" || Boolean(waitingApproval);
        setActivityItems((current) => page.events.reduce(
          (restored, event) => isTimelineActivity(event)
            ? reduceHarnessActivity(restored, event, assistantId)
            : restored,
          current,
        ));
        const turnInteractions = await api.listHarnessInteractions(turnId, loadController.signal);
        if (!selectionIsCurrent()) return;
        setHarnessInteractions(turnInteractions);
        setMessages((current) => [...current, {
          id: assistantId,
          role: "assistant",
          content: page.events.filter((event) => event.type === "message_delta").map((event) => event.delta ?? "").join(""),
          createdAt: new Date().toISOString(),
          citations: [],
          state: turnWaits ? "waiting_approval" : "streaming",
          durable: false,
          harnessTurnId: turnId,
        }]);
        setHarnessProgress({
          phase: decisionRecorded ? "decision_recorded" : turnWaits ? "waiting_approval" : "running",
          detail: decisionRecorded ? "Decision recorded; waiting for the harness to continue." : turnWaits ? "Harness input or approval is required." : "Reconnected to the active harness turn.",
          sessionId: summary.harnessSessionId,
          turnId,
        });
        setSending(true);
        harnessFollowDetachRef.current = api.followHarnessTurnEvents(
          turnId,
          page.nextSequence,
          (event) => {
            if (!selectionIsCurrent()) return;
            if (event.type === "approval_required") {
              void selectSession(id, false);
              return;
            }
            if (event.type === "message_delta" && event.delta) {
              queueStreamDelta(assistantId, event.delta);
            }
            if (isTimelineActivity(event)) {
              setActivityItems((current) => reduceHarnessActivity(current, event, assistantId));
            }
            if (event.type === "interaction") {
              void api.listHarnessInteractions(turnId).then(items => { if (selectionIsCurrent()) setHarnessInteractions(items); })
                .catch((caughtError) => void logCaughtDiagnostic("interface.sessions_page.interaction_follow", "Harness interactions could not be refreshed.", caughtError, "sessions_page"));
              if (event.itemStatus && event.itemStatus !== "waiting_input") {
                setMessages((current) => current.map((message) => message.id === assistantId ? { ...message, state: "streaming" } : message));
              }
            }
          },
          () => {
            if (!selectionIsCurrent()) return;
            setResolvedApproval(undefined);
            harnessFollowDetachRef.current = undefined;
            void readRecentChatHistory(api, id).then(async (recent) => {
              const authoritative = recent.active;
              const recovered = await recoverHarnessHistory(authoritative.map(persistedMessage), turnId => api.getHarnessTurn(turnId));
              if (!selectionIsCurrent()) return;
              setHistoryBeforeId(recent.beforeId);
              setHasOlderHistory(recent.hasOlder);
              setReplacedMessages(recent.replaced);
              setMessages(recovered);
              const completedOwner = authoritative.find((message) => message.role === "assistant" && message.harnessTurnId === turnId);
              if (completedOwner) await loadHistoricalHarnessActivity(persistedMessage(completedOwner));
              if (selectionIsCurrent()) await refreshSessions(id);
            }).catch((error) => {
              void logCaughtDiagnostic("interface.sessions_page.harness_follow_complete", "A completed harness turn could not be restored.", error, "sessions_page");
              if (selectionIsCurrent()) setChatError(error instanceof Error ? error.message : "Could not restore the completed harness turn.");
            })
              .finally(() => { if (selectionIsCurrent()) setSending(false); });
          },
          (error) => {
            if (!selectionIsCurrent()) return;
            harnessFollowDetachRef.current?.();
            harnessFollowDetachRef.current = undefined;
            setHarnessProgress(undefined);
            setPendingResponse(undefined);
            setSending(false);
            setChatReconnecting(false);
            setChatError(`${error.message} Reload this conversation to read its authoritative saved state.`);
          },
          state => { if (selectionIsCurrent()) setChatReconnecting(state === "reconnecting"); },
        );
        setPendingResponse(waitingApproval ? {
          turnId: pendingTurn.id,
          assistantId,
          userId: "",
          request: {
            backend: "harness",
            harnessProfileId: summary.harnessProfileId,
            harnessSessionId: summary.harnessSessionId,
            engagementId: engagement?.id,
            sessionId: id,
            model: summary.model,
            messages: [],
          },
          approval: { ...waitingApproval },
        } : undefined);
        setToolCards([]);
      } else {
        setPendingResponse(undefined);

      }
      if (!selectionIsCurrent()) return;
      previewOwnerRef.current = id;
      setSessionReadReady(true);
      // Selection already closed the phone drawer; a late load must not close it
      // again after the operator reopened it.
    } catch (error) {
      if (!selectionIsCurrent() || loadController.signal.aborted) return;
      setSessionReadReady(false);
      if (isProjectRuntimeUnavailable(error)) {
        // diagnostic-expected: the client recorded this read. The project's worker is idle or starting;
        // nothing failed. Keep any cached messages and read again when it answers.
        transcriptRuntimeSessionRef.current = id;
        setTranscriptRuntimeWait(value => value || 1);
        return;
      }
      if (!authoritativeHistoryLoaded || (error instanceof ApiError && [401, 403, 404].includes(error.status))) {
        chatPreviews.delete(id);
        chatImagePreviews.delete(id);
        setActiveImagePreview(undefined);
        setMessages([]);
        setToolCards([]);
      }
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_10", "A handled interface operation failed.", error, "sessions_page");
      setChatError(authoritativeHistoryLoaded
        ? "Conversation messages loaded, but Nebula could not verify its active response state. Reload this conversation before sending or approving work."
        : error instanceof Error ? error.message : "Could not load the selected conversation.");
    } finally {
      if (selectionIsCurrent()) {
        if (sessionLoadAbortRef.current === loadController) sessionLoadAbortRef.current = undefined;
        setLoadingHistory(false);
        setHistoryRequestPending(false);
      }
    }
  };

  useProjectRuntimeRecovery(api, transcriptRuntimeWait, () => {
    setTranscriptRuntimeWait(0);
    const waiting = transcriptRuntimeSessionRef.current;
    transcriptRuntimeSessionRef.current = undefined;
    if (waiting && waiting === sessionId) void selectSession(waiting, false, true);
  });

  async function loadOlderHistory(targetMessageId?: string) {
    if (!api || !sessionId || !hasOlderHistory || !historyBeforeId) return;
    const generation = sessionSelectionGenerationRef.current;
    if (olderHistoryReadRef.current === generation) return;
    olderHistoryReadRef.current = generation;
    setOlderHistoryLoading(true);
    setOlderHistoryError(undefined);
    try {
      let before = historyBeforeId;
      let hasMore = true;
      const older: PersistedChatMessage[] = [];
      do {
        const page = await api.listChatMessages(sessionId, undefined, {
          includeReplaced: true,
          limit: CHAT_HISTORY_PAGE_SIZE + 1,
          beforeMessageId: before,
        });
        if (generation !== sessionSelectionGenerationRef.current) return;
        hasMore = page.length > CHAT_HISTORY_PAGE_SIZE;
        const batch = hasMore ? page.slice(1) : page;
        if (!batch.length) break;
        older.unshift(...batch);
        before = batch[0].id;
      } while (targetMessageId && !older.some(item => item.id === targetMessageId) && hasMore);
      if (generation !== sessionSelectionGenerationRef.current) return;
      setHistoryBeforeId(before);
      setHasOlderHistory(hasMore);
      const active = older.filter(item => !item.replacedAt);
      const restored = await recoverHarnessHistory(active.map(persistedMessage), id => api.getHarnessTurn(id));
      if (generation !== sessionSelectionGenerationRef.current) return;
      setMessages(current => [...restored, ...current]);
      setReplacedMessages(current => [...older.filter(item => item.replacedAt), ...current]);
      setToolCards(current => [...active.flatMap(message => message.role === "assistant"
        ? (message.toolResults ?? []).map(result => ({
            assistantId: message.id, toolCallId: result.toolCallId,
            capability: result.capability, displayName: result.displayName,
            status: result.status, summary: result.summary,
            evidenceIds: result.evidenceIds, resultArtifactId: result.resultArtifactId,
            artifacts: [], receipt: result.receipt,
          })) : []), ...current]);
    } catch (error) {
      if (generation !== sessionSelectionGenerationRef.current) return;
      void logCaughtDiagnostic("interface.sessions_page.older_history", "Earlier messages could not be loaded.", error, "sessions_page");
      setOlderHistoryError(error instanceof Error ? error.message : "Earlier messages could not be loaded.");
    } finally {
      if (olderHistoryReadRef.current === generation) olderHistoryReadRef.current = undefined;
      if (generation === sessionSelectionGenerationRef.current) setOlderHistoryLoading(false);
    }
  }

  const observedQueueRef = useRef("");
  const queueTurnSignature = `${sessionId}:${coreQueue.queue?.items.filter(item => item.turn_id).map(item => `${item.turn_id}:${item.status}`).join("|") ?? ""}`;
  useEffect(() => {
    if (!coreQueue.queue?.items.some(item => item.turn_id) || sending || pendingResponse || loadingHistory || observedQueueRef.current === queueTurnSignature) return;
    observedQueueRef.current = queueTurnSignature;
    void selectSession(sessionId, false, true);
  }, [queueTurnSignature, sending, pendingResponse, loadingHistory]);

  const forkConversation = async (message: ConversationMessage) => {
    if (!api || !sessionId || !message.durable || sending) return;
    setChatError(undefined);
    try {
      const fork = await api.forkChatSession(sessionId, message.id);
      setSessions((current) => [fork, ...current.filter((item) => item.id !== fork.id)]);
      if (chatIsOpen()) await selectSession(fork.id);
      else setMessageActionStatus("The fork is saved in Conversations.");
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.fork", "Conversation fork failed.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not fork the conversation.");
    }
  };

  const closeSideChat = async () => {
    if (!api || !sideChatId || sideChatBusy || latestSearchParams().get("sideChat") !== sideChatId) return;
    const closingId = sideChatId;
    const closingParentId = sessionId;
    const remaining = sideChatLookup?.parentId === closingParentId
      ? sideChatLookup.items.filter(item => item.id !== closingId) : [];
    setSideChatBusy(true);
    setSideChatError(undefined);
    try {
      try { await api.discardTemporaryChat(closingId); }
      catch (error) { if (!(error instanceof ApiError && error.status === 404)) throw error; }
      chatPreviews.delete(closingId);
      chatImagePreviews.delete(closingId);
      if (engagement) {
        draftStore.clear(chatDraftStorageKey(engagement.id, closingId, storageScope?.key));
        clearChatFollowUps(scopedChatStorage, chatFollowUpStorageKey(engagement.id, closingId, storageScope?.key));
      }
      setSideChatLookup(current => current?.parentId === closingParentId
        ? {...current, items: current.items.filter(item => item.id !== closingId)} : current);
      if (latestSearchParams().get("session") === closingParentId && latestSearchParams().get("sideChat") === closingId) {
        const next = sideChatForConversation(remaining, closingParentId);
        updateSearchParams(params => {
          if (params.get("session") !== closingParentId || params.get("sideChat") !== closingId) return;
          if (next) params.set("sideChat", next.id);
          else params.delete("sideChat");
        });
      }
      if (!remaining.length && latestSearchParams().get("session") === closingParentId) {
        requestAnimationFrame(() => sideChatButtonRef.current?.focus());
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.side_chat_discard", "The side chat could not be discarded.", error, "sessions_page");
      if (chatIsOpen()) setSideChatError(error instanceof Error ? error.message : "Could not close the side chat. Retry.");
    } finally {
      setSideChatBusy(false);
    }
  };

  const unavailableSideChat = () => {
    const remaining = sideChatLookup?.parentId === sessionId
      ? sideChatLookup.items.filter(item => item.id !== requestedSideChatId) : [];
    setChatError("This side chat is no longer available. You can open a new one from this conversation.");
    setSideChatLookup(current => current
      ? {...current, items: current.items.filter(item => item.id !== requestedSideChatId)} : current);
    updateSearchParams(params => {
      if (params.get("sideChat") !== requestedSideChatId) return;
      const next = sideChatForConversation(remaining, sessionId);
      if (next) params.set("sideChat", next.id);
      else params.delete("sideChat");
    }, {replace: true});
  };

  const selectSideChat = (id: string) => {
    if (!sideChats.some(item => item.id === id) || (id === sideChatId && !activeToolTab && !sideView)) return;
    updateSearchParams(params => {
      if (params.get("session") !== sessionId) return;
      params.set("sideChat", id);
      params.delete("panelTab");
      params.delete("side");
    });
    requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('#workbench-side-chat .side-chat-tabs [aria-selected="true"]')?.focus({preventScroll: true}));
  };

  const addToolTab = (kind: SideToolKind) => {
    const id = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    updateSearchParams(params => {
      if ((params.get("session") ?? "") !== sessionId) return;
      if (appendSideToolTab(params, kind, id)) {
        if (kind === "browser") params.set(`panelBrowserEngine.${id}`, "native");
      } else setChatError("Close a side tab before opening another.");
    });
    setChatTerminalOpen(false);
    setSessionInspectorOpen(false);
    return id;
  };

  const selectToolTab = (id: string) => {
    if (!toolTabs.some(tab => tab.id === id)) return;
    updateSearchParams(params => {
      params.set("panelTab", id);
      params.delete("side");
      params.set("view", "chat");
    });
    requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('#side-tool-panel .side-chat-tabs [aria-selected="true"]')?.focus({preventScroll: true}));
  };

  const closeToolTab = (id: string) => {
    updateSearchParams(params => removeSideToolTab(params, id));
    requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('.side-chat-tabs [aria-selected="true"]')?.focus({preventScroll: true}));
  };

  const openSideChat = async (newBranch = false) => {
    if (sideChatBusy) return;
    if (sideChatId && !newBranch) {
      if (sideView || activeToolTab) updateSearchParams(params => { params.delete("side"); params.delete("panelTab"); });
      requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('#workbench-side-chat .side-chat-tabs [aria-selected="true"]')?.focus());
      return;
    }
    if (!api || !sessionId) return;
    performance.clearMarks("nebula.side_chat.open_start");
    performance.mark("nebula.side_chat.open_start");
    const sourceSessionId = sessionId;
    setSideChatBusy(true);
    setSideChatError(undefined);
    setChatError(undefined);
    try {
      // Look up the durable side chat before forking, including when an earlier
      // restore failed or another browser opened it after this page loaded.
      const listed = await api.listConversationSideChats(sourceSessionId);
      const existing = newBranch ? undefined : sideChatForConversation(listed, sourceSessionId);
      if (existing) {
        if (latestSearchParams().get("session") === sourceSessionId) {
          setSideChatLookup({engagementId: existing.engagementId, parentId: sourceSessionId, items: listed});
          setChatTerminalOpen(false);
          updateSearchParams(params => { params.set("sideChat", existing.id); params.delete("side"); params.delete("panelTab"); });
        }
        return;
      }
      const source = sessions.find(item => item.id === sourceSessionId);
      // Core chooses the latest saved message atomically with the fork read.
      // Reading the full parent transcript here delayed opening large chats.
      const number = nextSideChatNumber(listed, sourceSessionId);
      const fork = await api.forkChatSession(sourceSessionId, undefined, `Side chat #${number} · ${source?.title ?? "Conversation"}`.slice(0, 300), undefined, true, true);
      // A delayed fork belongs to its source conversation, even if the
      // operator selected another main conversation while Core was saving it.
      if (latestSearchParams().get("session") === sourceSessionId) {
        setSideChatLookup({engagementId: fork.engagementId, parentId: sourceSessionId, items: [fork, ...listed]});
        setChatTerminalOpen(false);
        updateSearchParams(params => { params.set("sideChat", fork.id); params.delete("side"); params.delete("panelTab"); });
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.side_chat", "Side chat creation failed.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not open a side chat. Retry from the conversation toolbar.");
    } finally {
      setSideChatBusy(false);
    }
  };

  const selectConversationFromList = (selected: ChatSessionSummary) => {
    setSessionActionsId(undefined);
    void selectSession(selected.id);
  };

  const beginMessageEdit = (message: ConversationMessage) => {
    if (runtimeProfilesLoading || !sessionId || !message.durable || message.role !== "user" || sending) return;
    setChatError(undefined);
    setMessageEdit({messageId: message.id, sequence: message.sequence, text: message.content, busy: false});
  };

  const cancelMessageEdit = () => {
    setMessageEdit(undefined);
    composerRef.current?.focus();
  };

  // The operator opened another chat before this one's message was sent. The
  // composer's own text is already saved with its chat; an edited message
  // joins it there.
  const keepUnsentText = (edited?: UnsentMessage) => {
    if (edited && activeDraftStorageKey) {
      draftStore.write(activeDraftStorageKey, withUnsentText(edited.text, draftStore.read(activeDraftStorageKey)));
      imageDrafts.update(activeDraftStorageKey, (current) => [...edited.images, ...current]);
    }
    setMessageActionStatus("Not sent: another chat was opened first. The message is kept in its own chat.");
  };

  /** Take a submitted message out of its chat's draft, unless the operator has changed the text since. */
  const takeSubmittedDraft = (submitted: string) => {
    if (activeDraftStorageKey) draftStore.write(activeDraftStorageKey, withoutUnsentText(submitted, draftStore.read(activeDraftStorageKey)));
    if (chatIsOpen()) setDraft((current) => withoutUnsentText(submitted, current));
  };

  /** Give an unsent message back to the open chat's composer, above anything typed since. */
  const returnToComposer = (unsent: UnsentMessage) => {
    setDraft((current) => {
      const next = withUnsentText(unsent.text, current);
      if (activeDraftStorageKey) draftStore.write(activeDraftStorageKey, next);
      return next;
    });
    if (unsent.images.length) imageDrafts.update(activeDraftStorageKey, (current) => [...unsent.images, ...current]);
    restoreAssistantDrafts(unsent.contexts);
    // A skill that belongs to these words stays selected with them.
    if (unsent.skillPath) setHarnessSkillPath(unsent.skillPath);
  };

  // A send that ended without Core's answer is settled by the chat's saved
  // history, here or when the operator comes back to the chat: Core has the
  // message, or the composer gets it back. Nothing is resent.
  useEffect(() => {
    if (!sessionId || !sessionReadReady || loadingHistory || historyRequestPending || sending) return;
    for (const send of unsettledSends(activeDraftStorageKey)) {
      if (historyHasSend(send, messages)) {
        forgetUnsettledSends(activeDraftStorageKey, (item) => item === send);
        if (send.returned) {
          setDraft((current) => {
            const next = withoutUnsentText(send.text, current);
            if (next !== current) draftStore.write(activeDraftStorageKey, next);
            return next;
          });
          imageDrafts.update(activeDraftStorageKey, (current) => current.filter((image) => !send.images.includes(image)));
          consumeAssistantDrafts(send.contexts);
          setChatError((current: unknown) => current === send.notice ? undefined : current);
          setMessageActionStatus("Core did save your earlier message, so it was taken out of the composer.");
        }
        send.images.forEach((image) => URL.revokeObjectURL(image.previewUrl));
        continue;
      }
      // Its bubble still shows the words, or Core may be about to save them.
      if (send.returned || authoritativeState?.busy || messages.some((message) => message.id === send.userId)
        || historyReadGenerationRef.current !== sessionSelectionGenerationRef.current) continue;
      send.returned = true;
      returnToComposer(send);
      setChatError(send.notice);
    }
  // The composer helpers belong to this render's chat, which these inputs name.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeDraftStorageKey, messages, sessionId, sessionReadReady, loadingHistory, historyRequestPending, sending, authoritativeState?.busy]);

  // Why a message cannot be sent from this chat now. An edit asks before it
  // retracts the saved message, which nothing could then replace.
  const sendBlockedReason = (): string | undefined => {
    if (!api || !engagement || coreState !== "online") return "Nebula Core is not connected. Resend once it reconnects.";
    if (runtimeProfilesLoading || requestedSessionPending || (sessionId && !sessionReadReady)) return "This conversation is still loading. Resend once it has loaded.";
    if (projectHold.held) return "This project is on hold. Resend once the hold is released.";
    if (activeChatHold) return "This chat is on hold. Release it, then resend.";
    if (assistantSettingsBusy) return "Assistant settings are still saving. Resend once they are saved.";
    if (composerBusy) return "A response is still active. Resend once it finishes.";
    if (submittingMessage) return "Another message is being sent. Resend once it has gone.";
    if (!(runtimeKind === "provider" ? selectedProvider : selectedHarness)) return "This chat's assistant is not available. Choose another in Assistant settings, then resend.";
    if (!runtimeModel.trim()) return "No model is selected. Choose one in Assistant settings, then resend.";
    return undefined;
  };

  // Editing rewinds this conversation instead of branching: Core retracts the
  // edited message and everything it produced, then the edited wording is sent
  // as the next message of the same conversation.
  const resendEditedMessage = async () => {
    const editing = messageEdit;
    if (runtimeProfilesLoading || !api || !sessionId || !editing || editing.busy || sending) return;
    const text = editing.text.trim();
    if (!text) return;
    const blocked = sendBlockedReason();
    if (blocked) {
      setMessageEdit({...editing, error: `Not sent, and the conversation is unchanged. ${blocked}`});
      return;
    }
    const original = messages.find((item) => item.id === editing.messageId);
    const imageBlocks = (original?.contentBlocks ?? []).filter((block) => block.type === "image");
    const edited: UnsentMessage = {text, images: imageBlocks.map((block) => ({filename: block.alt ?? "Attached image", previewUrl: "", block})), contexts: [], skillPath: ""};
    setMessageEdit({...editing, busy: true, error: undefined});
    let rewound;
    try {
      rewound = await api.rewindChatSession(sessionId, editing.messageId);
    } catch (error) {
      void logCaughtDiagnostic("interface.assistant_chat.edit_rewind_failed", "The edited message could not replace the saved conversation.", error, "assistant_chat");
      setMessageEdit((current) => current && current.messageId !== editing.messageId ? current : {...editing, busy: false, error: error instanceof Error ? error.message : "Could not replace this message. The conversation is unchanged."});
      return;
    }
    if (!chatIsOpen()) {
      // The rewind is saved, and nothing was sent after it: the new wording
      // waits in its own chat's composer.
      setSessions((current) => current.map((item) => item.id === rewound.session.id ? rewound.session : item));
      setMessageEdit((current) => current?.messageId === editing.messageId ? undefined : current);
      keepUnsentText(edited);
      return;
    }
    setMessages(rewound.messages.map(persistedMessage));
    setReplacedMessages((current) => [
      ...current.filter((item) => !rewound.replaced.some((entry) => entry.id === item.id)),
      ...rewound.replaced,
    ]);
    setSessions((current) => current.map((item) => item.id === rewound.session.id ? rewound.session : item));
    if (rewound.session.harnessSessionId) setHarnessSessionId(rewound.session.harnessSessionId);
    setMessageEdit(undefined);
    await submit(undefined, undefined, undefined, {
      ...edited,
      contentBlocks: [{type: "text" as const, text}, ...imageBlocks],
    });
  };

  const replacedGroups = useMemo(() => {
    const grouped = new Map<string, PersistedChatMessage[]>();
    for (const message of replacedMessages) {
      const key = message.replacedGroupId ?? message.id;
      grouped.set(key, [...(grouped.get(key) ?? []), message]);
    }
    return [...grouped.entries()]
      .map(([id, items]) => {
        const ordered = [...items].sort((left, right) => left.sequence - right.sequence);
        return {id, at: ordered[0]?.replacedAt, from: ordered[0]?.sequence ?? 0, items: ordered};
      })
      .sort((left, right) => left.from - right.from);
  }, [replacedMessages]);
  const {anchoredReplacements, leadingReplacements} = useMemo(() => {
    // Each replaced group keeps its place: it renders under the last message
    // still in the conversation, or above the transcript when the first
    // message was the one edited.
    const anchored = new Map<string, ReplacedMessageGroup[]>();
    const leading: ReplacedMessageGroup[] = [];
    const durable = messages.filter((item) => item.durable && typeof item.sequence === "number");
    for (const group of replacedGroups) {
      const anchor = [...durable].reverse().find((item) => (item.sequence ?? 0) < group.from);
      if (!anchor) { leading.push(group); continue; }
      anchored.set(anchor.id, [...(anchored.get(anchor.id) ?? []), group]);
    }
    return {anchoredReplacements: anchored, leadingReplacements: leading};
  }, [replacedGroups, messages]);
  const showHistoryHeader = (hasOlderHistory && (!embeddedSideChat || showInheritedHistory)) || leadingReplacements.length > 0;
  const virtualMessageOffset = showHistoryHeader ? 1 : 0;
  const transcriptVirtualizer = useVirtualizer({
    count: transcriptItems.length + virtualMessageOffset,
    getScrollElement: () => chatViewportRef.current,
    estimateSize: () => 240,
    getItemKey: (index) => {
      if (index === 0 && showHistoryHeader) return "history-header";
      const item = transcriptItems[index - virtualMessageOffset];
      return item?.kind === "message" ? item.message.runtimeId ?? item.key : item?.key ?? index;
    },
    overscan: 4,
    rangeExtractor: range => {
      // The first saved page can fill the tail before the virtualizer observes
      // the initial end scroll. Afterwards, respect its ordinary scroll range.
      if (initialTailSessionRef.current === sessionId && chatFollowBottomRef.current && range.endIndex < range.count - 1) {
        return defaultRangeExtractor({
          ...range, startIndex: Math.max(0, range.count - (range.endIndex - range.startIndex + 1)),
          endIndex: range.count - 1,
        });
      }
      return defaultRangeExtractor(range);
    },
    anchorTo: (loadingHistory && restoredScrollRef.current?.followBottom === false) || !chatFollowBottomRef.current ? "start" : "end",
    followOnAppend: !((loadingHistory && restoredScrollRef.current?.followBottom === false) || !chatFollowBottomRef.current),
    scrollEndThreshold: 80,
  });
  // A newly measured long row may start above the viewport yet still span
  // the reader's position. Correcting for its full size would undo an upward
  // scroll, especially in WebKit. Only rows wholly above need compensation.
  transcriptVirtualizer.shouldAdjustScrollPositionOnItemSizeChange = (item, _delta, instance) =>
    item.end <= (instance.scrollOffset ?? 0) && instance.scrollDirection !== "backward";
  const revealImageText = () => {
    if (!activeImagePreview) return;
    imageRevealRef.current = {image: activeImagePreview, scrollTop: chatViewportRef.current?.scrollTop ?? 0};
    setActiveImagePreview(undefined);
  };
  useLayoutEffect(() => {
    const reveal = imageRevealRef.current;
    if (activeImagePreview || !reveal) return;
    imageRevealRef.current = undefined;
    if (chatFollowBottomRef.current) {
      transcriptVirtualizer.scrollToEnd();
      return;
    }
    const saved = restoredScrollRef.current;
    const viewportHeight = chatViewportRef.current?.clientHeight ?? 0;
    if (saved?.scrollHeight) {
      const imageRange = Math.max(1, reveal.image.height - viewportHeight);
      const textRange = Math.max(1, saved.scrollHeight - viewportHeight);
      const originalImageTop = saved.scrollTop / textRange * imageRange;
      const initialImageTop = imageInitialScrollRef.current?.sessionId === sessionId
        ? imageInitialScrollRef.current.scrollTop : originalImageTop;
      const textTop = Math.max(0, saved.scrollTop + (reveal.scrollTop - initialImageTop) * textRange / imageRange);
      transcriptVirtualizer.scrollToOffset(textTop);
      // The first row measurement can clamp a restored offset before the
      // preview is replaced by text. Apply it once more after layout settles.
      const frame = requestAnimationFrame(() => {
        if (chatScrollJumpRef.current !== "reading") transcriptVirtualizer.scrollToOffset(textTop);
      });
      return () => cancelAnimationFrame(frame);
    }
    const tops = reveal.image.messageTops;
    let index = 0;
    while (index + 1 < tops.length && tops[index + 1] <= reveal.scrollTop) index += 1;
    const targetMessage = visibleMessages[index];
    transcriptVirtualizer.scrollToIndex(((targetMessage ? transcriptItemIndexByMessageId.get(targetMessage.id) : undefined) ?? index) + virtualMessageOffset, {align: "start"});
  }, [activeImagePreview, sessionId]);
  useLayoutEffect(() => {
    const range = transcriptVirtualizer.range;
    if (initialTailSessionRef.current === sessionId && range && range.endIndex === transcriptItems.length + virtualMessageOffset - 1) {
      initialTailSessionRef.current = undefined;
    }
  });
  const transcriptHeight = transcriptVirtualizer.getTotalSize();
  useLayoutEffect(() => {
    if (chatScrollJumpRef.current === "turn") {
      alignCurrentTurn();
      return;
    }
    if (chatFollowBottomRef.current && chatViewportRef.current) {
      chatViewportRef.current.scrollTop = chatViewportRef.current.scrollHeight;
    }
  }, [transcriptHeight]);

  const pendingApprovalToRestore = pendingApprovalId(authoritativeState, authoritativeState?.turn_id ?? undefined);
  useEffect(() => {
    if (!pendingApprovalToRestore) {
      // Loading clears the snapshot for a moment. Only a snapshot without a
      // request ends the restore; otherwise a failed read would load forever.
      if (authoritativeState) approvalRestorationRef.current = undefined;
      return;
    }
    if (!sessionId || loadingHistory || approvalDecisionBusy
      || pendingResponse?.approval.id === pendingApprovalToRestore) return;
    // A provider stream this page follows delivers its own approval frame;
    // restore from the snapshot once no stream here owns the turn.
    if (runtimeKind === "provider" && abortRef.current) return;
    const key = `${sessionId}:${authoritativeState?.revision}:${pendingApprovalToRestore}`;
    if (approvalRestorationRef.current === key) return;
    approvalRestorationRef.current = key;
    // A snapshot can reveal another request after a decision, lost event or
    // reconnect. Restore its exact saved card; this only reads/follows work.
    void selectSession(sessionId, false, true);
  }, [sessionId, runtimeKind, pendingApprovalToRestore, authoritativeState?.revision, pendingResponse?.approval.id, loadingHistory, approvalDecisionBusy, sending]);

  // The session snapshot names the active provider turn even when this page
  // did not start it (a goal's next turn, a schedule, a decision made on
  // another device, recovery after a restart). Attach through the restore
  // path a reload uses whenever nothing here presents that turn, and reload
  // the transcript once a turn it never showed has settled.
  useEffect(() => {
    if (runtimeKind !== "provider" || !sessionId || !authoritativeState || loadingHistory || !sessionReadReady) return;
    const owned = Boolean(abortRef.current) || approvalDecisionBusy || Boolean(waitingCallback)
      || Boolean(interruptedRecovery) || pendingResponseActive || Boolean(failedProviderRecovery);
    const action = providerTurnFollowAction({
      snapshot: authoritativeState,
      owned,
      finished: finishedProviderTurnsRef.current,
      shown: (turnId) => transcriptShowsTurn(messages, turnId) || transcriptShowsTurn(replacedMessages, turnId),
    });
    if (!action) return;
    // Once per snapshot revision: an unchanged snapshot never repeats a load.
    const key = `${sessionId}:${authoritativeState.turn_id}:${authoritativeState.revision}:${action}`;
    if (providerFollowKeyRef.current === key) return;
    providerFollowKeyRef.current = key;
    void selectSession(sessionId, false, true);
  }, [runtimeKind, sessionId, authoritativeState, loadingHistory, sessionReadReady, sending, approvalDecisionBusy, waitingCallback, interruptedRecovery, pendingResponseActive, failedProviderRecovery, messages, replacedMessages]);

  const copyMessage = async (message: ConversationMessage) => {
    try {
      const visibleContent = message.role === "assistant" && message.state === "complete"
        ? splitSavedProgress(message.content, message.metadata).answer
        : message.content;
      await copySelectionText(visibleContent);
      const label = message.role === "assistant" ? "Assistant response" : message.role === "system" ? "Agent message" : "Operator message";
      setMessageActionStatus(`${label} copied exactly.`);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.message_copy", "A chat message could not be copied.", error, "sessions_page");
      setChatError(error instanceof Error ? error.message : "Could not copy the message.");
    }
  };

  const askForAnswer = () => {
    setDraft((current) => current.trim() ? current : "Give me your answer now, from what you have found so far.");
    setMessageActionStatus("A request for the answer is in the composer. Edit it or send it.");
    globalThis.requestAnimationFrame?.(() => {
      const composer = composerRef.current;
      if (!composer) return;
      composer.focus();
      composer.setSelectionRange(composer.value.length, composer.value.length);
    });
  };

  const quoteMessage = (message: ConversationMessage) => {
    const visibleContent = message.role === "assistant" && message.state === "complete"
      ? splitSavedProgress(message.content, message.metadata).answer
      : message.content;
    const quoted = visibleContent.split("\n").map((line) => `> ${line}`).join("\n");
    setDraft((current) => current ? `${current}\n\n${quoted}\n\n` : `${quoted}\n\n`);
    setMessageActionStatus("Quoted message added to the editable composer draft.");
    globalThis.requestAnimationFrame?.(() => {
      const composer = composerRef.current;
      if (!composer) return;
      composer.focus();
      composer.setSelectionRange(composer.value.length, composer.value.length);
    });
  };

  useEffect(() => {
    if (embeddedSideChat || !api || !engagement || !requestedSessionId) return;
    const controller = new AbortController();
    const entryMatches = entry?.api === api && entry.projectId === engagement.id && entry.sessionId === requestedSessionId;
    const generation = sessionSelectionGenerationRef.current;
    const lookup = entryMatches
      ? entry.summary.catch((error: unknown) => {
          controller.signal.throwIfAborted();
          if (isMissingWorkbenchChat(error)) throw error;
          return api.getChatSession(requestedSessionId, controller.signal);
        })
      : api.getChatSession(requestedSessionId, controller.signal);
    void lookup.then((selected) => {
      if (controller.signal.aborted || selected.engagementId !== engagement.id) return;
      if (!selected.isSideChat) {
        // The exact lookup also restores deep links outside the recent page.
        // The initial page merges with this result regardless of answer order.
        setSessions(current => mergeRecentListedSessions(current.filter(item => item.engagementId === engagement.id), [selected]));
        if (entryMatches && generation === sessionSelectionGenerationRef.current
          && activeSessionIdRef.current !== selected.id && !explicitNewConversationRef.current
          && activeEngagementIdRef.current === engagement.id && latestSearchParams().get("session") === selected.id) {
          void selectSession(selected.id, false, false, "restore", selected);
        }
        return;
      }
      if (!selected.parentSessionId) return;
      updateSearchParams(params => {
        if (params.get("session") !== selected.id) return;
        params.set("view", "chat");
        params.set("session", selected.parentSessionId!);
        params.set("sideChat", selected.id);
      }, { replace: true });
    }).catch((error) => {
      if (!controller.signal.aborted && !(error instanceof ApiError && error.status === 404)) {
        void logCaughtDiagnostic("interface.sessions_page.legacy_side_chat", "A side-chat link could not be resolved.", error, "sessions_page");
      }
    });
    return () => controller.abort();
  }, [api, embeddedSideChat, engagement?.id, entry, requestedSessionId, updateSearchParams]);

  useEffect(() => {
    const pendingNavigation = pendingSessionNavigationRef.current;
    if (pendingNavigation) {
      if (requestedSessionId === pendingNavigation) pendingSessionNavigationRef.current = undefined;
      else if (latestSearchParams().get(embeddedSideChat ? "sideChat" : "session") === pendingNavigation) return;
      // A newer URL can replace our write before React commits its location.
      else pendingSessionNavigationRef.current = undefined;
    }
    if (!requestedSessionId) {
      explicitNewConversationRef.current = false;
      return;
    }
    if (explicitNewConversationRef.current) return;
    if (!requestedSessionId || requestedSessionId === sessionId || !api || !sessions.some((session) => session.id === requestedSessionId)) return;
    void selectSession(requestedSessionId, false);
  }, [api, requestedSessionId, sessionId, sessions]);

  useEffect(() => {
    if ((view !== "chat" && view !== "browser") || !api || !engagement || requestedSessionId || sessionId || conversationOpen || !sessions.length) return;
    // A Butler work link can change the URL before this queued effect runs.
    // Only auto-select a recent chat while the URL still names a chat view.
    const currentView = sessionViewFromParam(latestSearchParams().get("view"));
    if (currentView !== "chat" && currentView !== "browser") return;
    const newest = sessions[0];
    const initial = newest.isSubagent && newest.parentSessionId
      ? sessions.find(session => session.id === newest.parentSessionId && !session.isSubagent) ?? newest
      : newest;
    void selectSession(initial.id, true, false, "restore");
  }, [api, conversationOpen, engagement, requestedSessionId, sessionId, sessions, view]);

  const openAttachedChat = async (id: string) => {
    if (!api || !engagement) return;
    const request = ++attachedChatRequestRef.current;
    // The operator may choose another chat, or another link, during the read.
    const stillWanted = () => workbenchShownRef.current && chatIsOpen() && attachedChatRequestRef.current === request;
    setChatError(undefined);
    let summary: ChatSessionSummary | undefined;
    try {
      // A linked conversation is an exact identity, even if it is older than
      // the current sidebar page.
      summary = await api.getChatSession(id);
      if (summary.engagementId !== engagement.id || summary.isSideChat) throw new Error("The conversation does not belong to this project.");
      if (activeEngagementIdRef.current === engagement.id) setSessions((current) => mergeRecentListedSessions(current, [summary!]));
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_11", "A handled interface operation failed.", error, "sessions_page");
      if (stillWanted()) setChatError(error instanceof Error ? error.message : "Could not open the execution conversation.");
      return;
    }
    if (!stillWanted()) return;
    if (summary) {
      const next = summary.assistantConfig;
      setRuntimeKind(summary.backend);
      setProviderId(next?.backend === "provider" ? next.profileId : summary.providerId ?? "");
      setHarnessId(next?.backend === "harness" ? next.profileId : summary.harnessProfileId ?? "");
      setHarnessSessionId(summary.harnessSessionId ?? "");
      setModel(next?.backend === summary.backend ? next.model : summary.model ?? "");
      setSelectedMcpIds(next?.mcpServerIds ?? summary.mcpServerIds);
      setMcpContextMode(next?.mcpContextMode ?? summary.mcpContextMode ?? "on_demand");
      setSelectedHookIds(next?.hookIds ?? summary.hookIds);
      if (next) setHarnessMode(next.harnessMode ?? "");
      setPlanningEnabled(next?.planningEnabled ?? summary.planningEnabled === true);
    }
    // Selecting through selectSession advances the selection generation and
    // aborts any in-flight load, so an earlier selection cannot overwrite it.
    await selectSession(id);
  };

  const applyChatEvent = (
    streamEvent: ChatStreamEvent,
    assistantId: string,
    userId: string,
    request: ChatCompletionRequest,
  ) => {
    if (streamEvent.type === "connection") {
      setChatReconnecting(streamEvent.state === "reconnecting");
      return;
    }
    if (streamEvent.type === "restarted") {
      // Core resumed the turn in a new runtime (after a restart, say), which
      // replays it from the start, saved text included. Drop what the earlier
      // runtime streamed so the replay neither doubles nor loses text.
      streamDeltaRef.current.delete(assistantId);
      streamReasoningRef.current.delete(assistantId);
      liveWorkRef.current.delete(assistantId);
      liveToolCountRef.current.delete(assistantId);
      setMessages((current) => current.map((message) => message.id === assistantId
        ? { ...message, content: "", reasoning: "", liveWork: undefined }
        : message));
      return;
    }
    if (streamEvent.type === "task_plan") {
      setTaskPlans(current => [streamEvent.plan, ...current.filter(item => item.id !== streamEvent.plan.id)]);
      return;
    }
    // Events invalidate the durable snapshot; they never independently resolve
    // an approval. Polling/visibility recovery also covers missed stream events.
    if (["started", "status", "turn_status", "approval", "interaction", "done", "cancelled", "error"].includes(streamEvent.type)) {
      refreshSessionState();
      // The open list's poll reads now and returns to its base cadence.
      if (sessionActivityPollRef.current) sessionActivityPollRef.current.poke();
      else void refreshSessionActivity();
    }
    if (streamEvent.type === "started" && streamEvent.sessionId) {
      previewOwnerRef.current = streamEvent.sessionId;
      // A first send names its new chat: text typed meanwhile follows it.
      draftNamedSessionRef.current = streamEvent.sessionId;
      setSessionId(streamEvent.sessionId);
      openSessionChatView(streamEvent.sessionId, true);
      void refreshSessions();
    }
    if (streamEvent.type === "queued") {
      activeProviderTurnIdRef.current = streamEvent.turnId;
      setMessages((current) => current.map((message) => message.id === assistantId
        ? {
          ...message,
          state: "streaming",
          detail: `${streamEvent.detail}${streamEvent.queuePosition ? ` · position ${streamEvent.queuePosition}` : ""}`,
        }
        : message));
    }
    if (streamEvent.type === "admitted") {
      activeProviderTurnIdRef.current = streamEvent.turnId;
      setMessages((current) => current.map((message) => message.id === assistantId
        ? { ...message, state: "streaming", detail: undefined }
        : message));
    }
    if (streamEvent.type === "started") {
      if (request.backend === "provider" && streamEvent.turnId) {
        activeProviderTurnIdRef.current = streamEvent.turnId;
      }
      // Core starts a provider turn only once it is admitted, so any queue
      // position still shown is over.
      if (request.backend === "provider") {
        setMessages((current) => current.map((message) => message.id === assistantId && message.state === "streaming" && message.detail
          ? { ...message, detail: undefined }
          : message));
      }
      if (streamEvent.harnessSessionId) setHarnessSessionId(streamEvent.harnessSessionId);
      if (request.backend === "harness") {
        setHarnessProgress((current) => ({
          phase: "running",
          detail: "Harness accepted the turn and is processing the request.",
          sessionId: streamEvent.harnessSessionId ?? current?.sessionId,
          turnId: streamEvent.harnessTurnId ?? current?.turnId,
          previousSessionId: current?.previousSessionId,
        }));
      }
      if (streamEvent.harnessTurnId) {
        setMessages((current) => current.map((message) => message.id === assistantId
          ? { ...message, harnessTurnId: streamEvent.harnessTurnId }
          : message));
      }
    }
    if (streamEvent.type === "status") {
      if (streamEvent.harnessSessionId) setHarnessSessionId(streamEvent.harnessSessionId);
      setHarnessProgress({
        phase: streamEvent.phase,
        detail: streamEvent.detail,
        sessionId: streamEvent.harnessSessionId,
        turnId: streamEvent.harnessTurnId,
        previousSessionId: streamEvent.previousSessionId,
      });
      if (streamEvent.harnessTurnId) {
        setMessages((current) => current.map((message) => message.id === assistantId
          ? { ...message, harnessTurnId: streamEvent.harnessTurnId }
          : message));
      }
    }
    if (["turn_status", "item_upsert", "output_delta", "approval", "interaction", "checkpoint", "notice"].includes(streamEvent.type)) {
      const activityEvent = streamEvent as HarnessActivityEvent;
      if (isTimelineActivity(activityEvent)) {
        setActivityItems((current) => reduceHarnessActivity(current, activityEvent, assistantId));
      }
      if (activityEvent.harnessTurnId) {
        setMessages((current) => current.map((message) => message.id === assistantId
          ? { ...message, harnessTurnId: activityEvent.harnessTurnId }
          : message));
      }
      if (streamEvent.type === "interaction" && activityEvent.harnessTurnId && api) {
        const eventChatId = activeSessionIdRef.current;
        void api.listHarnessInteractions(activityEvent.harnessTurnId)
          .then((items) => { if (activeSessionIdRef.current === eventChatId) setHarnessInteractions((current) => [
            ...current.filter((item) => item.harnessTurnId !== activityEvent.harnessTurnId),
            ...items,
          ]); })
          .catch((caughtError) => void logCaughtDiagnostic("interface.sessions_page.interaction_refresh", "Could not refresh harness interactions.", caughtError, "sessions_page"));
        if (activityEvent.itemStatus && activityEvent.itemStatus !== "waiting_input") {
          setMessages((current) => current.map((message) => message.id === assistantId ? { ...message, state: "streaming" } : message));
        }
      }
    }
    if ((streamEvent.type === "delta" || streamEvent.type === "message_delta") && streamEvent.delta) {
      if (request.backend === "provider" && request.goalId) {
        liveGoalStreamBytesRef.current += utf8Length(streamEvent.delta);
        liveGoalStreamDirtyRef.current = true;
      }
      queueStreamDelta(assistantId, streamEvent.delta);
    }
    if (streamEvent.type === "reasoning_delta" && streamEvent.delta) {
      if (request.backend === "provider" && request.goalId) {
        liveGoalStreamBytesRef.current += utf8Length(streamEvent.delta);
        liveGoalStreamDirtyRef.current = true;
      }
      queueStreamReasoning(assistantId, streamEvent.delta);
    }
    if (streamEvent.type === "tool_started") {
      // Text that arrived before this call belongs before it in the timeline.
      if (streamFrameRef.current !== undefined) {
        cancelAnimationFrame(streamFrameRef.current);
        flushStreamDeltas();
      }
      const startedTools = liveToolCountRef.current.get(assistantId) ?? new Set<string>();
      startedTools.add(streamEvent.toolCallId);
      liveToolCountRef.current.set(assistantId, startedTools);
      setHarnessProgress((current) => request.backend === "harness" ? {
        ...current,
        phase: "tool",
        detail: `Running ${streamEvent.displayName ?? streamEvent.capability}.`,
      } : current);
      setToolCards((current) => [...current.filter((item) => item.toolCallId !== streamEvent.toolCallId), {
        assistantId,
        toolCallId: streamEvent.toolCallId,
        capability: streamEvent.capability,
        displayName: streamEvent.displayName,
        arguments: streamEvent.arguments,
        status: "running",
        evidenceIds: [],
        artifacts: [],
      }]);
      if (request.backend === "harness") {
        setActivityItems((current) => reduceHarnessActivity(current, {
          schemaVersion: "nebula.harness-activity/v1",
          type: "item_upsert",
          harnessTurnId: streamEvent.turnId,
          itemId: streamEvent.toolCallId,
          itemKind: "tool",
          itemStatus: "running",
          title: streamEvent.capability,
          artifactIds: [],
          payload: { arguments: streamEvent.arguments, display_name: streamEvent.displayName },
        }, assistantId));
      }
    }
    if (streamEvent.type === "tool_queued" || streamEvent.type === "tool_admitted") {
      const wait = streamEvent.type === "tool_queued"
        ? { status: "queued", summary: streamEvent.detail }
        : { status: "running", summary: undefined };
      setToolCards((current) => current.map((item) => item.toolCallId === streamEvent.toolCallId ? { ...item, ...wait } : item));
    }
    if (streamEvent.type === "tool_completed") {
      if (streamEvent.status === "complete" || streamEvent.status === "failed") setWaitingCallback(undefined);
      setToolCards((current) => current.some((item) => item.toolCallId === streamEvent.toolCallId)
        ? current.map((item) => item.toolCallId === streamEvent.toolCallId
          ? { ...item, status: streamEvent.status, summary: streamEvent.summary, evidenceIds: streamEvent.evidenceIds, resultArtifactId: streamEvent.resultArtifactId, artifacts: streamEvent.artifacts, receipt: streamEvent.receipt }
          : item)
        : [...current, {
          assistantId,
          toolCallId: streamEvent.toolCallId,
          capability: streamEvent.capability,
          displayName: streamEvent.displayName,
          status: streamEvent.status,
          summary: streamEvent.summary,
          evidenceIds: streamEvent.evidenceIds,
          resultArtifactId: streamEvent.resultArtifactId,
          artifacts: streamEvent.artifacts,
          receipt: streamEvent.receipt,
        }]);
      if (request.backend === "harness") {
        setActivityItems((current) => reduceHarnessActivity(current, {
          schemaVersion: "nebula.harness-activity/v1",
          type: "item_upsert",
          harnessTurnId: streamEvent.turnId,
          itemId: streamEvent.toolCallId,
          itemKind: "tool",
          itemStatus: streamEvent.status,
          title: streamEvent.capability,
          summary: streamEvent.summary,
          artifactIds: streamEvent.artifacts.map((artifact) => artifact.artifactId),
          payload: { receipt: streamEvent.receipt ?? {}, result_artifact_id: streamEvent.resultArtifactId, display_name: streamEvent.displayName },
        }, assistantId));
      }
    }
    if (streamEvent.type === "callback_required") {
      setWaitingCallback({
        turnId: streamEvent.turnId,
        assistantId,
        resultsUrl: streamEvent.resultsUrl,
        processId: streamEvent.processId,
        toolCallId: streamEvent.toolCallId,
        summary: streamEvent.waitKind === "subagents" ? delegatedWaitSummary(streamEvent.summary) : streamEvent.summary,
        kind: streamEvent.waitKind,
      });
      setSending(false);
      setToolCards((current) => current.map((item) => item.toolCallId === streamEvent.toolCallId
        ? { ...item, status: "waiting_callback", summary: streamEvent.summary }
        : item));
      setMessages((current) => current.map((message) => {
        if (message.id === userId) return { ...message, durable: true };
        return message.id === assistantId ? { ...message, state: "streaming", detail: streamEvent.summary } : message;
      }));
    }
    if (streamEvent.type === "approval_required") {
      setHarnessProgress((current) => request.backend === "harness" ? {
        ...current,
        phase: "waiting_approval",
        detail: "Harness work is paused until the requested action is approved or rejected.",
      } : current);
      setToolCards((current) => current.map((item) => item.toolCallId === streamEvent.toolCallId
        ? { ...item, status: "waiting_approval" }
        : item));
      setPendingResponse({
        turnId: streamEvent.turnId,
        assistantId,
        userId,
        request,
        approval: streamEvent.approval,
      });
      setMessages((current) => current.map((message) => {
        if (message.id === userId) return { ...message, durable: true };
        return message.id === assistantId ? { ...message, state: "waiting_approval" } : message;
      }));
    }
    if (streamEvent.type === "done") {
      setChatReconnecting(false);
      if (request.backend === "provider") {
        activeProviderTurnIdRef.current = undefined;
        if (streamEvent.turnId) finishedProviderTurnsRef.current.add(streamEvent.turnId);
        // The turn finished: an error an earlier stream of it reported is stale.
        setChatError(undefined);
      }
      if (request.backend === "provider" && request.goalId) {
        // Core's exact usage replaces the streamed estimate.
        liveGoalStreamDirtyRef.current = false;
        setLiveGoalTokenEstimate(streamEvent.usage.totalTokens + (streamEvent.contextUsage?.totalTokens ?? 0));
      }
      if (streamEvent.turnId && api) {
        const eventChatId = activeSessionIdRef.current;
        void api.listChatHookExecutions(streamEvent.turnId).then(items => { if (activeSessionIdRef.current === eventChatId) setHookExecutions(items); }).catch(error => {
          void logCaughtDiagnostic("interface.chat.hook_outcomes_failed", "Hook outcomes could not be loaded.", error, "chat-hooks");
        });
      }
      if (streamFrameRef.current !== undefined) {
        cancelAnimationFrame(streamFrameRef.current);
        streamFrameRef.current = undefined;
      }
      streamDeltaRef.current.delete(assistantId);
      streamReasoningRef.current.delete(assistantId);
      liveWorkRef.current.delete(assistantId);
      liveToolCountRef.current.delete(assistantId);
      if (streamEvent.harnessSessionId) setHarnessSessionId(streamEvent.harnessSessionId);
      if (request.backend === "harness") {
        setHarnessProgress((current) => ({
          ...current,
          phase: "complete",
          detail: "Harness response and activity records were saved.",
          sessionId: streamEvent.harnessSessionId ?? current?.sessionId,
          turnId: streamEvent.harnessTurnId ?? current?.turnId,
        }));
      }
      setPendingResponse(undefined);
      const durableAssistantId = streamEvent.message.id ?? assistantId;
      if (durableAssistantId !== assistantId) {
        setActivityItems((current) => current.map((item) => item.assistantId === assistantId
          ? { ...item, assistantId: durableAssistantId }
          : item));
        setToolCards((current) => current.map((item) => item.assistantId === assistantId
          ? { ...item, assistantId: durableAssistantId }
          : item));
      }
      setMessages((current) => reconcileCompletedAssistantMessage(current, {
        temporaryAssistantId: assistantId,
        durableAssistantId: streamEvent.message.id,
        userId,
        content: streamEvent.message.content,
        reasoning: streamEvent.message.reasoning,
        citations: streamEvent.citations,
        usage: streamEvent.usage,
        elapsedMs: streamEvent.elapsedMs,
        approvalWaitMs: streamEvent.approvalWaitMs,
        harnessTurnId: streamEvent.harnessTurnId,
        toolSuggestions: streamEvent.toolSuggestions,
        createdAt: new Date().toISOString(),
        progressPrefixUtf16Length: streamEvent.progressPrefixUtf16Length,
        workSteps: streamEvent.workSteps,
      }));
    }
    if (streamEvent.type === "cancelled") {
      // Core ended this viewer's stream because the turn was stopped (here or
      // from another tab): settle the bubble instead of waiting on a reconnect.
      setChatReconnecting(false);
      if (request.backend === "provider") {
        activeProviderTurnIdRef.current = undefined;
        if (streamEvent.turnId) finishedProviderTurnsRef.current.add(streamEvent.turnId);
      }
      setPendingResponse(undefined);
      setMessages((current) => cancelStreamingAssistantMessage(current, assistantId));
    }
    if (streamEvent.type === "interrupted" && request.backend === "harness") {
      setHarnessProgress((current) => ({ ...current, phase: "interrupted", detail: "The harness turn was interrupted." }));
    }
    if (streamEvent.type === "completed" && request.backend === "harness") {
      setHarnessProgress((current) => ({ ...current, phase: "finalizing", detail: "Harness finished; Nebula is saving the response." }));
    }
    if (streamEvent.type === "error") {
      setChatError(streamEvent.code === "chat_stream_failed"
        ? new ApiError(streamEvent.detail, 502, undefined, {code: streamEvent.code})
        : streamEvent.detail);
      if (request.backend === "harness") setHarnessProgress((current) => ({ ...current, phase: "failed", detail: streamEvent.detail }));
    }
  };

  const attachImageFiles = async (files: File[]) => {
    if (!files.length || !api || !engagement || uploadingImage) return;
    if (sending || pendingResponse) {
      setChatError("Image attachments are available after the active response finishes; follow-ups are text-only.");
      return;
    }
    if (!imageInputEnabled) {
      setChatError("The selected runtime has not advertised image input support.");
      return;
    }
    const remaining = Math.max(0, 4 - pendingImages.length);
    if (!remaining) {
      setChatError("A message can contain up to four images. Remove one before adding another.");
      return;
    }
    const upload = imageDrafts.beginUpload(activeDraftStorageKey);
    setChatError(undefined);
    try {
      const acceptedFiles = files.slice(0, remaining);
      const notices: string[] = [];
      const uploaded = await Promise.all(acceptedFiles.map(async (file) => {
        if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
          throw new Error(`${file.name} is not a PNG, JPEG, or WebP image.`);
        }
        if (file.size > 20 * 1024 * 1024) throw new Error(`${file.name} exceeds 20 MiB.`);
        const dataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onerror = () => reject(new Error(`Could not read ${file.name}.`));
          reader.onload = () => resolve(String(reader.result));
          reader.readAsDataURL(file);
        });
        const result = await api.uploadChatImage({
          engagementId: engagement.id,
          filename: file.name,
          mediaType: file.type as "image/png" | "image/jpeg" | "image/webp",
          contentBase64: dataUrl.slice(dataUrl.indexOf(",") + 1),
        });
        if (result.notice) notices.push(`${file.name}: ${result.notice}`);
        return {
          filename: file.name,
          previewUrl: URL.createObjectURL(file),
          block: {
            type: "image" as const,
            artifactId: result.artifactId,
            mediaType: result.mediaType,
            alt: file.name,
            metadata: {
              preview_artifact_id: result.previewArtifactId,
              width: result.width,
              height: result.height,
            },
          },
        };
      }));
      imageDrafts.finishUpload(upload, uploaded);
      if (files.length > acceptedFiles.length) {
        notices.unshift(`Attached ${acceptedFiles.length} image${acceptedFiles.length === 1 ? "" : "s"}; a message can contain up to four.`);
      }
      if (notices.length && chatIsOpen()) setChatError(notices.join(" "));
    } catch (error) {
      logCaughtDiagnostic("interface.chat.image_upload_failed", "A chat image could not be attached.", error, "chat-media");
      imageDrafts.finishUpload(upload);
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "The image could not be attached.");
    }
  };

  const attachImages = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = [...(event.target.files ?? [])];
    event.target.value = "";
    await attachImageFiles(files);
  };

  const pasteComposerImages = (event: ReactClipboardEvent<HTMLTextAreaElement>) => {
    const files = [...event.clipboardData.files].filter((file) => file.type.startsWith("image/"));
    if (!files.length) return;
    event.preventDefault();
    void attachImageFiles(files);
  };

  const dropComposerImages = (event: ReactDragEvent<HTMLFormElement>) => {
    const files = [...event.dataTransfer.files].filter((file) => file.type.startsWith("image/"));
    if (!files.length) return;
    event.preventDefault();
    void attachImageFiles(files);
  };

  const removePendingImage = (index: number) => {
    const target = pendingImages[index];
    if (!target) return;
    URL.revokeObjectURL(target.previewUrl);
    imageDrafts.update(activeDraftStorageKey, (current) => current.filter((image) => image !== target));
  };

  const selectHarnessSkill = (skill: HarnessSkillSummary) => {
    const token = skillToken;
    if (!token) return;
    const visibleToken = `$${skill.name}`;
    const nextDraft = `${draft.slice(0, token.start)}${visibleToken}${draft.slice(token.end)}`;
    setDraft(nextDraft);
    setHarnessSkillPath(skill.path);
    setSkillToken(undefined);
    setSkillMenuIndex(0);
    globalThis.requestAnimationFrame?.(() => {
      const composer = composerRef.current;
      if (!composer) return;
      const caret = token.start + visibleToken.length;
      composer.focus();
      composer.setSelectionRange(caret, caret);
    });
  };

  const updateComposerDraft = (nextDraft: string, caret = nextDraft.length) => {
    // Persist in the input event itself. A chat selection or route change can
    // otherwise unmount this composer before its passive effect is allowed to
    // save the last keystroke.
    if (activeDraftStorageKey) draftStore.write(activeDraftStorageKey, nextDraft);
    setDraft(nextDraft);
    const skillEnabled = runtimeKind === "provider" || (
      Boolean(selectedHarness?.capabilities?.skillInvocation)
      && Boolean(selectedHarness?.nativeCapabilities.skills)
    );
    const nextToken = skillEnabled ? findHarnessSkillToken(nextDraft, caret) : undefined;
    setSkillToken(nextToken);
    setSkillMenuIndex(0);
    if (selectedHarnessSkill && !nextDraft.includes(`$${selectedHarnessSkill.name}`)) {
      setHarnessSkillPath("");
    }
  };

  // The checks before a send can wait on Core. Until one ends, the same chat
  // takes no second submission, which would send the same text again.
  const submit = async (event?: FormEvent, queuedFollowUp?: ChatFollowUp, queueOptions?: SubmitQueueOptions, resent?: ResentMessage) => {
    event?.preventDefault();
    const key = queuedFollowUp ? `${activeDraftStorageKey}:${queuedFollowUp.id}` : activeDraftStorageKey;
    if (submissionsRef.current.has(key)) {
      if (resent) {
        returnToComposer(resent);
        setChatError(notSentMessage("Another message was being sent.", true));
      }
      return;
    }
    submissionsRef.current.add(key);
    renderSubmission();
    let held = true;
    const release = () => {
      if (held) submissionsRef.current.delete(key);
      held = false;
    };
    try {
      return await sendMessage(release, queuedFollowUp, queueOptions, resent);
    } finally {
      if (held) {
        release();
        renderSubmission();
      }
    }
  };

  /** `release` lets this chat take another submission; call it once this one shows as sending. */
  const sendMessage = async (release: () => void, queuedFollowUp?: ChatFollowUp, queueOptions?: SubmitQueueOptions, resent?: ResentMessage): Promise<true | undefined> => {
    if (runtimeProfilesLoading || requestedSessionPending || (sessionId && !sessionReadReady)) return;
    const activeTurn = composerBusy;
    if (activeTurn && !queuedFollowUp && !queueOptions) {
      const text = draft.trim();
      const canSteer = sending
        && !isHarnessCommand(text)
        && runtimeKind === "harness"
        && Boolean(selectedHarness?.capabilities?.steering)
        && Boolean(harnessProgress?.turnId || harnessActivity?.turnId)
        && !harnessControlBusy
        && !pendingImages.length
        && !assistantDrafts.length;
      if (canSteer && text) {
        release();
        await steerCurrentHarness(text);
      } else if (text || pendingImages.length || assistantDrafts.length) {
        return sendMessage(release, undefined, {});
      }
      return;
    }
    const content = (resent?.text ?? queuedFollowUp?.text ?? draft.trim()) || (!resent && pendingImages.length ? "Attached image" : "");
    const providerRuntime = runtimeKind === "provider" ? selectedProvider : undefined;
    const harnessRuntime = runtimeKind === "harness" ? selectedHarness : undefined;
    if (!content || assistantSettingsBusy || (!queueOptions && composerBusy) || !api || coreState !== "online" || !engagement || (!providerRuntime && !harnessRuntime) || !runtimeModel.trim()) return;

    const failQueuedFollowUp = (detail: string) => {
      if (!queuedFollowUp) return;
      followUpAutoDrainRef.current = false;
      setQueuedFollowUps((current) => current.map((item) => item.id === queuedFollowUp.id
        ? { ...item, status: "failed", detail }
        : item));
    };

    // Nothing reached Core and another chat is open now. A queued write names
    // its own chat, so it goes on; anything else would land in the open one.
    const leftBeforeSend = () => {
      if (queueOptions || chatIsOpen()) return false;
      keepUnsentText(resent);
      return true;
    };

    // Nothing reached Core. Say so in place and keep the operator's words
    // where they can send them again: the composer, or the queued entry. An
    // edited message's conversation is already rewound, so it returns to the
    // composer, above any draft there.
    const refuseBeforeSend = (detail: string) => {
      if (leftBeforeSend()) return;
      if (queuedFollowUp) {
        setChatError(detail);
        failQueuedFollowUp(detail);
        return;
      }
      if (resent) returnToComposer(resent);
      setChatError(notSentMessage(detail, true));
    };

    try {
      await prepareProviderCredential(api, providerRuntime?.credentialRef);
    } catch (credentialError) {
      // diagnostic-expected: preflight failures are rendered inline and stop submission.
      refuseBeforeSend(credentialError instanceof Error && credentialError.message
        ? credentialError.message
        : "The provider credential could not be checked on the Nebula Core host. Send again once Core responds.");
      return;
    }

    const wantsKnowledge = !embeddedSideChat && canUseKnowledge;
    const knowledgeRuntimeIsLocal = runtimeKind === "harness" ? harnessIsLocal : providerIsLocal;
    const allowCloudKnowledge = wantsKnowledge && !knowledgeRuntimeIsLocal;

    // Tool results leave the device for every family the turn carries. A
    // provider turn mirrors Core's list (chat.py), Subagents included, so the
    // operator is asked exactly when Core would refuse without consent.
    const toolFamilies: ToolResultFamily[] = embeddedSideChat ? [] : runtimeKind === "harness"
      ? [
        ...((harnessSessionId
          ? harnessSessions.find((item) => item.id === harnessSessionId)?.mcpServerIds.length
          : selectedMcpIds.length) ? ["MCP servers" as const] : []),
        ...(browserControlEnabled ? ["Browser control" as const] : []),
        ...(allowAgentMessaging && harnessRuntime?.capabilities?.mcp !== false ? ["Agent messaging" as const] : []),
      ]
      : providerTurnToolFamilies({
        commandRuntime: canUseTools,
        mcpServerIds: selectedMcpIds,
        sshEnvironmentIds: environmentIdsForTarget(environmentTarget),
        allowSubagents,
        allowAgentMessaging: allowAgentMessaging && modelVerified,
        subagentConversation: activeChatSession?.isSubagent === true,
        browserControl: browserControlEnabled,
        contextSourceKinds: !queuedFollowUp && !resent ? assistantDrafts.map((item) => item.source.kind) : [],
      });
    const wantsTools = toolFamilies.length > 0;
    let allowCloudToolResults = false;
    const toolRuntimeIsLocal = runtimeKind === "harness" ? harnessIsLocal : providerIsLocal;
    const toolRuntimeName = runtimeKind === "harness" ? harnessRuntime?.name : providerRuntime?.name;
    const toolRuntimePermitsSensitive = runtimeKind === "harness" ? harnessRuntime?.permitsSensitiveData : providerRuntime?.permitsSensitiveData;
    const toolSharingRuntime: ToolSharingRuntime | undefined = runtimeKind === "harness"
      ? harnessRuntime && { kind: "harness", profile: harnessRuntime }
      : providerRuntime && { kind: "provider", profile: providerRuntime };
    const askToolResultSharing = () => confirm({
      title: "Share redacted tool results?",
      message: `Allow this turn to send bounded tool inputs and results to ${toolRuntimeName}? Canonical output remains local and risky calls still require approval.`,
      confirmLabel: "Allow this turn",
      ...(api && toolSharingRuntime
        ? { remember: rememberToolSharing(api, toolSharingRuntime, rememberToolSharingRuntime) }
        : {}),
    });
    if (wantsTools && !toolRuntimeIsLocal && toolRuntimeName) {
      if (!toolRuntimePermitsSensitive) {
        refuseBeforeSend(textOnlyToolSharingMessage(toolFamilies, toolRuntimeName));
        return;
      }
      allowCloudToolResults = sharesToolResultsAlways(toolSharingRuntime) || await askToolResultSharing();
      if (!allowCloudToolResults) {
        if (queuedFollowUp) failQueuedFollowUp("Tool-result sharing was cancelled. Review the queued message before retrying.");
        else refuseBeforeSend(declinedToolSharingMessage(toolFamilies, toolRuntimeName));
        return;
      }
    }

    let contextAttachments: ChatCompletionRequest["contextAttachments"];
    try {
      contextAttachments = !embeddedSideChat && !queuedFollowUp && !resent && assistantDrafts.length
        ? await Promise.all(assistantDrafts.map(createHashedSelectionAttachment))
        : undefined;
    } catch (attachmentError) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_12", "A handled interface operation failed.", attachmentError, "sessions_page");
      if (leftBeforeSend()) return;
      const detail = attachmentError instanceof Error ? attachmentError.message : "Could not attach the selected text.";
      setChatError(detail);
      failQueuedFollowUp(detail);
      return;
    }

    if (leftBeforeSend()) return;

    // Core returns an archived conversation to the active list when the operator writes to it.
    if (sessionId) setSessions((current) => current.map((item) => item.id === sessionId && item.archivedAt ? { ...item, archivedAt: undefined } : item));

    if (queuedFollowUp && !queueOptions) {
      setQueuedFollowUps((current) => current.map((item) => item.id === queuedFollowUp.id
        ? { ...item, status: "sending", detail: undefined }
        : item));
    }

    const now = new Date().toISOString();
    const userId = makeId("user");
    const assistantId = makeId("assistant");
    const durableHistory = messages.filter((message) => message.durable && message.state === "complete");
    const outgoingContentBlocks = resent
      ? resent.contentBlocks ?? [{ type: "text" as const, text: content }]
      : queuedFollowUp
      ? [{ type: "text" as const, text: content }]
      : [
        ...(draft.trim() ? [{ type: "text" as const, text: draft.trim() }] : []),
        ...pendingImages.map((image) => image.block),
      ];
    const userMessage: ConversationMessage = {
      id: userId,
      role: "user",
      content,
      createdAt: now,
      citations: [],
      state: "complete",
      durable: false,
      contentBlocks: outgoingContentBlocks,
    };
    const assistantMessage: ConversationMessage = {
      id: assistantId,
      role: "assistant",
      content: "",
      createdAt: now,
      citations: [],
      state: "streaming",
      durable: false,
    };
    const initialSessionId = sessionId || undefined;
    let returnedSessionId = initialSessionId;
    const nextSettings = activeChatSession?.assistantConfig?.backend === runtimeKind
      ? activeChatSession.assistantConfig : undefined;
    const chatRequest: ChatCompletionRequest = {
      backend: runtimeKind,
      controlAssistant: activeChatSession?.isControlAssistant === true,
      providerId: providerRuntime?.id,
      harnessProfileId: harnessRuntime?.id,
      harnessSessionId: !initialSessionId && harnessSessionId ? harnessSessionId : undefined,
      mcpServerIds: embeddedSideChat ? [] : selectedMcpIds,
      mcpContextMode: runtimeKind === "provider" ? nextSettings?.mcpContextMode ?? mcpContextMode : undefined,
      sshEnvironmentIds: embeddedSideChat ? [] : runtimeKind === "provider" ? environmentIdsForTarget(environmentTarget) : undefined,
      hookIds: embeddedSideChat ? [] : selectedHookIds,
      engagementId: engagement.id,
      sessionId: returnedSessionId,
      goalId: !embeddedSideChat && providerGoal?.status === "running" ? providerGoal.id : undefined,
      skill: !embeddedSideChat && runtimeKind === "provider" && selectedHarnessSkill
        ? { name: selectedHarnessSkill.name, path: selectedHarnessSkill.path }
        : undefined,
      model: runtimeModel.trim(),
      messages: returnedSessionId
        ? [{ role: "user", content, contentBlocks: userMessage.contentBlocks }]
        : [
            ...durableHistory.map(({ role, content: historyContent, contentBlocks }) => ({ role, content: historyContent, contentBlocks })),
            { role: "user", content, contentBlocks: userMessage.contentBlocks },
          ],
      contextAttachments,
      includeKnowledge: nextSettings?.includeKnowledge ?? wantsKnowledge,
      allowCloudKnowledge: nextSettings?.allowCloudKnowledge ?? allowCloudKnowledge,
      toolsEnabled: !embeddedSideChat && (nextSettings?.toolsEnabled ?? (runtimeKind === "provider" ? canUseTools : wantsTools)),
      planningEnabled: nextSettings?.planningEnabled ?? planningEnabled,
      allowCloudToolResults,
      allowAgentMessaging: !embeddedSideChat && allowAgentMessaging,
      harnessMode: runtimeKind === "harness" ? harnessMode || undefined : undefined,
      harnessReasoningEffort: runtimeKind === "harness"
        ? harnessReasoningEffort
        : undefined,
      reasoningEffort: runtimeKind === "provider" && reasoningEffort
        ? reasoningEffort
        : undefined,
      ...subagentRequestFields(runtimeKind, {
        enabled: !embeddedSideChat && allowSubagents,
        ready: harnessSubagentsReady,
        providerId: subagentProviderId,
        harnessId: subagentHarnessId || undefined,
        model: subagentModel,
        limit: subagentLimit,
        reasoningEffort: subagentReasoningEffort,
      }),
      harnessServiceTier: runtimeKind === "harness"
        ? harnessServiceTier
        : undefined,
      harnessCyberAccessProgram: runtimeKind === "harness" && selectedHarness?.kind === "codex_app_server"
        ? harnessCyberAccessProgram || "automatic"
        : undefined,
      harnessSkill: runtimeKind === "harness" && selectedHarnessSkill
        ? { name: selectedHarnessSkill.name, path: selectedHarnessSkill.path }
        : undefined,
    };
    if (queueOptions) {
      if (!sessionId) { setChatError("Send the first message to save this conversation before queueing follow-ups."); return; }
      const accepted = await coreQueue.enqueue(chatRequest, queueOptions);
      if (!accepted) return;
      if (!queuedFollowUp) {
        pendingImages.forEach(image => URL.revokeObjectURL(image.previewUrl));
        imageDrafts.update(activeDraftStorageKey, current => current.filter(image => !pendingImages.includes(image)));
      }
      if (activeSessionIdRef.current !== sessionId) {
        // Another chat is open now: keep its composer, and drop only the queued text from this one's saved draft.
        if (!queuedFollowUp && activeDraftStorageKey && draftStore.read(activeDraftStorageKey).trim() === content) draftStore.clear(activeDraftStorageKey);
        return;
      }
      if (!queuedFollowUp) {
        setDraft(current => current.trim() === content ? "" : current);
        clearSubmittedContext(assistantDrafts);
      }
      setMessageActionStatus("Saved in Core. Queued work continues after all browser tabs close.");
      return true;
    }
    setMessages((current) => [...current, userMessage, assistantMessage]);
    // Previews outlive the cleared composer until the send settles: a turn
    // Core refuses for tool-result consent the operator then declines comes
    // back to the composer whole.
    const composerSend = !queuedFollowUp && !resent;
    const submittedDraft = composerSend ? draft : resent?.text ?? "";
    const submittedImages = composerSend ? pendingImages : resent?.images ?? [];
    const unsent: UnsentMessage = {
      text: submittedDraft,
      images: submittedImages,
      contexts: contextAttachments?.length ? assistantDrafts : [],
      skillPath: chatRequest.skill || chatRequest.harnessSkill ? harnessSkillPath : "",
    };
    const knownMessages = [...messages, ...replacedMessages];
    let returnedToComposer = false;
    // Core named the turn, so it holds the message whatever happens next.
    let turnStarted = false;
    if (composerSend) {
      // Sending again is the operator's decision about what came back.
      forgetUnsettledSends(activeDraftStorageKey, (send) => Boolean(send.returned) || messages.some((message) => message.id === send.userId));
      // Whatever was typed or attached while the message was checked stays.
      takeSubmittedDraft(submittedDraft);
      imageDrafts.update(activeDraftStorageKey, (current) => current.filter((image) => !submittedImages.includes(image)));
      clearSubmittedContext(assistantDrafts);
    }
    setChatError(undefined);
    setFailedProviderRecovery(undefined);
    setSending(true);
    // Released after the render that shows the send, so no click falls between.
    shownSubmissionsRef.current.push(release);
    liveGoalStreamBytesRef.current = chatRequest.goalId ? utf8Length(content) : 0;
    setLiveGoalTokenEstimate(estimateTokensFromBytes(liveGoalStreamBytesRef.current));
    if (runtimeKind === "harness") {
      setHarnessProgress({
        phase: "queued",
        detail: harnessActivity?.busy
          ? "Existing work is active; Core will start an independent harness session for this request."
          : "Request accepted locally and waiting for the harness connection.",
        sessionId: harnessSessionId || undefined,
      });
    }
    const controller = new AbortController();
    abortRef.current = controller;
    streamBackendRef.current = runtimeKind;
    if (chatRequest.harnessSkill || chatRequest.skill) {
      // The structured invocation belongs to this accepted turn only. The
      // visible `$skill-name` remains in the submitted transcript, while the
      // composer is ready for the next request immediately.
      setHarnessSkillPath((current) => current === harnessSkillPath ? "" : current);
      setSkillToken(undefined);
    }

    let requestCompleted = false;
    try {
      const streamRequest = () => api.streamChat(chatRequest, (streamEvent) => {
        if (controller.signal.aborted) return;
        if (streamEvent.type === "started" || streamEvent.type === "queued" || streamEvent.type === "admitted") turnStarted = true;
        if (streamEvent.type === "started") {
          returnedSessionId = streamEvent.sessionId ?? returnedSessionId;
        }
        if (streamEvent.type === "done") returnedSessionId = streamEvent.sessionId ?? returnedSessionId;
        applyChatEvent(streamEvent, assistantId, userId, chatRequest);
      }, controller.signal);
      // Core returns the typed locked-vault and tool-result consent errors
      // before accepting the turn, so each single resubmit cannot duplicate
      // work. Core alone sees some tools (project web search, skill files),
      // and its consent refusal is what asks for those.
      const response = await runWithProviderCredentialRecovery(
        api,
        providerRuntime?.credentialRef,
        () => runWithToolResultConsent(streamRequest, {
          canAsk: () => runtimeKind === "provider" && chatRequest.allowCloudToolResults !== true,
          ask: askToolResultSharing,
          grant: () => { chatRequest.allowCloudToolResults = true; },
          runtimeName: toolRuntimeName ?? "the provider",
        }),
      );
      requestCompleted = true;
      if (controller.signal.aborted || detachedStreamsRef.current.has(controller)) return;
      returnedSessionId = response?.sessionId ?? returnedSessionId;
      if (response && returnedSessionId) {
        await refreshSessions(returnedSessionId);
        if (chatRequest.goalId) {
          await readProviderGoal();
          liveGoalStreamBytesRef.current = 0;
          setLiveGoalTokenEstimate(0);
        }
        if (runtimeKind === "harness") {
          const recent = await readRecentChatHistory(api, returnedSessionId);
          const recovered = await recoverHarnessHistory(
            recent.active.map(persistedMessage), turnId => api.getHarnessTurn(turnId),
          );
          if (detachedStreamsRef.current.has(controller)) return;
          setHistoryBeforeId(recent.beforeId);
          setHasOlderHistory(recent.hasOlder);
          setReplacedMessages(recent.replaced);
          setMessages(current => current.some(message => message.id === userId)
            ? reconcileAuthoritativeMessages(current, recovered) : current);
        }
      }
    } catch (error) {
      const detached = detachedStreamsRef.current.has(controller);
      const refused = sendWasRefused(error);
      // Until history shows otherwise, an existing chat's message may be
      // unsaved. It is remembered first: the operator can leave at any time.
      const unsettled = !requestCompleted && !turnStarted && !queuedFollowUp && initialSessionId
        ? rememberUnsettledSend(activeDraftStorageKey, {
          ...unsent, userId, content,
          knownIds: new Set(knownMessages.map((message) => message.id)),
          afterSequence: newestSequence(knownMessages),
          notice: refused && error instanceof Error ? notSentMessage(error.message, true) : unconfirmedSendMessage(error),
        }) : undefined;
      // This page was left: the chat settles the message when it opens again.
      if (unsettled && !workbenchShownRef.current) return;
      if (detached) {
        failQueuedFollowUp("The response was detached before this follow-up completed. Review it before retrying.");
        return;
      }
      if (requestCompleted) {
        setChatError(error instanceof Error ? error.message : "The response completed, but the conversation could not be refreshed.");
        return;
      }
      if (error instanceof ToolResultSharingDeclinedError || error instanceof RequestNotSentError) {
        // Core refused before accepting the turn and the operator declined:
        // nothing was saved, so the message leaves the transcript and goes
        // back where it can be sent again rather than reading as a failure.
        setMessages((current) => current.filter((message) => message.id !== userId && message.id !== assistantId));
        failQueuedFollowUp(error.message);
        returnedToComposer = !queuedFollowUp;
        if (unsettled) forgetUnsettledSends(activeDraftStorageKey, (send) => send === unsettled);
        if (returnedToComposer) returnToComposer(unsent);
        setChatError(notSentMessage(error.message, returnedToComposer));
        if (!initialSessionId) {
          // The returned words follow the composer back to a new chat.
          draftAbandonedSessionRef.current = previewOwnerRef.current || undefined;
          setSessionId("");
        }
        return;
      }
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_13", "A handled interface operation failed.", error, "sessions_page");
      followUpAutoDrainRef.current = false;
      const cancelled = controller.signal.aborted;
      const detail = cancelled ? "Response stopped by the operator." : error instanceof Error ? error.message : "Chat completion failed.";
      if (queuedFollowUp) {
        setQueuedFollowUps((current) => current.map((item) => item.id === queuedFollowUp.id
          ? { ...item, status: "failed", detail }
          : item));
      }
      setMessages((current) => current.map((message) => message.id === assistantId
        ? { ...message, state: cancelled ? "cancelled" : "error", detail }
        : message));
      setChatError(cancelled ? undefined : streamErrorNotice(error, detail));
      const failedTurnId = activeProviderTurnIdRef.current;
      const finalAnswerRetryable = Boolean(
        !cancelled
        && runtimeKind === "provider"
        && failedTurnId
        && error instanceof ApiError
        && error.code === "provider_final_answer_missing"
      );
      if (finalAnswerRetryable && failedTurnId) {
        setFailedProviderRecovery({
          turnId: failedTurnId,
          assistantId,
          request: chatRequest,
        });
      }
      if (returnedSessionId && !cancelled) {
        try {
          const recent = await readRecentChatHistory(api, returnedSessionId);
          // Another chat opened during this read owns the transcript now.
          if (detachedStreamsRef.current.has(controller)) return;
          const authoritative = recent.active;
          if (authoritative.length || unsettled) {
            const recovered = await recoverHarnessHistory(authoritative.map(persistedMessage), turnId => api.getHarnessTurn(turnId));
            if (detachedStreamsRef.current.has(controller) || controller.signal.aborted || (unsettled && !workbenchShownRef.current)) return;
            if (unsettled && historyHasSend(unsettled, recovered)) {
              forgetUnsettledSends(activeDraftStorageKey, (send) => send === unsettled);
              if (!(error instanceof ApiError)) setChatError("Core saved this message, but the connection was lost before its response. You do not need to send it again.");
            } else if (unsettled) {
              returnedToComposer = true;
              // Core said no, so nothing is left to check; otherwise history
              // read later may still show that it has the message.
              if (refused) forgetUnsettledSends(activeDraftStorageKey, (send) => send === unsettled);
              else unsettled.returned = true;
              returnToComposer(unsent);
              setChatError(unsettled.notice);
            }
            setHistoryBeforeId(recent.beforeId);
            setHasOlderHistory(recent.hasOlder);
            setReplacedMessages(recent.replaced);
            setMessages((current) => {
              if (!finalAnswerRetryable || !failedTurnId) return recovered;
              const failedAssistant = current.find((message) => message.id === assistantId);
              return failedAssistant ? [...withoutTurnOutcome(recovered, failedTurnId), failedAssistant] : recovered;
            });
          }
          await refreshSessions(returnedSessionId);
        } catch (caughtError) {
          void logCaughtDiagnostic("interface.sessions_page.caught_failure_14", "A handled interface operation failed.", caughtError, "sessions_page");
          if (detachedStreamsRef.current.has(controller)) return;
          // Keep the visible safe error when Core history cannot be refreshed.
          setSessionId(initialSessionId ?? "");
        }
      } else if (!initialSessionId) {
        draftAbandonedSessionRef.current = previewOwnerRef.current || undefined;
        setSessionId("");
      }
    } finally {
      const kept = returnedToComposer || unsettledSends(activeDraftStorageKey).some((send) => send.userId === userId);
      if (!kept) submittedImages.forEach((image) => URL.revokeObjectURL(image.previewUrl));
      if (queuedFollowUp && followUpDrainIdRef.current === queuedFollowUp.id) {
        followUpDrainIdRef.current = undefined;
      }
      if (queuedFollowUp && requestCompleted) {
        setQueuedFollowUps((current) => current.filter((item) => item.id !== queuedFollowUp.id));
      }
      if (abortRef.current === controller) {
        abortRef.current = undefined;
        streamBackendRef.current = undefined;
        setChatReconnecting(false);
        setSending(false);
      }
      if (chatRequest.goalId && detachedStreamsRef.current.has(controller)) {
        // The chat opened instead reads its own goal and counts its own stream.
        liveGoalStreamBytesRef.current = 0;
      } else if (chatRequest.goalId && !requestCompleted) {
        void readProviderGoal().finally(() => {
          liveGoalStreamBytesRef.current = 0;
          setLiveGoalTokenEstimate(0);
        });
      }
    }
  };



  const alwaysAllowSshHost = async (alias: string) => {
    if (!api || approvalDecisionBusy) return;
    const selectionGeneration = sessionSelectionGenerationRef.current;
    try {
      await api.saveSshEnvironment(alias, { commandApproval: "allow" });
    } catch (saveError) {
      void logCaughtDiagnostic("interface.sessions.ssh_always_allow_failed", "A handled interface operation failed.", saveError, "sessions");
      if (chatIsOpen()) setChatError(saveError instanceof Error ? saveError.message : "Could not update the host's approval setting.");
      return;
    }
    await decideInlineApproval("approve", selectionGeneration);
  };
  // The decision always reaches Core; the page follows it only while the
  // selection it was made in is still the open one.
  const decideInlineApproval = async (decision: "approve" | "edit" | "reject" | "stop", selectionGeneration = sessionSelectionGenerationRef.current) => {
    if (!pendingResponse || !api || approvalDecisionBusy) return;
    const selectionIsCurrent = () => sessionSelectionGenerationRef.current === selectionGeneration;
    const approvalId = typeof pendingResponse.approval.id === "string"
      ? pendingResponse.approval.id
      : undefined;
    if (!approvalId) {
      setChatError("The pending approval is missing its durable ID.");
      return;
    }
    if (selectionIsCurrent()) setApprovalDecisionBusy(true);
    let resumeViewer: ReturnType<typeof beginGuardedStream> | undefined;
    try {
      let editedArguments: Record<string, unknown> | undefined;
      if (decision === "edit") {
        const exact = pendingResponse.approval.exact_request;
        const current = exact && typeof exact === "object" && "arguments" in exact
          ? (exact as Record<string, unknown>).arguments
          : {};
        const edited = globalThis.prompt(
          "Edit the exact JSON arguments before approval",
          JSON.stringify(current ?? {}, null, 2),
        );
        if (edited === null) return;
        const parsed: unknown = JSON.parse(edited);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("Edited arguments must be one JSON object.");
        }
        editedArguments = parsed as Record<string, unknown>;
      }
      await resolveApproval(approvalId, {
        decision: decision === "edit" ? "approve" : decision,
        editedArguments,
      });
      window.dispatchEvent(new Event("nebula:chat-attention-changed"));
      if (!selectionIsCurrent()) return;
      refreshSessionState();
      if (pendingResponse.request.backend === "harness") {
        if (decision === "stop") {
          followUpAutoDrainRef.current = false;
          setMessages((current) => current.map((message) => message.id === pendingResponse.assistantId
            ? { ...message, state: "cancelled", elapsedMs: elapsedSince(message.createdAt), detail: "Response stopped by the operator." }
            : message));
        } else {
          setMessages((current) => current.map((message) => message.id === pendingResponse.assistantId
            ? { ...message, state: "streaming" }
            : message));
        }
        setPendingResponse(undefined);
        return;
      }
      if (decision === "stop") {
        followUpAutoDrainRef.current = false;
        setMessages((current) => current.map((message) => message.id === pendingResponse.assistantId
        ? { ...message, state: "cancelled", elapsedMs: elapsedSince(message.createdAt), detail: "Response stopped by the operator." }
          : message));
        setPendingResponse(undefined);
        return;
      }
      setSending(true);
      liveWorkRef.current.delete(pendingResponse.assistantId);
      liveToolCountRef.current.delete(pendingResponse.assistantId);
      setMessages((current) => current.map((message) => message.id === pendingResponse.assistantId
        ? { ...message, state: "streaming", content: "", reasoning: "", liveWork: undefined }
        : message));
      resumeViewer = beginGuardedStream(
        {generation: sessionSelectionGenerationRef, abort: abortRef, backend: streamBackendRef}, "provider",
      );
      const response = await api.resumeChatTurn(
        pendingResponse.turnId,
        pendingResponse.request,
        resumeViewer.guard((streamEvent) => applyChatEvent(
          streamEvent,
          pendingResponse.assistantId,
          pendingResponse.userId,
          pendingResponse.request,
        )),
        resumeViewer.controller.signal,
      );
      if (!selectionIsCurrent()) return;
      if (response?.sessionId) {
        await refreshSessions(response.sessionId);
      }
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_15", "A handled interface operation failed.", error, "sessions_page");
      if (selectionIsCurrent()) setChatError(streamErrorNotice(error, "Could not resume the response."));
    } finally {
      resumeViewer?.release();
      if (selectionIsCurrent()) { setApprovalDecisionBusy(false); setSending(false); }
    }
  };

  const retryProviderFinalAnswer = async () => {
    if (runtimeProfilesLoading || !api || !failedProviderRecovery) return;
    const recovery = failedProviderRecovery;
    const stream = beginGuardedStream(
      { generation: sessionSelectionGenerationRef, abort: abortRef, backend: streamBackendRef },
      "provider",
    );
    setFailedProviderRecovery(undefined);
    setSending(true);
    setChatError(undefined);
    setMessages((current) => current.map((message) => message.id === recovery.assistantId
      ? { ...message, state: "streaming", detail: undefined }
      : message));
    try {
      const response = await api.resumeChatTurn(
        recovery.turnId,
        recovery.request,
        stream.guard((streamEvent) => applyChatEvent(
          streamEvent,
          recovery.assistantId,
          "",
          recovery.request,
        )),
        stream.controller.signal,
      );
      if (!stream.isCurrent()) return;
      if (response?.sessionId) await refreshSessions(response.sessionId);
    } catch (error) {
      void logCaughtDiagnostic(
        "interface.sessions_page.final_answer_retry_failed",
        "A provider final answer could not be retried.",
        error,
        "sessions_page",
      );
      if (!stream.isCurrent()) return;
      const cancelled = stream.controller.signal.aborted;
      const detail = cancelled
        ? "Response stopped by the operator."
        : error instanceof Error
          ? error.message
          : "Could not retry the final answer.";
      if (
        !cancelled
        && error instanceof ApiError
        && error.code === "provider_final_answer_missing"
      ) {
        setFailedProviderRecovery(recovery);
      }
      setMessages((current) => current.map((message) => message.id === recovery.assistantId
        ? { ...message, state: cancelled ? "cancelled" : "error", detail }
        : message));
      setChatError(cancelled ? undefined : streamErrorNotice(error, detail));
    } finally {
      stream.release();
      if (stream.isCurrent()) setSending(false);
    }
  };

  const onComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (skillToken && event.key === "Escape") {
      event.preventDefault();
      setSkillToken(undefined);
      return;
    }
    if (skillToken && matchingHarnessSkills.length > 0) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        setSkillMenuIndex((current) => {
          const delta = event.key === "ArrowDown" ? 1 : -1;
          return (current + delta + matchingHarnessSkills.length) % matchingHarnessSkills.length;
        });
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        setSkillToken(undefined);
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        const skill = matchingHarnessSkills[skillMenuIndex];
        if (skill) selectHarnessSkill(skill);
        return;
      }
    }
    if (composerHistoryKey(event)) return;
    if (isSendNowShortcut(event) && canStopAndSend && draft.trim()) {
      event.preventDefault();
      void stopAndSend();
      return;
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      event.currentTarget.form?.requestSubmit();
    }
  };

  const openArtifacts = async (card: ToolLifecycleCard) => {
    setArtifactInspector(card);
    setArtifactQuery("");
    setArtifactSearchQuery("");
    setArtifactSearch(undefined);
    setArtifactRead(undefined);
    if (!api) return;
    const isCurrent = beginArtifactRequest();
    try {
      const artifacts = await api.listToolCallArtifacts(card.toolCallId);
      setArtifactInspector((current) => current?.toolCallId === card.toolCallId
        ? { ...current, artifacts }
        : current);
    } catch (listError) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_20", "A handled interface operation failed.", listError, "sessions_page");
      if (isCurrent()) setArtifactError(listError instanceof Error ? listError.message : "Could not list all tool artifacts.");
    } finally {
      if (isCurrent()) setArtifactBusy(false);
    }
  };

  const searchArtifacts = async (event: FormEvent) => {
    event.preventDefault();
    if (!api || !artifactInspector || !artifactQuery.trim()) return;
    const isCurrent = beginArtifactRequest();
    setArtifactRead(undefined);
    try {
      const query = artifactQuery.trim();
      const found = await api.searchToolOutput(artifactInspector.toolCallId, query);
      if (!isCurrent()) return;
      setArtifactSearch(found);
      setArtifactSearchQuery(query);
    } catch (searchError) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_17", "A handled interface operation failed.", searchError, "sessions_page");
      if (isCurrent()) setArtifactError(searchError instanceof Error ? searchError.message : "Could not search tool artifacts.");
    } finally { if (isCurrent()) setArtifactBusy(false); }
  };

  const searchMoreArtifacts = async () => {
    const cursor = artifactSearch?.continuationCursor;
    if (!api || !artifactInspector || !cursor || !artifactSearchQuery) return;
    const isCurrent = beginArtifactRequest();
    try {
      const page = await api.searchToolOutput(artifactInspector.toolCallId, artifactSearchQuery, { cursor });
      if (isCurrent()) setArtifactSearch((current) => appendSearchPage(current, page));
    } catch (searchError) {
      void logCaughtDiagnostic("interface.sessions_page.artifact_search_more_failed", "More artifact matches could not be loaded.", searchError, "sessions_page");
      if (isCurrent()) setArtifactError(searchError instanceof Error ? searchError.message : "Could not load more matches.");
    } finally { if (isCurrent()) setArtifactBusy(false); }
  };

  const readArtifact = async (artifactId: string, startingLine = 1, cursor?: string) => {
    if (!api) return;
    const isCurrent = beginArtifactRequest();
    try {
      const read = await api.readToolOutput(artifactId, startingLine, undefined, cursor);
      if (isCurrent()) setArtifactRead(read);
    } catch (readError) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_18", "A handled interface operation failed.", readError, "sessions_page");
      if (isCurrent()) setArtifactError(readError instanceof Error ? readError.message : "Could not read the artifact.");
    } finally { if (isCurrent()) setArtifactBusy(false); }
  };

  const decideHarnessInteraction = async (
    interaction: HarnessInteraction,
    action: "answer" | "decline",
  ) => {
    if (!api || harnessControlBusy) return;
    setHarnessControlBusy(true);
    setChatError(undefined);
    try {
      let response: Record<string, unknown> = {};
      if (action === "answer") {
        const raw = interactionAnswers[interaction.id] ?? "";
        if (interaction.kind === "mcp_elicitation") {
          const parsed: unknown = JSON.parse(raw || "{}");
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
            throw new Error("MCP form input must be a JSON object.");
          }
          response = parsed as Record<string, unknown>;
        } else {
          const questions = interaction.questions;
          response = Object.fromEntries(questions.map((question, index) => [
            typeof question.id === "string" ? question.id : `question_${index + 1}`,
            interactionAnswers[`${interaction.id}:${typeof question.id === "string" ? question.id : index}`] ?? raw,
          ]));
        }
      }
      const updated = await api.decideHarnessInteraction(interaction.id, action, response);
      window.dispatchEvent(new Event("nebula:chat-attention-changed"));
      setHarnessInteractions((current) => current.map((item) => item.id === updated.id ? updated : item));
      setInteractionAnswers((current) => Object.fromEntries(
        Object.entries(current).filter(([key]) => key !== interaction.id && !key.startsWith(`${interaction.id}:`)),
      ));
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.interaction_decision", "Could not resolve harness interaction.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not resolve harness input.");
    } finally {
      setHarnessControlBusy(false);
    }
  };

  const stopCurrentResponse = async (): Promise<boolean> => {
    followUpAutoDrainRef.current = false;
    const reloadSessionId = sessionId;
    // An interrupted turn has no live bubble to settle in place.
    const stoppedRecovery = runtimeKind === "provider" && Boolean(interruptedRecovery);
    if (runtimeKind === "harness" && api) {
      const turnId = harnessProgress?.turnId ?? harnessActivity?.turnId
        ?? [...messages].reverse().find((message) => message.state === "streaming")?.harnessTurnId;
      if (turnId) {
        try {
          await api.stopHarnessTurn(turnId);
        } catch (error) {
          void logCaughtDiagnostic("interface.sessions_page.harness_stop", "Could not stop harness turn.", error, "sessions_page");
          if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not stop the harness turn.");
          return false;
        }
      }
    } else if (api) {
      const turnId = activeProviderTurnIdRef.current ?? pendingResponse?.turnId ?? interruptedRecovery?.turn.id
        ?? (authoritativeState?.busy ? authoritativeState.turn_id : undefined);
      if (turnId) {
        try {
          await api.cancelChatTurn(turnId);
        } catch (error) {
          void logCaughtDiagnostic("interface.sessions_page.provider_stop", "Could not stop provider turn.", error, "sessions_page");
          if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not stop the provider turn.");
          return false;
        }
        // The page settles a live turn itself; its outcome needs no reload.
        if (!stoppedRecovery) finishedProviderTurnsRef.current.add(turnId);
      }
    }
    // The stop is saved in Core. Everything below settles the open chat, whose
    // stream, turn and goal are another conversation's once the operator left.
    if (!chatIsOpen()) return true;
    if (runtimeKind === "provider" && api) {
      setInterruptedRecovery(undefined);
      setWaitingCallback(undefined);
    }
    harnessFollowDetachRef.current?.();
    harnessFollowDetachRef.current = undefined;
    abortRef.current?.abort();
    activeProviderTurnIdRef.current = undefined;
    setPendingResponse(undefined);
    setHarnessProgress(undefined);
    setMessages((current) => cancelActiveAssistantMessage(current));
    setSending(false);
    refreshSessionState();
    if (runtimeKind === "harness" && reloadSessionId) {
      await selectSession(reloadSessionId, false);
    } else if (api && reloadSessionId) {
      if (stoppedRecovery) await selectSession(reloadSessionId, false, true);
      try {
        const goal = await api.getChatGoal(reloadSessionId);
        if (chatIsOpen()) setProviderGoal(goal);
      } catch (error) {
        if (chatIsOpen() && !(error instanceof ApiError && error.status === 404)) {
          void logCaughtDiagnostic("interface.sessions.goal_stop_refresh_failed", "The paused goal could not be refreshed after stopping its response.", error, "goal");
          setProviderGoalError(error instanceof Error ? error.message : "Goal status could not be refreshed.");
        }
      }
    }
    return true;
  };

  // Send now: Core puts the message first and moves on from the response
  // stopped for it, so the hand-off holds even if this tab closes meanwhile.
  // If the stop fails, the message still waits at the front of the queue.
  const stopAndSend = async () => {
    if (harnessControlBusy) return;
    if (!await submit(undefined, undefined, {interrupt: true})) return;
    setHarnessControlBusy(true);
    await stopCurrentResponse();
    setHarnessControlBusy(false);
  };
  const sendQueuedNow = async (item: QueueItem) => {
    if (harnessControlBusy) return;
    if (!await coreQueue.mutate({action: "interrupt", item_id: item.id})) return;
    // Stop only the chat the message was sent in, not one opened meanwhile.
    if (!canStopAndSend || activeSessionIdRef.current !== sessionId) return;
    setHarnessControlBusy(true);
    await stopCurrentResponse();
    setHarnessControlBusy(false);
  };

  const steerCurrentHarness = async (guidance?: string) => {
    if (!api || harnessControlBusy) return;
    const turnId = harnessProgress?.turnId ?? harnessActivity?.turnId;
    if (!turnId) return;
    const text = guidance?.trim();
    if (!text) {
      composerRef.current?.focus();
      return;
    }
    setHarnessControlBusy(true);
    setChatError(undefined);
    try {
      await api.steerHarnessTurn(turnId, text);
      takeSubmittedDraft(text);
      if (chatIsOpen()) setMessageActionStatus("Guidance sent to the active harness turn.");
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.harness_steer", "The active harness turn could not be steered.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not steer the harness turn.");
    } finally {
      setHarnessControlBusy(false);
    }
  };

  const retryHarnessMessage = async (message: ConversationMessage) => {
    if (runtimeProfilesLoading || !api || !message.harnessTurnId || harnessControlBusy) return;
    const approved = await confirm({
      title: "Retry harness turn?",
      message: "This starts a linked new turn and preserves the failed execution unchanged. If the failure paused a goal, the goal resumes.",
      confirmLabel: "Start retry",
    });
    if (!approved) return;
    setHarnessControlBusy(true);
    try {
      await api.retryHarnessTurn(message.harnessTurnId);
      if (!chatIsOpen()) return;
      setHarnessProgress({ phase: "queued", detail: "Linked retry queued.", turnId: message.harnessTurnId });
      if (sessionId) await selectSession(sessionId);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.harness_retry", "The harness turn could not be retried.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not retry the harness turn.");
    } finally {
      setHarnessControlBusy(false);
    }
  };

  const rewindCheckpoint = async (item: HarnessActivityItem) => {
    const checkpointSessionId = item.sessionId ?? harnessSessionId;
    if (!api || !checkpointSessionId || !item.itemId || harnessControlBusy) return;
    const approved = await confirm({
      title: "Rewind files to checkpoint?",
      message: "The harness will restore tracked files to this checkpoint. This is available only while the session is idle.",
      confirmLabel: "Rewind files",
      tone: "danger",
    });
    if (!approved) return;
    setHarnessControlBusy(true);
    try {
      await api.rewindHarnessCheckpoint(checkpointSessionId, item.itemId);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.harness_rewind", "The harness checkpoint could not be rewound.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not rewind the checkpoint.");
    } finally {
      setHarnessControlBusy(false);
    }
  };

  const stopSubagent = async (item: HarnessActivityItem) => {
    if (!api || !item.turnId || !item.itemId || harnessControlBusy) return;
    setHarnessControlBusy(true);
    try {
      await api.stopHarnessSubagent(item.turnId, item.itemId);
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.harness_subagent_stop", "The harness subagent could not be stopped.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not stop the subagent.");
    } finally {
      setHarnessControlBusy(false);
    }
  };

  const saveRawArtifact = async (artifact: ToolArtifactReference) => {
    const panel = artifactInspector?.toolCallId;
    if (!api || !await confirm({
      title: "Open raw tool output?",
      message: "Raw tool output may contain secrets, exploit payloads, or untrusted instructions. Acknowledge this data boundary before saving the immutable artifact.",
      confirmLabel: "Acknowledge and save",
    })) return;
    try {
      const downloaded = await api.downloadToolArtifact(artifact.artifactId);
      const url = URL.createObjectURL(downloaded.blob);
      const anchor = document.createElement("a");
      anchor.href = url; anchor.download = downloaded.filename ?? artifact.filename ?? artifact.artifactId; anchor.click();
      URL.revokeObjectURL(url);
    } catch (downloadError) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_19", "A handled interface operation failed.", downloadError, "sessions_page");
      if (artifactPanelRef.current === panel) setArtifactError(downloadError instanceof Error ? downloadError.message : "Could not save the artifact.");
    }
  };

  const continueAsMission = async () => {
    const chat = sessions.find((item) => item.id === sessionId);
    const objective = [...messages].reverse().find((item) => item.role === "user")?.content;
    if (!engagement || !chat?.harnessProfileId || !chat.harnessSessionId || !objective) return;
    try {
      const harness = harnesses.find((item) => item.id === chat.harnessProfileId);
      const attached = harnessSessions.find((item) => item.id === chat.harnessSessionId);
      let allowCloudToolResults = false;
      if (attached?.mcpServerIds.length && harness && !harness.localOnly) {
        if (!harness.permitsSensitiveData) {
          setChatError("This harness profile is text-only. Permit project/document data in Settings before continuing with MCP.");
          return;
        }
        allowCloudToolResults = await confirm({
          title: "Allow MCP results in this mission?",
          message: `Allow bounded MCP tool inputs and results to reach ${harness.name} for the continued mission?`,
          confirmLabel: "Continue as mission",
        });
        if (!allowCloudToolResults) return;
      }
      await startMission({
        engagementId: engagement.id,
        name: `Continue: ${chat.title ?? "assistant investigation"}`,
        objective,
        backend: "harness",
        harnessProfileId: chat.harnessProfileId,
        harnessSessionId: chat.harnessSessionId,
        model: chat.model,
        allowCloudToolResults,
      });
      if (workbenchShownRef.current && chatIsOpen()) setView("missions");
    } catch (error) {
      void logCaughtDiagnostic("interface.sessions_page.caught_failure_16", "A handled interface operation failed.", error, "sessions_page");
      if (chatIsOpen()) setChatError(error instanceof Error ? error.message : "Could not continue this chat as a mission.");
    }
  };

  useEffect(() => {
    if (!sessionActionsId) return;
    const closeOnOutsidePointer = (event: PointerEvent) => {
      const target = event.target as Node;
      if (sessionActionsMenuRef.current?.contains(target) || sessionActionsButtonRef.current?.contains(target)) return;
      setSessionActionsId(undefined);
    };
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      setSessionActionsId(undefined);
      sessionActionsButtonRef.current?.focus();
    };
    const closeOnViewportChange = () => setSessionActionsId(undefined);
    // Keep the menu beside its trigger when the conversation list scrolls.
    // A scroll queued by the click that opens it can arrive after the menu mounts.
    const syncOnTriggerScroll = (event: Event) => {
      const trigger = sessionActionsButtonRef.current;
      if (!trigger) { closeOnViewportChange(); return; }
      if (!(event.target instanceof Node) || (event.target !== document && !event.target.contains(trigger))) return;
      const bounds = trigger.getBoundingClientRect();
      const scrollBounds = event.target instanceof Element ? event.target.getBoundingClientRect() : undefined;
      if (bounds.bottom <= Math.max(0, scrollBounds?.top ?? 0)
        || bounds.top >= Math.min(window.innerHeight, scrollBounds?.bottom ?? window.innerHeight)) {
        closeOnViewportChange();
        return;
      }
      const menuHeight = sessionActionsMenuRef.current?.getBoundingClientRect().height ?? 310;
      const next = conversationActionsPosition(bounds, menuHeight);
      setSessionActionsPosition(current => current && current.left === next.left && current.top === next.top
        && current.openAbove === next.openAbove && current.maxHeight === next.maxHeight ? current : next);
    };
    document.addEventListener("pointerdown", closeOnOutsidePointer);
    document.addEventListener("keydown", closeOnEscape);
    document.addEventListener("scroll", syncOnTriggerScroll, true);
    window.addEventListener("resize", closeOnViewportChange);
    // The first item an operator can act on, whichever actions this conversation offers.
    requestAnimationFrame(() => sessionActionsMenuRef.current?.querySelector<HTMLButtonElement>('[role="menuitem"]:not(:disabled):not([hidden])')?.focus());
    return () => {
      document.removeEventListener("pointerdown", closeOnOutsidePointer);
      document.removeEventListener("keydown", closeOnEscape);
      document.removeEventListener("scroll", syncOnTriggerScroll, true);
      window.removeEventListener("resize", closeOnViewportChange);
    };
  }, [sessionActionsId]);
  useEffect(() => {
    if (!assistantSettingsOpen) return;
    const closeOnOutsidePointer = (event: PointerEvent) => {
      const target = event.target as Node;
      if (assistantSettingsPanelRef.current?.contains(target) || assistantSettingsButtonRef.current?.contains(target) || isGuideLayerTarget(event.target)) return;
      if (event.target instanceof Element && event.target.closest("[data-assistant-settings-trigger]")) return;
      setAssistantSettingsOpen(false);
    };
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      event.preventDefault();
      setAssistantSettingsOpen(false);
      assistantSettingsButtonRef.current?.focus();
    };
    document.addEventListener("pointerdown", closeOnOutsidePointer);
    document.addEventListener("keydown", closeOnEscape);
    requestAnimationFrame(() => assistantSettingsPanelRef.current?.focus());
    return () => {
      document.removeEventListener("pointerdown", closeOnOutsidePointer);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [assistantSettingsOpen]);
  const authoritativeProviderBusy = runtimeKind === "provider" && Boolean(authoritativeState?.busy);
  // A dead worker's stream segment can fail while Core is already recovering
  // its turn. Wait for the durable outcome before showing a failure card that
  // would briefly shrink and then restore the transcript viewport.
  const showChatError = chatError !== undefined && !(
    runtimeKind === "provider"
    && chatError instanceof ApiError
    && chatError.code === "chat_stream_failed"
    && authoritativeState?.execution !== "failed"
    && authoritativeState?.execution !== "needs_stop"
  );
  const composerBusy = sending || authoritativeProviderBusy || pendingResponseActive || Boolean(interruptedRecovery) || Boolean(waitingCallback);
  // Core refuses new turns in a held project; the draft stays until release.
  const canSend = Boolean(!requestedSessionPending && (!sessionId || sessionReadReady) && api && coreState === "online" && engagement && runtimeReady && runtimeModel.trim() && (draft.trim() || pendingImages.length) && !composerBusy && !assistantSettingsBusy && !uploadingImage && !submittingMessage && !projectHold.held && !activeChatHold);
  // Release and send needs everything Send does except the chat's own hold.
  const canReleaseAndSend = Boolean(activeChatHold && !requestedSessionPending && sessionReadReady && api && coreState === "online" && engagement && runtimeReady && runtimeModel.trim() && (draft.trim() || pendingImages.length) && !composerBusy && !assistantSettingsBusy && !uploadingImage && !submittingMessage);
  const canSteerCurrentHarness = Boolean(
    !isHarnessCommand(draft)
    && sending
    && runtimeKind === "harness"
    && selectedHarness?.capabilities?.steering
    && (harnessProgress?.turnId || harnessActivity?.turnId)
    && !harnessControlBusy,
  );
  const canStopAndSend = Boolean(
    // An interrupted response is stopped for this message too: it has not ended.
    (sending || authoritativeProviderBusy || (runtimeKind === "provider" && Boolean(interruptedRecovery)))
    && (runtimeKind === "provider" || (selectedHarness?.capabilities?.interruption === true && (harnessProgress?.turnId || harnessActivity?.turnId)))
    && !harnessControlBusy,
  );
  const queueMode = composerBusy && !canSteerCurrentHarness;
  const reloadActiveConversation = async () => {
    if (!sessionId || reloadingConversation) return;
    setReloadingConversation(true);
    await selectSession(sessionId, false);
    refreshSessionState();
    setReloadingConversation(false);
  };
  const visibleHarnessProgress: HarnessProgress | undefined = authoritativeState && harnessSessionId
    ? {phase: authoritativeState.execution === "continuing" ? "decision_recorded" : authoritativeState.execution === "idle" ? "ready" : authoritativeState.execution,
       detail: authoritativeState.detail, sessionId: harnessSessionId, turnId: authoritativeState.harness_turn_id ?? undefined}
    : runtimeKind !== "harness" || !harnessSessionId
    ? harnessProgress
    : harnessProgress ?? (harnessActivityError
      ? { phase: "status_unavailable", detail: harnessActivityError, sessionId: harnessSessionId }
      : harnessActivity
        ? {
            phase: harnessActivity.busy
              ? harnessActivity.turnStatus === "waiting_approval" ? "waiting_approval" : harnessActivity.turnStatus ?? "running"
              : "ready",
            detail: harnessActivity.detail,
            sessionId: harnessActivity.sessionId,
            turnId: harnessActivity.turnId,
          }
        : { phase: "connecting", detail: "Reading authoritative harness activity from Core.", sessionId: harnessSessionId });
  const showHarnessProgress = runtimeKind === "harness"
    && Boolean(visibleHarnessProgress)
    && visibleHarnessProgress?.phase !== "ready"
    && visibleHarnessProgress?.phase !== "complete";
  // Core owns execution state; a native session change is a separate receipt.
  const harnessRuntimeChange = authoritativeState?.session_id === sessionId && harnessProgress?.phase === "command_runtime_session_created"
    && harnessProgress.sessionId === harnessSessionId && harnessProgress.turnId === authoritativeState.harness_turn_id
    ? harnessProgress : undefined;
  const harnessProgressSession = harnessRuntimeChange ?? visibleHarnessProgress;
  const runnableLanguages = useMemo(() => new Set<ExecutionLanguage>(
    executionCapabilities?.runtimes
      .filter((runtime) => runtime.unrestrictedNetwork)
      .map((runtime) => runtime.language) ?? [],
  ), [executionCapabilities]);
  const assistantRunnableLanguages = useMemo(() => new Set<ExecutionLanguage>([...runnableLanguages, "bash", "sh"]), [runnableLanguages]);
  const pendingHarnessRequests = authoritativeState?.pending.length ?? harnessInteractions.filter((item) => item.status === "pending").length;
  const decisionNotice = authoritativeState
    ? authoritativeState.execution === "continuing" ? authoritativeState.decisions.at(-1) : undefined
    : resolvedApproval;
  const showHarnessStatusRail = runtimeKind === "harness"
    && (!decisionNotice || pendingHarnessRequests > 0)
    && Boolean(harnessActivity)
    && Boolean((authoritativeState?.busy ?? harnessActivity?.busy) || pendingHarnessRequests || harnessActivity?.goal);
  const assistantSource = runtimeKind === "harness"
    ? selectedHarness?.name ?? "Agent harness"
    : selectedProvider?.name ?? "Model provider";
  const runtimeConfiguration = [
    runtimeModel,
    runtimeKind === "harness" && harnessReasoningEffort ? `${harnessReasoningEffort} effort` : "",
    runtimeKind === "harness" && harnessServiceTier ? `${harnessServiceTier} speed` : "",
  ].filter(Boolean).join(" · ");

  const [oneBrowserCutover, setOneBrowserCutover] = useState(isElectronRuntime());
  const [agentSecurityEnabled, setAgentSecurityEnabled] = useState(false);
  const [securityDashboardOpen, setSecurityDashboardOpen] = useState(false);
  useEffect(() => {
    if (!api) return;
    let current = true;
    void api.request<{ one_browser_cutover: boolean; agent_security_enabled?: boolean }>("desktop-browser-mode")
      .then((mode) => {
        if (!current) return;
        setOneBrowserCutover(mode.one_browser_cutover);
        setAgentSecurityEnabled(mode.agent_security_enabled === true);
      })
      .catch((caught) => {
        void logCaughtDiagnostic("interface.sessions.browser_mode_failed", "The desktop browser mode could not be loaded.", caught, "sessions_page");
        if (current) {
          setOneBrowserCutover(isElectronRuntime());
          setAgentSecurityEnabled(false);
        }
      });
    return () => { current = false; };
  }, [api]);
  const browserEngine = oneBrowserCutover ? "electron" : searchParams.get("browserEngine") === "native" || (!searchParams.has("browserEngine") && searchParams.has("browserTool")) ? "native" : "managed";
  const setBrowserEngine = (engine: "managed" | "native") => {
    updateSearchParams(params => params.set("browserEngine", engine), { replace: true });
  };
  const attachBrowserContext = useCallback((request: Parameters<typeof requestChatContext>[0]) => { setBrowserAssistantOpen(true); requestChatContext(request, "browser"); }, [requestChatContext]);
  const runInTerminal = useCallback((candidate: FencedRunCandidate) => {
    setTerminalCommandRequest({ id: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}`, source: candidate.source });
    if (view === "chat" && !compact) {
      // Keep the conversation in place and run beside it.
      setChatTerminalOpen(true);
      return;
    }
    // Phones give the shell the whole screen; the command's output stays visible.
    setTerminalAssistantOpen(!compact);
    setView("terminal");
  }, [compact, setChatTerminalOpen, setView, view]);
  // Parent composer keystrokes and stream frames must not render the second
  // transcript. These callbacks keep their identity while using the latest
  // parent state when the operator actually closes or reveals the pane.
  const sideChatActions = useStableActions({
    close: () => { void closeSideChat(); },
    create: () => { void openSideChat(true); },
    back: () => updateSearchParams(params => { params.set("sideChat", "none"); params.delete("panelTab"); params.delete("side"); }),
    select: selectSideChat,
    selectTool: selectToolTab,
    closeTool: closeToolTab,
    showConversations: () => setMobileListOpen(true),
    unavailable: unavailableSideChat,

  });
  const collapseBrowserAssistant = () => {
    setBrowserAssistantOpen(false);
    requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('button[aria-controls="browser-assistant-panel"]')?.focus({ preventScroll: true }));
  };

  const [transcriptSearchOpen, setTranscriptSearchOpen] = useState(false);
  const transcriptSearchButtonRef = useRef<HTMLButtonElement>(null);
  useEffect(() => { setTranscriptSearchOpen(false); }, [sessionId, view]);
  const closeTranscriptSearch = () => {
    setTranscriptSearchOpen(false);
    // Phones open search from the Conversation actions menu; focus returns there.
    (transcriptSearchButtonRef.current ?? mobileConversationActionsRef.current)?.focus();
  };
  const transcriptSearchAction = <button ref={transcriptSearchButtonRef} type="button" className="icon-button subtle transcript-search-toggle" data-guide="transcript-search" aria-label="Search messages and bookmarks" title="Search messages and bookmarks" aria-expanded={transcriptSearchOpen} aria-controls={transcriptSearchOpen ? "assistant-transcript-search" : undefined} onClick={() => setTranscriptSearchOpen(open => !open)}><Search size={18} aria-hidden="true" /></button>;

  const followUp = usePostToolFollowUp(!shellOnly && !embeddedSideChat ? api : undefined, engagement?.id, providers, harnesses);
  const [chatToolsOpen, setChatToolsOpen] = useState(false);
  useGuideAction("open-chat-tools", () => {
    if (compact) setMobileConversationMenuOpen(true);
    else setChatToolsOpen(true);
  });
  const chatToolsRef = useRef<HTMLDivElement>(null);
  const chatToolsButtonRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!chatToolsOpen) return;
    const closeOutside = (event: PointerEvent) => {
      if (!chatToolsRef.current?.contains(event.target as Node)) setChatToolsOpen(false);
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [chatToolsOpen]);
  useEffect(() => { setChatToolsOpen(false); }, [view, routeProjectId]);
  useEffect(() => {
    // Hydrating the chat already named by the URL is not a new navigation.
    // Initial recent-chat restoration carries that intent when it writes the URL.
    const restoring = chatToolsRestorationRef.current === requestedSessionId;
    chatToolsRestorationRef.current = undefined;
    if (!restoring) setChatToolsOpen(false);
  }, [requestedSessionId]);
  const FullScreenIcon = fullScreen ? Minimize2 : Maximize2;
  const focusLabel = fullScreen ? "Exit full screen" : "Full screen";
  const focusAction = <button className="button secondary workbench-full-screen-toggle" type="button"
            aria-label={focusLabel} title={fullScreen ? "Exit full screen (Esc)" : "Full screen within Nebula"}
            aria-pressed={fullScreen} onClick={() => setFullScreen((value) => !value)}>
            <FullScreenIcon size={16} aria-hidden="true" /><span>{focusLabel}</span>
            {fullScreen && !compact && <kbd aria-hidden="true">Esc</kbd>}
          </button>;
  const openConversation = sessions.find(session => session.id === sessionId);
  const openConversationStage = openConversation ? butlerConversationStage(openConversation, sidebarActivity([openConversation], sessionActivity)[openConversation.id]) : undefined;
  const conversationTitle = openConversation?.title
    ?? (loadingHistory || transcriptRuntimeWait > 0 ? "Loading conversation…" : conversationOpen ? "New conversation" : "No conversation open");
  const studioRailAvailable = Boolean(sessionId && !shellOnly && !fullScreen && !embeddedSideChat && !sidePanelOpen
    && !chatTerminalOpen && !sessionInspectorOpen && !sideView);
  const reloadGoal = () => {
    setProviderGoalLoading(true);
    setProviderGoalError(undefined);
    void readProviderGoal().finally(() => setProviderGoalLoading(false));
  };
  useProjectRuntimeRecovery(api, goalRuntimeWait, () => { setGoalRuntimeWait(0); reloadGoal(); });
  const goalEditor = api && !embeddedSideChat && <ProviderGoalPanel
    api={api} sessionId={sessionId || undefined} goal={providerGoal} skills={harnessSkills}
    compactActivity={!shellOnly && !pendingHarnessRequests && !decisionNotice && !harnessActivityError
      && !harnessActivity?.plan?.some(step => step.status === "blocked")
      && (!harnessActivity?.turnStatus || ["running", "complete"].includes(harnessActivity.turnStatus))
      && subagentState.subagents.every(agent => agent.status === "running" || agent.status === "completed")}
    runningAgents={subagentState.subagents.filter(agent => agent.status === "running").length}
    liveTokenEstimate={liveGoalTokenEstimate}
    tokenBudgetAvailable={runtimeKind === "provider" || selectedHarness?.capabilities?.detailedUsage === true}
    settingsBusy={assistantSettingsBusy} showFullGoal={studioGoalOpen}
    onCreate={createGoalConversation} onClone={cloneGoalToConversation}
    onChange={(goal) => { if (goal.sessionId === activeSessionIdRef.current) setProviderGoal(goal); }}
    onWorkDispatched={async () => { if (sessionId && chatIsOpen()) await selectSession(sessionId, false); }} />;
  const conversationActions = (
        <div className="session-toolbar-actions" role="toolbar" aria-label="Conversation actions">
          {view === "chat" && conversationOpen && transcriptSearchAction}
          {view === "chat" ? <div className="chat-tools-menu" ref={chatToolsRef}>
            <button ref={chatToolsButtonRef} className="icon-button subtle" type="button" aria-label="Chat tools" title="Chat tools" aria-expanded={chatToolsOpen} aria-controls="chat-tools-panel" onClick={() => setChatToolsOpen(open => !open)}><LayoutGrid size={18} aria-hidden="true" /></button>
            {chatToolsOpen && <div className="chat-tools-panel" id="chat-tools-panel" role="group" aria-label="Chat tools" onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); setChatToolsOpen(false); chatToolsButtonRef.current?.focus(); } }}>
              <button className="workbench-menu-item" type="button" aria-pressed={Boolean(sideChatId)} disabled={sideChatBusy || (!sideChatId && (!api || !sessionId))} onClick={() => { void openSideChat(); setChatToolsOpen(false); }}><GitFork size={17} aria-hidden="true" /><span><strong>Side chats</strong><small>{sideChatId ? `Switch between ${sideChats.length} chats` : "Open beside chat"}</small></span></button>
              <button className="workbench-menu-item" type="button" disabled={sideChatBusy || !api || !sessionId} onClick={() => { void openSideChat(true); setChatToolsOpen(false); }}><MessageSquarePlus size={17} aria-hidden="true" /><span><strong>New side chat</strong><small>Keep existing side chats</small></span></button>
              {api && engagement && <button className="workbench-menu-item" type="button" data-guide="terminal-toggle" onClick={() => { addToolTab("terminal"); setChatToolsOpen(false); }}><SquareTerminal size={17} aria-hidden="true" /><span><strong>Terminal</strong><small>Open a new side tab</small></span></button>}
              {api && engagement && ([
                { id: "code", label: "Code editor", icon: Braces },
                { id: "browser", label: "Browser", icon: Globe2 },
                { id: "notes", label: "Notes", icon: NotebookPen },
                { id: "notebook", label: "Notebook", icon: NotebookPen },
              ] as const).map(({ id, label, icon: Icon }) => <button className="workbench-menu-item" type="button" key={id} onClick={() => { addToolTab(id); setChatToolsOpen(false); }}><Icon size={17} aria-hidden="true" /><span><strong>{label}</strong><small>Open a new side tab</small></span></button>)}
              {api && engagement && <button className="workbench-menu-item" type="button" onClick={() => { addToolTab("details"); setChatToolsOpen(false); }}><PanelRight size={17} aria-hidden="true" /><span><strong>Chat details</strong><small>Open a new side tab</small></span></button>}
            </div>}
          </div> : null}

        </div>
  );

  // Transcript rows are memoized: everything they read arrives as props that
  // keep their identity until the value changes.
  const transcriptShared = useShallowStable<TranscriptRowShared>({
    api,
    sessionId,
    assistantSource,
    runtimeConfiguration,
    runnableLanguages: shellOnly ? NO_RUNNABLE_LANGUAGES : assistantRunnableLanguages,
    runtimeKind,
    sending,
    runtimeProfilesLoading,
    subagentControl: Boolean(selectedHarness?.capabilities?.subagentControl),
    checkpointRewind: Boolean(selectedHarness?.capabilities?.checkpointRewind),
    steering: Boolean(selectedHarness?.capabilities?.steering),
    harnessSessionId,
    harnessBusy: Boolean(harnessActivity?.busy),
    harnessControlBusy,
    workspacePath: engagement?.workspacePath,
  });
  const transcriptActions = useStableActions<TranscriptRowActions>({
    setRunCandidate,
    runInTerminal,
    openLinkedFile: ({ path, line }) => {
      if (shellOnly) { setHandoffUrl(`File: ${path}${line ? `:${line}` : ""}`); return; }
      const tabId = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
      updateSearchParams(next => {
        if (appendSideToolTab(next, "code", tabId)) {
          next.set(`panelFile.${tabId}`, path);
          if (line) next.set(`panelLine.${tabId}`, String(line));
        } else setChatError("Close a side tab before opening another file.");
      });
    },
    openLinkedWebPage: (url) => {
      if (shellOnly) { setHandoffUrl(url); return; }
      const tabId = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
      updateSearchParams(next => {
        if (appendSideToolTab(next, "browser", tabId)) next.set(`panelUrl.${tabId}`, url);
        else setChatError("Close a side tab before opening another website.");
      });
    },
    resendEditedMessage,
    setMessageEdit,
    cancelMessageEdit,
    selectSession: (id) => selectSession(id),
    loadHistoricalHarnessActivity,
    stopSubagent,
    rewindCheckpoint,
    openArtifacts,
    setInteractionAnswers,
    decideHarnessInteraction,
    decideInlineApproval,
    alwaysAllowSshHost,
    retryHarnessMessage,
    openResultsDrawer: () => updateSearchParams(next => {next.set("drawer", "results");}),
    toggleBookmark: chatNavigation.toggleBookmark,
    beginMessageEdit,
    copyMessage,
    quoteMessage,
    askForAnswer,
    forkConversation,
  });
  const transcriptApproval = useMemo<TranscriptRowApproval | undefined>(() => pendingResponse
    ? { request: pendingResponse.approval, sshTarget: sshApprovalTarget(pendingResponse.approval), busy: approvalDecisionBusy }
    : undefined, [approvalDecisionBusy, pendingResponse]);
  const pendingInteractionsByTurn = useMemo(() => {
    const byTurn = new Map<string | undefined, HarnessInteraction[]>();
    for (const interaction of harnessInteractions) {
      if (interaction.status !== "pending" || !isPendingRequest(authoritativeState, interaction.id)) continue;
      byTurn.set(interaction.harnessTurnId, [...(byTurn.get(interaction.harnessTurnId) ?? []), interaction]);
    }
    return byTurn;
  }, [authoritativeState, harnessInteractions]);
  const bookmarkedMessageIds = useMemo(
    () => new Set(chatNavigation.bookmarks.filter(item => item.active).map(item => item.message_id)),
    [chatNavigation.bookmarks],
  );
  const openSubagentGroupsRef = useRef(new Set<string>());
  // An edit left open in another chat replaces nothing here.
  const openMessageEdit = messageEdit && messages.some(item => item.id === messageEdit.messageId) ? messageEdit : undefined;
  const renderTranscriptMessage = (message: ConversationMessage) => {
    const editing = messageEdit?.messageId === message.id ? messageEdit : undefined;
    const historicalTurnId = historicalHarnessTurnId(message);
    const interactions = pendingInteractionsByTurn.get(message.harnessTurnId) ?? NO_INTERACTIONS;
    const approvalHere = pendingResponse?.assistantId === message.id && pendingResponseActive ? transcriptApproval : undefined;
    const rowTurnId = typeof message.metadata?.chat_turn_id === "string" ? message.metadata.chat_turn_id
      : message.outcomeTurnId ?? (message.state === "streaming" || message.state === "waiting_approval" ? activeProviderTurnIdRef.current : undefined);
    const taskPlan = message.role === "assistant" ? taskPlans.find(item => item.turn_id === rowTurnId || (message.harnessTurnId && item.harness_turn_id === message.harnessTurnId)) : undefined;
    const planDirective = taskPlan?.directive_id ? planDirectives.find(item => item.id === taskPlan.directive_id) : undefined;
    return <ChatTranscriptRow
      key={message.runtimeId ?? message.id}
      message={message}
      messageNumber={visibleMessages.findIndex(item => item.id === message.id) + 1}
      shared={transcriptShared}
      actions={transcriptActions}
      editing={editing}
      replacedByEdit={editing
        ? messages.filter((item) => item.durable && (item.sequence ?? 0) > (editing.sequence ?? 0)).length
        : 0}
      pendingReplacement={Boolean(openMessageEdit && !editing && message.durable && (message.sequence ?? 0) > (openMessageEdit.sequence ?? 0))}
      replacements={anchoredReplacements.get(message.id) ?? NO_REPLACEMENTS}
      activityItems={activityItemsByAssistantId.get(message.id) ?? NO_ACTIVITY}
      toolCards={toolCardsByAssistantId.get(message.id) ?? NO_TOOL_CARDS}
      taskPlan={taskPlan}
      planDirective={planDirective}
      historicalState={historicalTurnId ? historicalActivityState[historicalTurnId] : undefined}
      historicalError={historicalTurnId ? historicalActivityErrors[historicalTurnId] : undefined}
      subagentResult={subagentResultsByMessage.get(message.id)}
      bookmarked={bookmarkedMessageIds.has(message.id)}
      interactions={interactions}
      answers={interactions.length ? interactionAnswers : NO_ANSWERS}
      waitingLabel={waitingCallback?.assistantId === message.id
        ? waitingCallback.kind === "subagents" || waitingCallback.kind === "reply" ? waitingCallback.summary : "Waiting for command results"
        : undefined}
      harnessProgressDetail={message.state === "streaming" && !message.content ? visibleHarnessProgress?.detail : undefined}
      approval={approvalHere}
    />;
  };
  const panelIdSuffix = embeddedSideChat ? "-side-chat" : "";
  const assistantPanel = (
            <div className="chat-panel">
              {!embeddedSideChat && sessionId && <StorageChatActions key={sessionId} api={api} sessionId={sessionId} />}
              <ChatSearchPanel open={transcriptSearchOpen} onClose={closeTranscriptSearch} key={`search:${sessionId || "new"}`} search={chatNavigation.search} onSelect={(hit) => {
                updateSearchParams(next => {
                  next.set(embeddedSideChat ? "sideChat" : "session", hit.session_id);
                  next.set("message", hit.message_id);
                  if (!embeddedSideChat) next.set("view", view === "browser" ? "browser" : "chat");
                });
              }} />
              {!embeddedSideChat && activeChatSession?.parentSessionId && <div className="chat-action-status">{activeChatSession.isSubagent ? "Subagent conversation · files remain shared." : "Branched conversation · files remain shared."} <button className="button quiet" onClick={() => void selectSession(activeChatSession.parentSessionId!)}>Open parent</button></div>}
              {chatNavigation.error && <div role="alert">{chatNavigation.error}<button className="button quiet" onClick={chatNavigation.reload}>Reload bookmarks</button></div>}
              {assistantSettingsOpen && createPortal(<section ref={assistantSettingsPanelRef} className="chat-settings-popover chat-settings-floating" id={`assistant-settings-popover${panelIdSuffix}`} role="dialog" aria-modal="false" aria-labelledby={`assistant-settings-title${panelIdSuffix}`} tabIndex={-1}>
                <header role="presentation"><strong id={`assistant-settings-title${panelIdSuffix}`}>Assistant settings</strong><button className="icon-button subtle" type="button" aria-label="Close assistant settings" onClick={() => { setAssistantSettingsOpen(false); assistantSettingsButtonRef.current?.focus(); }}><X size={16} aria-hidden="true" /></button></header>
                <div className="chat-context-bar">
                <div className="chat-settings-fields" data-guide="assistant-runtime">
                <label><span>Runtime</span><select aria-label="Chat runtime" value={settingsBackend} disabled={settingsDisabled} onChange={(event) => chooseSettingsRuntime(event.target.value as "provider" | "harness")}><option value="provider">Provider</option><option value="harness">Agent harness</option></select></label>
                {settingsBackend === "provider" ? <label><span>Provider</span><select aria-label="Chat provider" value={settingsProfileId} disabled={settingsDisabled} onChange={(event) => chooseSettingsRuntime("provider", event.target.value)}><option value="" disabled>Select provider</option>{enabledProviders.map((provider) => <option value={provider.id} key={provider.id}>{provider.name} · {provider.state}</option>)}</select></label> : <><label><span>Harness</span><select aria-label="Chat harness" value={settingsProfileId} disabled={settingsDisabled} onChange={(event) => chooseSettingsRuntime("harness", event.target.value)}><option value="" disabled>Select harness</option>{harnesses.map((harness) => <option value={harness.id} key={harness.id}>{harness.name}</option>)}</select></label></>}
                {settingsBackend === "provider" ? <>
                  {(settingsProvider?.models.length ?? 0) + unlistedProviderModels.length > 8
                    ? <div className="chat-model-field" title={settingsProvider?.message}><span>Model</span><SearchableModelPicker key={settingsProvider?.id} options={providerPickerOptions} value={settingsModel} providerName={settingsProvider?.name ?? "provider"} busy={modelDiscoveryInProgress} disabled={settingsDisabled || modelDiscoveryInProgress} onSelect={chooseSettingsModel} />{selectedModelSummary && <small>{selectedModelSummary}</small>}</div>
                    : <label title={settingsProvider?.message}><span>Model</span><select aria-label="Chat model" aria-busy={modelDiscoveryInProgress} value={settingsModel} disabled={settingsDisabled || modelDiscoveryInProgress || !providerPickerOptions.length} onChange={(event) => chooseSettingsModel(event.target.value)}><option value="">{modelPlaceholder}</option>{selectedModelIsUnavailable && !unlistedProviderModels.includes(settingsModel) && <option value={settingsModel}>{settingsModel} · saved model</option>}{unlistedProviderModels.length > 0
                      ? <><optgroup label="Allowed models">{settingsProvider?.models.map((item) => <option value={item} key={item}>{modelOptionLabel(item, settingsProvider?.modelDescriptors)}</option>)}</optgroup><optgroup label={`More ${settingsProvider?.name ?? "provider"} models · adds to allowed`}>{unlistedProviderModels.map((item) => <option value={item} key={item}>{modelOptionLabel(item, settingsProvider?.modelDescriptors)}</option>)}</optgroup></>
                      : settingsProvider?.models.map((item) => <option value={item} key={item}>{modelOptionLabel(item, settingsProvider?.modelDescriptors)}</option>)}</select>{selectedModelSummary && <small>{selectedModelSummary}</small>}</label>}
                </> : <label><span>Model</span><select aria-label="Chat harness model" value={settingsModel} disabled={settingsDisabled || !settingsHarnessModels.length} onChange={(event) => chooseSettingsModel(event.target.value)}><option value="">{settingsHarnessModels.length ? "Select model" : "Run a harness check to discover models"}</option>{settingsHarnessModels.map((item) => <option value={item} key={item}>{item}</option>)}</select></label>}
                {!shellOnly && <>{settingsBackend === "provider" && <label><span>Effort</span><select aria-label="Reasoning effort" value={settingsReasoningEffort} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({reasoningEffort: (event.target.value || null) as ReasoningEffort | null})}><option value="">Model default</option>{REASONING_EFFORTS.map((item) => <option value={item} key={item}>{item === "none" ? "None · answer only" : item}</option>)}</select></label>}{settingsBackend === "harness" && (settingsHarnessEfforts.length > 0 || settingsHarnessEffort) && <label><span>Effort</span><select aria-label="Harness reasoning effort" value={settingsHarnessEffort} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({harnessReasoningEffort: event.target.value || null})}><option value="">Harness default</option>{settingsHarnessEffort && !settingsHarnessEfforts.some((item) => item.id === settingsHarnessEffort) && <option value={settingsHarnessEffort}>{settingsHarnessEffort} · saved</option>}{settingsHarnessEfforts.map((item) => <option title={item.description || undefined} value={item.id} key={item.id}>{item.label}</option>)}</select></label>}
                {settingsBackend === "harness" && (settingsHarnessTiers.length > 0 || settingsHarnessSpeed) && <label><span>Speed</span><select aria-label="Harness speed" value={settingsHarnessSpeed} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({harnessServiceTier: event.target.value || null})}><option value="">Harness default</option>{settingsHarnessSpeed && !settingsHarnessTiers.some((item) => item.id === settingsHarnessSpeed) && <option value={settingsHarnessSpeed}>{settingsHarnessSpeed} · saved</option>}{settingsHarnessTiers.map((item) => <option title={item.description || undefined} value={item.id} key={item.id}>{item.label}</option>)}</select></label>}
                {settingsBackend === "harness" && settingsHarness?.kind === "codex_app_server" && (settingsCyberPrograms?.length || settingsCyberAccess !== "automatic") ? <label><span>Cyber access</span><select aria-label="Codex cyber access" value={settingsCyberAccess} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({harnessCyberAccessProgram: event.target.value as ChatAssistantConfig["harnessCyberAccessProgram"]})}><option value="automatic">Codex automatic</option>{settingsCyberAccess !== "automatic" && !settingsCyberPrograms?.includes(settingsCyberAccess) && <option value={settingsCyberAccess}>{settingsCyberAccess} · saved</option>}{settingsCyberPrograms?.map((program) => <option value={program} key={program}>{program === "standard" ? "Standard" : program === "daybreakBlue" ? "Daybreak Blue" : "Daybreak Red"}</option>)}</select><small>Available choices come from this Codex account and model.</small></label> : null}
                {settingsBackend === "harness" && settingsHarness?.kind === "codex_app_server" && settingsHarnessModel && !settingsCyberPrograms?.length && settingsCyberAccess === "automatic" && <small role="status">This Codex runtime did not advertise a cyber access choice for this model and account.</small>}
                {settingsBackend === "harness" && Boolean(settingsHarness?.capabilities?.modes.length) && <label><span>Mode</span><select aria-label="Chat harness mode" value={settingsHarnessMode} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({harnessMode: event.target.value || null})}><option value="">Harness default</option>{settingsHarness?.capabilities?.modes.map((item) => <option value={item} key={item}>{item === "plan" || item === "planning" ? "Plan only" : item.replaceAll("_", " ")}</option>)}</select></label>}
                {activeChatSession && !activeChatSession.isSubagent && providerGoal && providerGoal.status !== "completed" && providerGoal.status !== "cancelled" && (() => { const pinnedBy = activeChatSession.runtimePin; const pinned = runtimePinShown ?? Boolean(pinnedBy); return <label className="chat-knowledge-toggle" data-guide="keep-goal-on-model"><input type="checkbox" role="switch" aria-label="Keep this goal on this model" checked={pinned} disabled={runtimePinBusy || !api} onChange={(event) => void setRuntimePin(activeChatSession, event.target.checked)} /><span><strong>Keep this goal on this model</strong><small>{pinned ? `Pinned${pinnedBy === "butler" ? " by Butler" : pinnedBy ? " by you" : ""}. Butler's quota moves, routing and failover won't change its model or effort.` : "Butler may move it between its stage's models by quota and credits."}</small></span></label>; })()}
                <label className="chat-knowledge-toggle" data-guide="plan-before-acting"><input type="checkbox" checked={settingsPlanning} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({planningEnabled: event.target.checked})} /><span><strong>Ask for a plan first</strong><small>Ask this agent to share a plan with Core and pass it to subagents. Tools remain available while it plans; the plan does not pause work.</small></span></label>
                </>}
                </div>
                {planDirectives.filter(item => item.status === "pending").map(item => <p className="provider-dialog-note" role="status" key={item.id}>Butler requested a plan for {item.target_kind} {item.target_id}: {item.reason}</p>)}
                {!shellOnly && <>{settingsBackend === "harness" && <details className="chat-advanced-session"><summary>Resume existing session</summary><label><span>Filter by name</span><input type="search" aria-label="Filter resumable sessions by name" value={externalSessionQuery} placeholder="Search Codex or Grok sessions" onChange={(event) => setExternalSessionQuery(event.target.value)} /></label><label><span>Session</span><select aria-label="Chat harness session" value={settingsHarnessSession} disabled={settingsDisabled || Boolean(sessionId || requestedSessionId) || externalSessionsLoading} onChange={(event) => stageAssistantSettings({harnessSessionId: event.target.value})}><option value="">New session</option>{harnessSessions.filter((item) => (item.harnessProfileId === settingsProfileId || item.id === settingsHarnessSession) && (item.id === settingsHarnessSession || item.displayName.toLocaleLowerCase().includes(externalSessionQuery.trim().toLocaleLowerCase()))).map((item) => <option value={item.id} key={item.id}>{item.displayName} · {item.model}{item.reasoningEffort ? ` · ${item.reasoningEffort}` : ""}{item.serviceTier ? ` · ${item.serviceTier}` : ""} · {item.status} · {new Date(item.lastActivityAt).toLocaleString()}</option>)}{externalHarnessSessions.filter((item) => !item.internalSessionId && item.displayName.toLocaleLowerCase().includes(externalSessionQuery.trim().toLocaleLowerCase())).map((item) => <option value={`external:${item.externalSessionId}`} key={`external:${item.externalSessionId}`}>{item.displayName}{item.model ? ` · ${item.model}` : ""}{item.updatedAt ? ` · ${new Date(item.updatedAt).toLocaleString()}` : ""}</option>)}</select></label>{externalSessionsLoading && <p className="provider-dialog-note" role="status">Loading resumable sessions…</p>}{externalSessionsError && <p className="provider-dialog-note error" role="alert">{externalSessionsError}</p>}</details>}
                {sessionId && <p className="provider-dialog-note">{composerBusy ? "The current response keeps its settings." : "Saved settings apply to future turns."}</p>}
                <div className="chat-settings-capabilities">
                {settingsBackend === "harness" && settingsHarness?.capabilities?.skillInvocation && !settingsHarness.nativeCapabilities.skills && <div className="chat-knowledge-toggle" role="status"><ShieldCheck size={15} /><span>Skills unavailable<small>Enable installed skills for this harness in Settings.</small></span></div>}
                {settingsBackend === "harness" && settingsHarness && !settingsHarness.capabilities?.skillInvocation && <div className="chat-knowledge-toggle" role="status"><ShieldCheck size={15} /><span>Skills unavailable<small>This harness did not advertise structured skill invocation.</small></span></div>}
                {settingsBackend === "harness" && settingsHarness?.capabilities?.skillInvocation && settingsHarness.nativeCapabilities.skills && <div className="chat-knowledge-toggle" role="status"><span><strong>Skills</strong><small>{harnessSkillError ?? (harnessSkillsLoading ? "Discovering project and installed skills…" : harnessSkills.length ? "Type $ in the composer to invoke a skill for one turn." : "No project or installed skills were discovered.")}</small></span></div>}
                {settingsBackend === "provider" && <div className="chat-knowledge-toggle" role="status"><span><strong>Skills</strong><small>{harnessSkillError ?? (harnessSkillsLoading ? "Discovering project skills…" : harnessSkills.length ? "Type $ in the composer to select a skill. Running goals keep its immutable snapshot." : "No project skills were discovered.")}</small></span></div>}
                {<div className="chat-harness-mcp" data-guide="lifecycle-hooks"><span>Lifecycle hooks</span>{nativeHookError ? <><small role="alert">{nativeHookError}</small><ShowMeHow guide="lifecycle-hooks" step={1} label="Fix with guide" /></> : nativeHooks.length ? nativeHooks.map(hook => <label className="chat-knowledge-toggle" key={hook.id}><input type="checkbox" checked={settingsHookIds.includes(hook.id)} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({hookIds: event.target.checked ? [...settingsHookIds, hook.id] : settingsHookIds.filter(id => id !== hook.id)})} /><span>{hook.manifest.name}<small>{hook.manifest.description || hook.id} · {hook.manifest.events.length} events · {hook.manifest.failurePolicy} on failure</small></span></label>) : <><small>No project hooks found in .agents/hooks.</small><ShowMeHow guide="lifecycle-hooks" /></>}</div>}
                <div className="chat-knowledge-toggle" role="status" data-guide="knowledge-status"><ShieldCheck size={15} aria-hidden="true" /><span>Knowledge<small>{knowledgeItemCount ? runtimePermitsKnowledge ? `${knowledgeItemCount} source${knowledgeItemCount === 1 ? "" : "s"} available automatically` : `${settingsBackend === "provider" ? "Profile" : "Harness"} is text-only` : "No sources loaded"}</small></span></div>
                {<HarnessSubagentSettings
                  providers={enabledProviders}
                  harnesses={harnesses}
                  harnessName={settingsBackend === "harness" ? settingsHarness?.name ?? "The assistant" : settingsProvider?.name ?? "The assistant"}
                  choice={settingsSubagents}
                  disabled={settingsDisabled}
                  onChange={choice => stageAssistantSettings({
                    allowSubagents: choice.enabled,
                    maxActiveSubagents: choice.limit ?? null,
                    subagentProviderId: choice.providerId || null,
                    subagentHarnessProfileId: choice.harnessId || null,
                    subagentModel: choice.model || null,
                    subagentReasoningEffort: choice.reasoningEffort ?? null,
                  })}
                />}

                {(!activeChatSession || (!activeChatSession.isSubagent && !activeChatSession.isSideChat && !activeChatSession.archivedAt)) && <label className="chat-knowledge-toggle" data-guide="agent-messaging"><input type="checkbox" checked={settingsAgentMessaging} disabled={settingsDisabled} onChange={(event) => stageAssistantSettings({allowAgentMessaging: event.target.checked})} /><span><strong>Agent messaging</strong><small>{settingsBackend === "provider" && providerModelVerification(settingsProvider, settingsModel)?.status !== "verified" ? "Available when this model is verified for tools. Text chat still works." : settingsBackend === "harness" && settingsHarness?.capabilities?.mcp === false ? "This harness does not advertise messaging tools. Text chat still works." : "Coordinate with main agents in this project. Messages appear in both conversations."}</small></span></label>}
                {settingsBackend === "provider" ? <><div className="chat-knowledge-toggle" role="status" title={commandRuntimeUnavailableReason}><ShieldCheck size={15} /><span>Command runtime<small>{canUseTools ? "run_command and process_io ready" : commandRuntimeUnavailableReason}</small></span></div><McpServerChoices api={api} projectId={engagement?.id} servers={mcpServers} selectedIds={settingsMcpIds} excludedIds={settingsExcludedMcpIds} contextMode={settingsMcpMode} onContextModeChange={mode => stageAssistantSettings({mcpContextMode: mode})} disabled={settingsDisabled} onExclude={id => stageAssistantSettings({excludedMcpServerIds: [...new Set([...settingsExcludedMcpIds, id])]})} onChange={updateSettingsMcp} /></> : <div className="chat-harness-mcp" data-guide="mcp-turn"><span>MCP servers</span>{mcpServers.length ? mcpServers.map((server) => <label className="chat-knowledge-toggle" key={server.id}><input type="checkbox" checked={settingsMcpIds.includes(server.id)} disabled={settingsDisabled} onChange={(event) => updateSettingsMcp(event.target.checked ? [...settingsMcpIds, server.id] : settingsMcpIds.filter(id => id !== server.id))} /><span>{server.name}<small>{server.tools.length} tools · {server.defaultApproval.replace("_", " ")}</small></span></label>) : <small>No enabled MCP profiles</small>}</div>}
                </div>
                <AssistantSetupLinks items={[
                  { entry: settingCatalogEntry(settingsBackend === "provider" ? "settings.providers" : "settings.harnesses"), icon: settingsBackend === "provider" ? Settings2 : Bot, label: settingsBackend === "provider" ? "Model providers" : "Assistant harnesses", detail: settingsBackend === "provider" ? `${enabledProviders.length} enabled` : `${harnesses.filter((item) => item.enabled).length} enabled` },
                  { entry: settingCatalogEntry("settings.mcp"), icon: Boxes, label: "MCP tools", detail: mcpServers.length ? `${mcpServers.length} available` : "None configured" },
                  { entry: settingCatalogEntry("settings.automation-runtime"), icon: SquareTerminal, label: "Command runtime", detail: canUseTools ? "Ready" : "Needs attention" },
                  { entry: settingCatalogEntry("settings.follow-up"), icon: Sparkles, label: "Tool follow-up", detail: "Notes and next steps" },
                ]} onOpen={(entry) => {
                  setAssistantSettingsOpen(false);
                  openSetting?.(entry, assistantSettingsButtonRef.current);
                }} />
                </>}
                </div>
              <div className="chat-settings-actions">
                  <div className="chat-settings-feedback">
                    <div role="status">{assistantSettingsStatus}</div>
                    {assistantSettingsError && <div className="provider-dialog-note error" role="alert">{assistantSettingsError}</div>}
                  </div>
                  <div className="chat-settings-buttons">
                    {settingsChanges && <button className="button quiet" type="button" disabled={assistantSettingsBusy} onClick={() => {
                      setAssistantSettingsDraft(undefined);
                      setAssistantSettingsStatus("");
                      setAssistantSettingsError(undefined);
                    }}>Discard changes</button>}
                    <button className="button primary" type="button" disabled={settingsDisabled || !api || !settingsChanges || !settingsProfileId || !settingsModel} data-guide="save-assistant-settings" onClick={() => void saveAssistantSettings()}>
                      {assistantSettingsBusy && <LoaderCircle size={16} className="spin" aria-hidden="true" />}
                      {assistantSettingsBusy ? "Saving…" : "Save changes"}
                    </button>
                  </div>
                </div>
              </section>, document.body)}
              <div className="chat-thread" key={sessionId || "new-conversation"}>
                  {(loadingHistory || transcriptRuntimeWait > 0) && messages.length > 0 && <div className="chat-thinking chat-syncing" role="status"><LoaderCircle className="spin" size={14} /> Showing saved messages · syncing…</div>}
                  <div
                    ref={chatViewportRef}
                    className="chat-scroll"
                    aria-live="polite"
                    onScroll={(event) => {
                      const viewport = event.currentTarget;
                      if (!viewport.clientHeight || mobileListOpen) return;
                      if (chatScrollJumpRef.current === "turn") alignCurrentTurn();
                      const geometry = {scrollTop: viewport.scrollTop, scrollHeight: viewport.scrollHeight, clientHeight: viewport.clientHeight};
                      const jump = chatScrollJumpRef.current;
                      const distanceFromBottom = geometry.scrollHeight - geometry.scrollTop - geometry.clientHeight;
                      const atBottom = jump === "turn" || jump === "reading" ? false : jump === "bottom" ? true
                        : followsChatBottom(chatScrollGeometryRef.current, geometry, chatFollowBottomRef.current);
                      if (jump === "bottom" && distanceFromBottom <= 2) {
                        chatScrollJumpRef.current = null;
                      }
                      chatScrollGeometryRef.current = geometry;
                      chatReadingPositionRef.current = {sessionId, scrollTop: viewport.scrollTop, followBottom: atBottom};
                      chatFollowBottomRef.current = atBottom;
                      setHasNewerMessages(!atBottom);
                      setHasOlderMessages(geometry.scrollTop > 24);
                    }}
                    onWheel={event => {if (event.deltaY < 0) {chatScrollJumpRef.current = "reading"; chatFollowBottomRef.current = false;} else if (chatScrollJumpRef.current) chatScrollJumpRef.current = null; chatTurnJumpMessageIdRef.current = undefined;}}
                    onTouchStart={event => {if (chatScrollJumpRef.current === "turn" || chatScrollJumpRef.current === "bottom") chatScrollJumpRef.current = null; chatTurnJumpMessageIdRef.current = undefined; chatTouchYRef.current = event.touches[0]?.clientY;}}
                    onTouchMove={event => {const y = event.touches[0]?.clientY; if (y !== undefined && chatTouchYRef.current !== undefined) {if (y > chatTouchYRef.current) {chatScrollJumpRef.current = "reading"; chatFollowBottomRef.current = false;} else if (y < chatTouchYRef.current && chatScrollJumpRef.current === "reading") chatScrollJumpRef.current = null;} chatTouchYRef.current = y;}}
                    onKeyDown={event => {if (["ArrowUp", "PageUp", "Home"].includes(event.key)) {chatScrollJumpRef.current = "reading"; chatFollowBottomRef.current = false;} else if (["ArrowDown", "PageDown", "End"].includes(event.key)) chatScrollJumpRef.current = null; chatTurnJumpMessageIdRef.current = undefined;}}
                    onPointerDown={event => {if (event.target === event.currentTarget) {chatScrollJumpRef.current = "reading"; chatTurnJumpMessageIdRef.current = undefined; chatFollowBottomRef.current = false;}}}
                  >
                {messages.length > 0 && hasOlderMessages && <button className="chat-scroll-jump chat-scroll-to-top" type="button" aria-label="Scroll to start of current turn" title="Scroll to start of current turn" onClick={() => {
                  const turnIndex = currentAgentTurnIndex(visibleMessages);
                  if (turnIndex < 0) return;
                  const turnMessageId = visibleMessages[turnIndex].id;
                  const turnItemIndex = transcriptItemIndexByMessageId.get(turnMessageId) ?? turnIndex;
                  chatScrollJumpRef.current = "turn";
                  chatTurnJumpMessageIdRef.current = turnMessageId;
                  chatFollowBottomRef.current = false;
                  setHasNewerMessages(true);
                  const scrollToTurn = () => {
                    chatFollowBottomRef.current = false;
                    return alignCurrentTurn();
                  };
                  requestAnimationFrame(() => {
                    if (scrollToTurn()) return;
                    transcriptVirtualizer.scrollToIndex(turnItemIndex + virtualMessageOffset, {align: "start"});
                    requestAnimationFrame(scrollToTurn);
                  });
                }}><ChevronDown size={16} aria-hidden="true" /><span className="chat-scroll-jump-label">Start of turn</span></button>}
                {planDirectives.filter(item => item.status === "pending").map(item => <div className="chat-task-plan" role="status" key={item.id}><strong>Butler requested a plan</strong><p>{item.reason}</p><small>Applies on the next turn for this {item.target_kind}; tools stay available.</small></div>)}
                {taskPlans.slice(0, 1).filter(item => item.phase === "blocked").map(item => <div className="chat-task-plan" role="alert" key={item.id}><strong>Previous plan attempt blocked</strong><p>{item.reason ?? "This earlier turn could not finish planning."}</p></div>)}
                {activeImagePreview ? <div className="chat-image-preview" data-testid="chat-image-preview" role="button" tabIndex={0} aria-label="Conversation image preview. Activate to read, copy, or edit the text." style={{width: activeImagePreview.width, minHeight: activeImagePreview.height}} onClick={revealImageText} onKeyDown={(event) => {if (event.key === "Enter" || event.key === " ") {event.preventDefault(); revealImageText();}}}>
                  {activeImagePreview.tiles.map((tile, index) => <img key={tile.url} src={tile.url} alt="" aria-hidden="true" width={activeImagePreview.width} height={tile.height} loading={index < 2 ? "eager" : "lazy"} decoding="async" />)}
                </div> : (loadingHistory || transcriptRuntimeWait > 0) && !messages.length ? <div className="chat-thinking"><LoaderCircle className="spin" size={14} /> Loading conversation…</div> : messages.length ? <div className="chat-virtual-list" style={{height: transcriptVirtualizer.getTotalSize(), position: "relative"}}>{transcriptVirtualizer.getVirtualItems().map((virtualItem) => {
                  const itemStyle: CSSProperties = {position: "absolute", top: 0, left: 0, width: "100%", transform: `translateY(${virtualItem.start}px)`};
                  if (showHistoryHeader && virtualItem.index === 0) return <div key={virtualItem.key} data-index={virtualItem.index} ref={transcriptVirtualizer.measureElement} style={itemStyle}>
                    {hasOlderHistory && (!embeddedSideChat || showInheritedHistory) && <div className="chat-older-history">
                      <button className="button quiet" type="button" disabled={olderHistoryLoading} onClick={() => void loadOlderHistory()}>
                        {olderHistoryLoading ? "Loading earlier messages…" : "Load earlier messages"}
                      </button>
                      {olderHistoryError && <DiagnosticErrorNotice error={olderHistoryError} fallback="Earlier messages could not be loaded. Retry." compact />}
                    </div>}
                    {leadingReplacements.map((group) => <ReplacedMessages group={group} key={group.id} />)}
                  </div>;
                  const item = transcriptItems[virtualItem.index - virtualMessageOffset];
                  if (!item) return null;
                  return <div className="chat-virtual-item" key={virtualItem.key} data-index={virtualItem.index} ref={transcriptVirtualizer.measureElement} style={itemStyle}>
                    {item.kind === "message" ? renderTranscriptMessage(item.message) : <ChatSubagentTranscriptGroup
                      groupKey={item.key}
                      messages={item.messages}
                      results={subagentResultsByMessage}
                      selectedMessageId={searchParams.get("message")}
                      initiallyOpen={openSubagentGroupsRef.current.has(`${sessionId}:${item.key}`)}
                      onOpenChange={open => {
                        const key = `${sessionId}:${item.key}`;
                        if (open) openSubagentGroupsRef.current.add(key);
                        else openSubagentGroupsRef.current.delete(key);
                      }}
                      renderMessage={renderTranscriptMessage}
                    />}
                  </div>;
                })}</div> : <div className="empty-state compact"><MessageSquare size={23} /><strong>Start an analyst conversation</strong><p>Ask a question or bring something you want to work on.</p><div className="assistant-starters">{["Ask about this project", "Review a document"].map((label) => <button className="button quiet" type="button" disabled={!runtimeReady} key={label} onClick={() => { updateComposerDraft(label === "Review a document" ? "Please review the document I attach. " : "Help me understand this project. "); composerRef.current?.focus(); }}>{label}</button>)}{imageInputEnabled && <button className="button quiet" type="button" onClick={() => imageInputRef.current?.click()}>Attach images</button>}</div></div>}
                    {pendingSubagentApproval && <ChatSubagentAttention
                      subagents={subagentState.subagents}
                      onReview={() => updateSearchParams(next => next.set("drawer", "subagents"))}
                    />}
                    {messages.length > 0 && hasNewerMessages && <button className="chat-scroll-jump chat-scroll-to-bottom" type="button" aria-label="Scroll to latest message" title="Scroll to latest message" onClick={() => {
                      chatScrollJumpRef.current = "bottom";
                      chatTurnJumpMessageIdRef.current = undefined;
                      chatFollowBottomRef.current = true;
                      setHasNewerMessages(false);
                      requestAnimationFrame(() => {
                        transcriptVirtualizer.scrollToEnd();
                        if (chatViewportRef.current) chatViewportRef.current.scrollTop = chatViewportRef.current.scrollHeight;
                      });
                    }}>
                      <ChevronDown size={16} aria-hidden="true" />
                      <span className="chat-scroll-jump-label">Latest</span>
                    </button>}
                  </div>
              </div>
              {decisionNotice && <ResolvedApprovalNotice status={decisionNotice.status}
                busy={reloadingConversation || harnessControlBusy}
                canStop={runtimeKind !== "harness" || selectedHarness?.capabilities?.interruption !== false}
                onCheck={() => void reloadActiveConversation()}
                onStop={() => { if (harnessControlBusy) return; setHarnessControlBusy(true); void stopCurrentResponse().then(stopped => { if (stopped && chatIsOpen()) setResolvedApproval(undefined); }).finally(() => setHarnessControlBusy(false)); }} />}
              <div className="chat-operator-updates">
              {stateSyncError && <div className="chat-recovery-notice" role="status"><p>{stateSyncError}</p><button className="icon-button subtle" type="button" aria-label="Retry response status" title="Retry response status" onClick={refreshSessionState}><RefreshCw size={16} aria-hidden="true" /></button></div>}
              {hookExecutions.length > 0 && <HookOutcomes executions={hookExecutions} nameOf={hookId => nativeHooks.find(hook => hook.id === hookId)?.manifest.name ?? hookId} open={Boolean(interruptedRecovery)} />}
              {waitingCallback && ((waitingCallback.kind !== "subagents" && waitingCallback.kind !== "reply")
                || !messages.some(message => message.id === waitingCallback.assistantId && message.content.trim()))
                && <CallbackWaitingStatus summary={waitingCallback.summary} resultsUrl={waitingCallback.resultsUrl} kind={waitingCallback.kind} />}
              {interruptedRecovery && <div className="chat-action-status" role="status">
                <span>{interruptedRecovery.turn.recoverable
                  ? "Core is recovering this response automatically. Recorded receipts will be adopted; uncertain effects will not be replayed."
                  : "This interrupted response will not resume automatically. Stop it to continue the conversation."}</span>
              </div>}
              {pendingResponse && pendingResponse.request.backend !== "harness" && <div className="chat-inline-approval-actions"><button className="button secondary" type="button" disabled={approvalDecisionBusy} onClick={() => void decideInlineApproval("edit")}>Edit pending request</button></div>}
              {chatReconnecting && <p role="status" className="chat-recovery-notice">Connection lost. Reconnecting to the existing turn…</p>}
              {draftStorageNotice && <p role="status" className="chat-recovery-notice">{draftStorageNotice}</p>}
              {showChatError && (failedProviderRecovery
                ? // The turn is resumable and needs nothing decided: its tool
                  // results, reasoning and partial state are all preserved and
                  // only the prose is missing. That is not an error to alarm
                  // an operator with, and the conversation stays usable.
                  <div className="chat-recovery-notice unfinished" role="status"><p><strong>The model stopped without finishing this reply.</strong> Everything it did is saved — only the written answer is missing.</p><button className="button quiet" type="button" disabled={runtimeProfilesLoading || sending} onClick={() => void retryProviderFinalAnswer()}>Finish the answer</button></div>
                : <div className="chat-recovery-notice"><DiagnosticErrorNotice error={chatError} fallback="The chat operation could not be completed." compact />{allowAgentMessaging && /agent messaging/i.test(chatError instanceof Error ? chatError.message : typeof chatError === "string" ? chatError : "") && <button className="button quiet" type="button" disabled={assistantSettingsBusy} onClick={() => { stageAssistantSettings({allowAgentMessaging: false}); setAssistantSettingsOpen(true); }}>Turn off agent messaging</button>}{sessionId && <button className="button quiet" type="button" disabled={reloadingConversation} onClick={() => void reloadActiveConversation()}>{reloadingConversation ? "Reloading…" : "Reload conversation"}</button>}</div>)}
              {activeChatHold && <div className="chat-archived-notice chat-hold-notice" role="status"><Pause size={14} aria-hidden="true" /><span>This chat is on hold · {activeChatHold.reason}. Its goal, subagents and follow-ups wait; other chats keep running. Your draft is kept.</span><button className="button quiet" type="button" disabled={Boolean(prioritySessionId)} onClick={() => { const current = sessions.find((item) => item.id === sessionId); if (current) void setConversationHold(current, false); }}>Release</button></div>}
              {activeArchivedSession && <div className="chat-archived-notice" role="status"><Archive size={14} aria-hidden="true" /><span>This conversation is archived. Sending a message moves it back to your conversations.</span><button className="button quiet" type="button" disabled={Boolean(archivingSessionId)} onClick={() => void setConversationArchived(activeArchivedSession, false)}>Unarchive</button></div>}
              {messageActionStatus && <div className="chat-action-status" role="status" aria-live="polite"><Check size={13} aria-hidden="true" /> {messageActionStatus}</div>}
              {resourceStatus.harnesses.state === "failed" && <div className="chat-recovery-notice" role="alert"><p>Agent harnesses could not be refreshed. Your conversation and draft are safe.</p><button className="icon-button subtle" type="button" aria-label="Retry agent harnesses" title="Retry agent harnesses" onClick={() => void refreshHarnesses().catch(() => { /* diagnostic-expected: refreshHarnesses logs and exposes the retryable failure. */ })}><RefreshCw size={16} aria-hidden="true" /></button></div>}
              {runtimeKind === "harness" && harnessActivityError && <div className="chat-recovery-notice" role="status"><span>Harness status could not be loaded. Saved messages remain available.</span><button className="button quiet" type="button" onClick={() => void reloadActiveConversation()}>Retry status</button></div>}
              {queuedFollowUps.length > 0 && <section className="chat-follow-up-queue"><strong>Old browser queue</strong><p>Import these messages into Core, paused for review. Uncertain sending entries need review.</p>{queuedFollowUps.map(item => <div key={item.id}><p>{item.text}</p><button type="button" onClick={() => void (async () => { if (await submit(undefined, item, {paused: true, key: `legacy-${item.id}`, uncertain: item.status !== "queued"})) { setQueuedFollowUps(current => current.filter(row => row.id !== item.id)); } })()}>Import paused</button><button type="button" onClick={() => setQueuedFollowUps(current => current.filter(row => row.id !== item.id))}>Discard</button></div>)}</section>}
              </div>
              <form className="chat-composer" data-quiet-attention={composerBusy || pendingHarnessRequests > 0 || Boolean(chatError) || Boolean(harnessActivityError) || Boolean(stateSyncError) || Boolean(decisionNotice) || Boolean(pendingResponse) || queuedFollowUps.length > 0 || waitingQueueItems(coreQueue.queue?.items).length > 0 || Boolean(coreQueue.error) || studioGoalOpen || assistantSettingsOpen || projectSnapshot === "floating" || !runtimeReady ? "true" : undefined} onSubmit={(event) => void submit(event)} onDragOver={(event) => { if ([...event.dataTransfer.items].some((item) => item.kind === "file" && item.type.startsWith("image/"))) event.preventDefault(); }} onDrop={dropComposerImages}>
              <QuietLensHorizontalContour className="chat-composer-lens" />
              <div className="chat-composer-context" role="region" aria-label="Composer context and activity" tabIndex={0}>
              {!shellOnly && goalEditor && <>{providerGoalLoading && <p className="provider-dialog-note" role="status">Loading goal…</p>}{providerGoalError && <div className="provider-dialog-note error" role="alert">{providerGoalError} <button className="button quiet" type="button" onClick={reloadGoal}>Retry goal</button></div>}{!goalLoading && !providerGoalError && <div id="chat-studio-goal-editor" className="chat-studio-goal-editor">{goalEditor}</div>}</>}
              {sessionId && !pendingSubagentApproval && <ChatSubagentRail
                subagents={subagentState.subagents}
                open={sessionInspectorOpen && drawerTab === "subagents"}
                onToggle={() => updateSearchParams(next => {
                  if (sessionInspectorOpen && drawerTab === "subagents") next.delete("drawer");
                  else next.set("drawer", "subagents");
                })}
              />}
              {showHarnessStatusRail && harnessActivity && <HarnessStatusRail activity={harnessActivity} pendingRequests={pendingHarnessRequests} authoritativeStatus={authoritativeState?.detail} />}
                {assistantDrafts.length > 0 && <section className="chat-context-pack" aria-label="Selected context pack">
                  <header><div><strong>Context pack</strong><small>{assistantDrafts.length} selection{assistantDrafts.length === 1 ? "" : "s"} · {assistantDrafts.reduce((total, item) => total + item.text.length, 0).toLocaleString()} characters</small></div><button className="button quiet" type="button" onClick={clearAssistantDrafts}>Clear all</button></header>
                  <div role="list">{assistantDrafts.map((item, index) => {
                    const expanded = expandedContextIndex === index;
                    return <div className="chat-context-attachment" role="listitem" key={`${item.source.kind}:${item.source.id ?? item.source.label}:${index}`}>
                      <div className="chat-context-attachment-summary"><strong>{item.source.label}</strong><small>{item.source.kind.replaceAll("_", " ")} · {item.text.length.toLocaleString()} characters{item.truncated ? " · truncated" : ""}</small></div>
                      <div className="chat-context-attachment-actions"><button className="icon-button subtle" type="button" aria-label={expanded ? `Collapse ${item.source.label}` : `Expand ${item.source.label}`} aria-expanded={expanded} onClick={() => setExpandedContextIndex(expanded ? undefined : index)}><ChevronDown size={14} /></button><button className="icon-button subtle" type="button" aria-label={`Remove ${item.source.label} from context`} onClick={() => removeAssistantDraft(index)}><X size={14} /></button></div>
                      {expanded && <p>{item.text}</p>}
                    </div>;
                  })}</div>
                  {assistantDraftNotice && <div className="chat-context-pack-notice" role="status"><span>{assistantDraftNotice}</span><button className="icon-button subtle" type="button" aria-label="Dismiss context notice" onClick={clearAssistantDraftNotice}><X size={13} /></button></div>}
                </section>}
                {uploadingImage && <p className="chat-image-uploading" role="status"><LoaderCircle className="spin" size={15} aria-hidden="true" />Adding image…</p>}
                {pendingImages.length > 0 && <div className="chat-image-attachments" role="list" aria-label="Image attachments">{pendingImages.map((image, index) => <div role="listitem" key={`${image.block.artifactId}-${index}`}>{image.previewUrl || !api ? <img src={image.previewUrl} alt={image.filename} /> : <AuthenticatedChatImage api={api} block={image.block} />}<button className="icon-button subtle" type="button" aria-label={`Remove ${image.filename}`} onClick={() => removePendingImage(index)}><X size={14} /></button></div>)}</div>}
              </div>
                {sessionId && <ChatQueuePanel key={sessionId} queue={coreQueue} onRefreshConversation={() => void reloadActiveConversation()} onSendNow={(item) => void sendQueuedNow(item)} interrupts={canStopAndSend} />}
                <label className="sr-only" htmlFor={`analyst-message${panelIdSuffix}`}>Message the analyst assistant</label>
                <div className="chat-composer-input" role="combobox" aria-label="Skill suggestions" aria-autocomplete="list" aria-expanded={Boolean(skillToken)} aria-controls={skillToken ? "harness-skill-menu" : undefined} aria-activedescendant={skillToken && matchingHarnessSkills.length ? `harness-skill-option-${skillMenuIndex}` : undefined}>
                  <textarea ref={composerRef} id={`analyst-message${panelIdSuffix}`} data-guide="composer" data-selection-actions-disabled="true" value={draft} disabled={!engagement || !runtimeReady || requestedSessionPending || (loadingHistory && !sessionReadReady)} placeholder={!engagement ? "Create or select a project to chat…" : runtimeProfilesLoading ? "Loading assistant runtime…" : canSteerCurrentHarness ? "Add guidance while the harness works…" : canStopAndSend ? queuedDraftPlaceholder("follow-up") : queueMode ? "Queue the next message while this response finishes…" : runtimeReady ? "Ask about this project…" : shellOnly ? "Set up an agent in full Nebula to chat…" : "Add a model or harness in Settings…"} rows={1} onFocus={() => setAssistantSettingsOpen(false)} onPaste={pasteComposerImages} onKeyDown={onComposerKeyDown} onChange={(event) => updateComposerDraft(event.target.value, event.target.selectionStart ?? event.target.value.length)} />
                  {runtimeKind === "harness" && ["grok_acp", "codex_app_server", "claude_agent_sdk"].includes(selectedHarness?.kind ?? "") && <HarnessCommandHints draft={draft} commands={harnessActivity?.sessionId === harnessSessionId && !harnessActivityError && harnessActivity.commands?.length ? harnessActivity.commands : selectedHarness?.kind === "claude_agent_sdk" ? claudeHarnessCommands : undefined} otherTextReachesHarness={selectedHarness?.kind === "claude_agent_sdk"} discoveryPending={selectedHarness?.kind === "grok_acp" && (harnessActivity?.sessionId !== harnessSessionId || !harnessActivity?.commandsDiscovered || Boolean(harnessActivityError))} onSelect={(text) => { updateComposerDraft(text); composerRef.current?.focus(); }} />}
                  {skillToken && <HarnessSkillAutocomplete skills={harnessSkills} token={skillToken} activeIndex={skillMenuIndex} onActiveIndexChange={setSkillMenuIndex} onSelect={selectHarnessSkill} onClose={() => setSkillToken(undefined)} />}
                </div>
                {pendingRuntimeSwitch && <p className="provider-dialog-note" role={pendingRuntimeSwitch.status === "needs_review" ? "alert" : "status"}>
                  {pendingRuntimeSwitch.status === "needs_review" ? "Review runtime selection" : `Next runtime: ${pendingRuntimeSwitch.model}.`} {pendingRuntimeSwitch.reason}
                  {pendingRuntimeSwitch.status === "needs_review" && <button className="button quiet" type="button" onClick={() => {
                    setAssistantSettingsOpen(true);
                    stageAssistantSettings({
                      ...pendingRuntimeSwitch.settings,
                      backend: pendingRuntimeSwitch.backend,
                      profileId: pendingRuntimeSwitch.profileId,
                      model: pendingRuntimeSwitch.model,
                    });
                  }}>Review selection</button>}
                </p>}
                <footer className="chat-composer-toolbar"><div className="chat-composer-tools">{!embeddedSideChat && <button ref={assistantSettingsButtonRef} className={`button quiet chat-runtime-summary chat-settings-trigger${runtimeReady ? "" : " needs-attention"}`} type="button" aria-label="Assistant settings" disabled={runtimeProfilesLoading} aria-expanded={assistantSettingsOpen} aria-controls={`assistant-settings-popover${panelIdSuffix}`} title={runtimeProfilesLoading ? "Loading assistant runtime" : runtimeReady ? `${assistantSource}${runtimeConfiguration ? ` · ${runtimeConfiguration}` : ""}` : "Choose an assistant runtime"} onClick={() => setAssistantSettingsOpen((open) => !open)}><Settings2 size={15} aria-hidden="true" /><span><strong>{assistantSource}</strong>{!(runtimeConfiguration && runtimeLabelRepeatsSource(assistantSource, runtimeConfiguration)) && <small> · {runtimeProfilesLoading ? "Loading runtime…" : runtimeConfiguration || "Choose a model"}</small>}</span></button>}{shellOnly && api && <button className="button quiet chat-composer-icon chat-goal-trigger" type="button" aria-label={providerGoal || goalLoading || providerGoalError ? "Open goal" : "Create goal"} title={providerGoal ? (providerGoal.status === "blocked" && providerGoal.completionProposal ? "Open goal awaiting completion review" : `Open ${providerGoal.status} goal`) : providerGoalError ? "Goal could not be loaded" : goalLoading ? "Loading goal" : "Create goal"} aria-haspopup="dialog" aria-expanded={studioGoalOpen} data-status={providerGoal?.status} onClick={() => setStudioGoalOpen(true)}><Flag size={18} aria-hidden="true" /></button>}{!embeddedSideChat && !shellOnly && api && runtimeKind === "provider" && <EnvironmentTargetPicker api={api} value={environmentTarget} onChange={setEnvironmentTarget} disabled={composerBusy} />}{sessionId && <button className={`button quiet chat-context-meter status-${activeContextStatus?.status ?? "loading"}`} type="button" aria-label={contextPercent === undefined ? "Open context details" : `Open context details, ${contextPercent} percent of target input used`} title={activeContextStatus?.status === "runtime_managed" ? "Context is managed by the harness runtime" : contextPercent === undefined ? "Read authoritative context status" : `${activeContextStatus?.estimatedInputTokens.toLocaleString()} of ${activeContextStatus?.targetInputTokens.toLocaleString()} target input tokens`} onClick={() => { localStorage.setItem("nebula.session-inspector.open", "true"); setSessionInspectorOpen(true); }}><span aria-hidden="true" style={contextPercent === undefined ? undefined : { "--context-percent": `${contextPercent}%` } as CSSProperties}>{contextPercent === undefined ? <Gauge size={16} aria-hidden="true" /> : contextPercent}</span></button>}<button className="button quiet chat-composer-icon" type="button" aria-label="Results" title="Results" disabled={!sessionId} onClick={() => updateSearchParams(next => {next.set("drawer", "results");})}><Files size={18} aria-hidden="true" /></button>{!shellOnly && <button ref={projectSnapshotButtonRef} className="button quiet chat-composer-icon" type="button" aria-label="Project Snapshot" title="Project Snapshot" aria-expanded={projectSnapshot === "floating"} disabled={!engagement} onClick={() => setProjectSnapshot(current => current === "floating" ? "closed" : "floating")}><LayoutDashboard size={18} aria-hidden="true" /></button>}<input ref={imageInputRef} className="sr-only" type="file" aria-label="Choose image attachments" accept="image/png,image/jpeg,image/webp" multiple onChange={(event) => void attachImages(event)} />{api && engagement && <ChatAttachments key={engagement.id} api={api} projectId={engagement.id} onAttach={request => requestChatContext(request, view === "browser" ? "browser" : "chat")} onImages={() => imageInputRef.current?.click()} onChooseImageRuntime={() => setAssistantSettingsOpen(true)} imagesSupported={imageInputEnabled} imagesBusy={composerBusy} />}</div><div className="chat-composer-turn-actions">{canStopAndSend && draft.trim() && <button className="button quiet chat-composer-send-now" type="button" disabled={harnessControlBusy} aria-label="Send now" aria-keyshortcuts={sendNowShortcutLabel() === "⌘↵" ? "Meta+Enter" : "Control+Enter"} title={`Stop the current response and send this now (${sendNowShortcutLabel()})`} onClick={() => void stopAndSend()}><Send size={15} aria-hidden="true" /><span className="chat-composer-send-now-label">Send now</span></button>}{canSteerCurrentHarness && draft.trim() && <button className="button primary square chat-composer-submit" type="submit" disabled={harnessControlBusy} aria-label="Guide current turn" title="Guide the current turn (↵)"><Send size={16} /></button>}{(queueMode || canSteerCurrentHarness) && draft.trim() && <button className={`button ${canSteerCurrentHarness ? "quiet" : "primary"} chat-composer-send-now`} type="button" disabled={coreQueue.busy || submittingMessage} onClick={() => void submit(undefined, undefined, {})} aria-label="Queue follow-up message" title={canSteerCurrentHarness ? "Send after the current turn" : "Send after the current response (↵)"}><ListTodo size={15} aria-hidden="true" /><span className="chat-composer-send-now-label">Queue</span></button>}{(sending || authoritativeProviderBusy || (runtimeKind === "provider" && Boolean(interruptedRecovery))) && <button className="button secondary square chat-composer-submit" type="button" aria-label="Stop response" disabled={runtimeKind === "harness" && selectedHarness?.capabilities?.interruption === false} title={runtimeKind === "harness" && selectedHarness?.capabilities?.interruption === false ? "This harness does not advertise turn interruption" : undefined} onClick={() => void stopCurrentResponse()}><Square size={15} /></button>}{sessionId && draft.trim() && !composerBusy && <button type="button" className="button quiet square chat-composer-submit" aria-label="Queue for later" title="Queue for later" disabled={coreQueue.busy || submittingMessage} onClick={() => void submit(undefined, undefined, {paused: true})}><ListTodo size={18} aria-hidden="true" /></button>}{!composerBusy && activeChatHold && <button className="button primary chat-composer-send-now" type="button" disabled={!canReleaseAndSend} aria-label="Release and send" title="Release this chat from its hold, then send" onClick={() => void releaseAndSend()}><Play size={15} aria-hidden="true" /><span className="chat-composer-send-now-label">Release and send</span></button>}{!composerBusy && !activeChatHold && <button className="button primary square chat-composer-submit" type="submit" onPointerDown={(event) => { if (view === "browser") event.preventDefault(); }} disabled={!canSend} aria-label="Send message"><Send size={16} /></button>}</div></footer>{projectHold.held && <p className="chat-composer-hold-note" role="status">Sending works again when this project’s hold is released. Your draft is kept.</p>}
              </form>
              {showHarnessProgress && visibleHarnessProgress && <div className={`chat-harness-progress phase-${visibleHarnessProgress.phase}`} role="status" aria-live="polite"><span className={`status-dot ${visibleHarnessProgress.phase === "failed" || visibleHarnessProgress.phase === "status_unavailable" ? "unavailable" : "pending"}`} /><div>
                <strong>{harnessPhaseLabel(visibleHarnessProgress.phase)}</strong><small>{visibleHarnessProgress.detail}</small>
                {harnessRuntimeChange && <><strong>{harnessPhaseLabel(harnessRuntimeChange.phase)}</strong><small>{harnessRuntimeChange.detail}</small></>}
                {harnessProgressSession?.sessionId && <code title={harnessProgressSession.sessionId}>Session {harnessProgressSession.sessionId.slice(0, 8)}{harnessProgressSession.previousSessionId ? harnessProgressSession.phase === "command_runtime_session_created" ? " · current command runtime" : " · independent parallel session" : ""}</code>}
              </div></div>}
            </div>
  );

  const newChatAction = view === "chat" ? <PageHeaderAction className="button primary compact-new-chat" label="New chat" icon={<Plus size={18} />} disabled={!engagement} title={!engagement ? "Create or select a project before starting chat" : "New chat"} onClick={newConversation} /> : undefined;
  const workbenchTitle = ({ chat: "Assistant", terminal: "Terminal", code: "Code editor", notebook: "Notebook", browser: "Browser", workspace: "Files", notes: "Notes", missions: "Missions", activity: "Activity" } as const)[view];
  const secondaryViews = [
    { id: "workspace", label: "Files", ariaLabel: "Workspace files", iconOnly: true, className: "workbench-resource-start", icon: <FolderOpen size={18} /> },
    { id: "notes", label: "Notes", ariaLabel: "Project notes", iconOnly: true, icon: <NotebookPen size={18} /> },
    { id: "missions", label: "Missions", ariaLabel: "Autonomous missions", iconOnly: true, icon: <Bot size={18} /> },
    { id: "activity", label: "Activity", ariaLabel: "Activity history", iconOnly: true, icon: <History size={18} /> },
  ] as const;
  const workbenchToolbar = fullScreen ? (
      <Toolbar className="session-toolbar focused-workbench-toolbar" label="Full screen controls">
        <div className="focused-workbench-heading">
          <strong title={view === "chat" ? conversationTitle : workbenchTitle}>{view === "chat" ? conversationTitle : workbenchTitle}</strong>
          <small>{[engagement?.name, view === "chat" ? "Assistant" : undefined].filter(Boolean).join(" / ")}</small>
        </div>
        <div className="session-toolbar-actions">{focusAction}</div>
      </Toolbar>
  ) : (
      <Toolbar className="session-toolbar compact-workbench-toolbar in-shell-header" label="Workbench controls">
        <TabBar className="session-tabs workbench-view-tabs" label="Workbench views" value={view} onChange={setView} items={[
          { id: "chat", label: "Assistant", ariaLabel: "Analyst chat", className: "workbench-primary-tab", icon: <MessageSquare size={18} /> },
          { id: "terminal", label: "Terminal", className: "workbench-primary-tab", icon: <SquareTerminal size={18} /> },
          { id: "code", label: "Code", ariaLabel: "Workspace code editor", className: "workbench-primary-tab", icon: <Braces size={18} /> },
          { id: "notebook", label: "Notebook", ariaLabel: "Python notebook", className: "workbench-primary-tab", icon: <NotebookPen size={18} /> },
          { id: "browser", label: "Browser", ariaLabel: "Project browser", className: "workbench-primary-tab", icon: <Globe2 size={18} /> },
          ...secondaryViews.filter(item => !workbenchMoreHost || item.id === view),
        ] as const} />
        {workbenchMoreHost ? createPortal(secondaryViews.map(item =>
          <button key={item.id} type="button" aria-current={view === item.id ? "page" : undefined} onClick={() => setView(item.id)}>
            {item.icon}{item.label}
          </button>
        ), workbenchMoreHost) : <div className="session-toolbar-actions">{focusAction}</div>}
      </Toolbar>
  );

  if (embeddedSideChat) {
    const parentTitle = sideChatParentTitle ?? "Parent conversation";
    return <section className="side-chat-pane" id="workbench-side-chat" role="region" aria-label="Side chat">
      <header className="side-chat-header">
        <button className="icon-button subtle side-chat-back" type="button" aria-label="Back to main chat" title="Back to main chat" onClick={onBackToMainChat}><ChevronLeft size={18} aria-hidden="true" /></button>
        <div><strong>Side chat</strong><small title={activeChatSession?.title}>{activeChatSession?.title.replace(/^Side chat(?: #\d+)? · /, "") ?? "Loading conversation…"}</small></div>
        <button className="icon-button subtle side-chat-conversations" type="button" aria-label="Choose main conversation" title="Choose main conversation" aria-expanded={sideChatConversationListOpen} aria-controls="workbench-conversations" onClick={onShowConversations}><PanelLeft size={18} aria-hidden="true" /></button>
        <button className="icon-button subtle side-chat-close" type="button" aria-label="Close side chat" title="Close and discard this side chat" disabled={sideChatClosing} onClick={onCloseSideChat}>{sideChatClosing ? <LoaderCircle className="spin" size={18} aria-hidden="true" /> : <X size={18} aria-hidden="true" />}</button>
      </header>
      <SidePanelTabs idPrefix="side-chat" sideChats={sideChatTabs} toolTabs={toolTabs} activeSideId={sessionId} activeToolId={activeToolId} onSelectSideChat={onSelectSideChat ?? ignoreSideWorkbenchChange} onSelectTool={onSelectToolTab ?? ignoreSideWorkbenchChange} />
      {sideChatCloseError && <DiagnosticErrorNotice error={sideChatCloseError} fallback="Could not close the side chat. Retry." compact />}
      <div className="side-chat-context">
        <span className="side-chat-parent-link">From {parentTitle}</span>
        <button className="side-chat-history-toggle" type="button" aria-expanded={showInheritedHistory} onClick={() => setShowInheritedHistory(current => !current)}><History size={15} aria-hidden="true" /> Inherited history{inheritedMessageCount === undefined ? "" : ` · ${inheritedMessageCount} message${inheritedMessageCount === 1 ? "" : "s"}`} <ChevronDown size={14} aria-hidden="true" /></button>
        {!showInheritedHistory && <small>Only saved messages from the parent are carried over.</small>}
      </div>
      <div className="side-chat-body" id="side-chat-transcript" role="tabpanel" aria-labelledby={`side-chat-tab-${sessionId}`}>
        {assistantPanel}
      </div>
    </section>;
  }

  const renderCodeEditor = (chatSideVisible: boolean, sideCodeVisible: boolean, tab?: SideToolTab) => api && engagement && (tab || editorRequested || mountedEditorProjectId === engagement.id) && <Suspense fallback={<LoadingSurface label="Loading code editor" />}><CodeEditorPanel key={`${engagement.id}:${sessionId || activeEditorDraftKey}${tab ? `:${tab.id}` : ""}`} active={view === "code" || (chatSideVisible && sideView === "code") || sideCodeVisible || (tab !== undefined && activeToolId === tab.id)} api={api} engagementId={engagement.id} editorSessionKey={tab ? `${sessionId || editorDraftSessionKey}:${tab.id}` : sessionId || editorDraftSessionKey} workspacePath={engagement.workspacePath} engagementName={engagement.name} providers={providers} harnesses={harnesses} initialWorkspaceSearch={searchParams.get("workspaceSearch") ?? undefined} initialChanges={!tab && searchParams.get("codeView") === "changes"} initialOpenPath={searchParams.get(tab ? `panelFile.${tab.id}` : "openFile") ?? undefined} initialOpenLine={Number(searchParams.get(tab ? `panelLine.${tab.id}` : "openLine")) || undefined} initialOpenRequest={tab?.id ?? searchParams.get("openFileRequest") ?? undefined} onRun={setRunCandidate} onManageFiles={() => setView("workspace")} onOpenTerminal={() => { if (tab) addToolTab("terminal"); else setView("terminal"); }} onCreateFindingDraft={requestFindingDraft} onUseWithAssistant={requestNebulaDraft} /></Suspense>;

  const renderSideToolContent = (tab: SideToolTab) => {
    if (!api || !engagement) return null;
    if (requestedSessionPending) return <LoadingSurface label="Loading side tab" />;
    const active = view === "chat" && activeToolId === tab.id;
    if (tab.kind === "terminal") return <Suspense fallback={<LoadingSurface label="Loading terminal" />}><ContainerTerminalPanel active={active} api={api} capturedBy={activeOperator?.id} engagementId={engagement.id} engagementName={engagement.name} onUploadEvidence={uploadEvidence} setupTerminalStatus={setupStatus?.terminal.status} setupTerminalDetail={setupStatus?.terminal.detail} /></Suspense>;
    if (tab.kind === "code") return renderCodeEditor(false, false, tab);
    if (tab.kind === "notebook") return <Suspense fallback={<LoadingSurface label="Loading notebook" />}><NotebookPanel api={api} projectId={engagement.id} active={active} path={notebookPath} onPathChange={chooseNotebookPath} pinnedPath={activeChatSession?.notebookPath} onPin={sessionId ? pinNotebook : undefined} onProjectSettings={() => openSetting?.(settingCatalogEntry("settings.network-scope"))} /></Suspense>;
    if (tab.kind === "assistance") return <div className="empty-state"><Link className="button secondary" to="/settings#post-tool-assistant-settings">Open Tool follow-up settings</Link></div>;
    if (tab.kind === "notes") return <NotesPanel key={`${engagement.id}:${sessionId}:${tab.id}`} panelSessionKey={`${engagement.id}:${sessionId}:${tab.id}`} api={api} engagementId={engagement.id} initialNotes={observations} initialNotesReady={resourceStatus.notes.state === "ready" || resourceStatus.notes.state === "empty"} initialNotesLoading={resourceStatus.notes.state === "loading"} evidenceOptions={evidenceLinkOptions} assetOptions={assetLinkOptions} linksLoading={resourceStatus.evidence.state === "loading" || resourceStatus.assets.state === "loading"} providers={providers} harnesses={harnesses} initialDraft={active ? noteDraft : undefined} onInitialDraftConsumed={clearNoteDraft} createObservation={createObservation} updateObservation={updateObservation} deleteObservation={deleteObservation} onAskNebula={requestNebulaDraft} />;
    if (tab.kind === "details") return <div className="side-tool-details"><WorkingContextPanel hasSession={Boolean(sessionId)} loading={contextStatusLoading} error={contextStatusError || undefined} status={activeContextStatus} onRetry={() => setContextRefreshKey(value => value + 1)} />{sessionId && <ChatResults key={sessionId} api={api} sessionId={sessionId} onMessage={openDrawerMessage} onAttach={request => requestChatContext(request, "chat")} />}</div>;
    const initialOpenUrl = searchParams.get(`panelUrl.${tab.id}`) ?? undefined;
    const initialOpenRequest = tab.id;
    const requestedEngine = searchParams.get(`panelBrowserEngine.${tab.id}`);
    const sideBrowserEngine = browserEngine === "electron" ? "electron"
      : requestedEngine === "native" || requestedEngine === "managed" ? requestedEngine
      : initialOpenUrl ? browserEngine : "native";
    if (sideBrowserEngine === "electron") return <ElectronBrowser api={api} projectId={engagement.id} draftId={tab.id} conversationId={sessionId || undefined} active={active} initialOpenUrl={initialOpenUrl} initialOpenRequest={initialOpenRequest} onContext={request => { setBrowserAssistantOpen(true); requestChatContext(request, "browser"); }} onControlChange={setBrowserControlEnabled} />;
    if (sideBrowserEngine === "managed") return <ManagedAssistantBrowser api={api} projectId={engagement.id} draftId={tab.id} active={active} controlsOpen={browserControlsOpen} initialOpenUrl={initialOpenUrl} initialOpenRequest={initialOpenRequest} conversationId={sessionId || undefined} onConversation={id => void openAttachedChat(id)} onContext={request => { setBrowserAssistantOpen(true); requestChatContext(request, "browser"); }} onControlChange={setBrowserControlEnabled} imageSupported={imageInputEnabled} onImage={file => { setBrowserAssistantOpen(true); void attachImageFiles([file]); }} />;
    return <WorkbenchBrowser active={active} initialOpenUrl={initialOpenUrl} initialOpenRequest={initialOpenRequest} api={api} operatorId={activeOperator?.id} projectId={engagement.id} scope={browserScope} scopeLoading={browserScopeLoading} onAddKnowledgeUrl={url => ingestKnowledgeUrlSource({engagementId: engagement.id, url})} onAskNebula={requestNebulaDraft} onAttachContext={attachBrowserContext} assistantRuntimeLabel={runtimeReady && model.trim() ? `${assistantSource} · ${runtimeConfiguration}` : undefined} onContinueConversation={id => void openAttachedChat(id)} onOpenFiles={() => setView("workspace")} onScopeUpdated={setBrowserScope} onUploadEvidence={uploadEvidence} />;
  };

  return (
    <WorkbenchLayout view={view} chatTerminalOpen={shellOnly ? false : chatTerminalOpen} sideChatId={sideChatId} sidePanelOpen={shellOnly ? false : sidePanelOpen} sideView={sideView} companionExpanded={companionExpanded} compact={compact} hasWorkspace={Boolean(api && engagement)} conversationPanelOpen={shellOnly ? false : conversationPanelOpen} sessionInspectorOpen={sessionInspectorOpen}>
      {({chatTerminalVisible, chatTerminalStacked, sideChatSplit, sideSize, chatSideVisible, sideCodeVisible, sideBrowserVisible, chatTerminalSize, conversationPanelSize, conversationPanelWidth, setSessionInspectorWidth, sessionLayoutStyle}) => <div className={`page sessions-page${shellOnly ? " assistant-only-page" : ""}${view === "chat" ? " chat-active" : ""}${screenFitViews.has(view) ? " screen-fit" : ""}${fullScreen ? " full-screen" : ""}${fullScreen && focusedWorkbenchViews.has(view) ? " workbench-focus" : ""}${fullScreen && view === "chat" ? " chat-focus" : ""}`}>
      {!shellOnly && <><WorkbenchGuideAction onOpen={() => setAssistantSettingsOpen(true)} assistantSettingsOpen={assistantSettingsOpen} view={view} refreshCatalog={refreshProjectCatalog} />
      {!fullScreen && <PageHeader
        title="Workbench"
        description="Start in Terminal, edit shared code, browse a target, ask the assistant, or open your project files."
        showIntroduction={false}
        actions={workbenchToolbar}
        trailingActions={compact ? undefined : <>{workbenchMoreHost && focusAction}{newChatAction}</>}
      />}
      {fullScreen && workbenchToolbar}
      {compact && !fullScreen && view !== "chat" && <div className="mobile-workbench-focus"><strong>{workbenchTitle}</strong>{focusAction}</div>}
      </>}

      <div className={`session-layout ${view}${mobileListOpen ? " mobile-list-open" : ""}${view === "chat" && conversationPanelOpen && !shellOnly ? " conversation-panel-open" : ""}${sidePanelOpen && !shellOnly ? " side-chat-active" : ""}${view === "chat" && sessionInspectorOpen ? " inspector-open" : ""}`} style={sessionLayoutStyle}>
        {view === "chat" && mobileListOpen && <button className="mobile-drawer-scrim" type="button" aria-label="Close conversations" onClick={() => setMobileListOpen(false)} />}
        {view === "chat" && ((!shellOnly && conversationPanelOpen) || mobileListOpen) && <aside ref={(element) => { conversationPanelSize.panelRef.current = element; }} className="session-list" id="workbench-conversations" aria-label="Conversations" style={conversationPanelSize.panelStyle}>
          {conversationPanelSize.resizeHandle}
          {compact && mobileListOpen && <MobileDrawerProject onNavigate={() => setMobileListOpen(false)} />}
          <header><div><span>Conversations</span><strong>{sessionQuery ? `${sidebarConversations.matchCount} of ${savedConversations.length}${sessionNextOffset !== undefined ? "+" : ""}` : `${savedConversations.length}${sessionNextOffset !== undefined ? "+" : ""} saved`}</strong></div><div className="session-list-header-actions"><button className="icon-button subtle" type="button" aria-label={bulkSelectionMode ? "Done selecting conversations" : "Select conversations"} title={bulkSelectionMode ? "Done selecting conversations" : "Select conversations"} aria-pressed={bulkSelectionMode} disabled={bulkActionBusy || deletingAllSessions} onClick={() => { setBulkSelectionMode(current => !current); setBulkSelectedIds(new Set()); setBulkActionNotice(undefined); setSessionActionsId(undefined); setRenamingSessionId(undefined); setRenameError(undefined); }}>{bulkSelectionMode ? <X size={17} aria-hidden="true" /> : <ListChecks size={17} aria-hidden="true" />}</button>{!bulkSelectionMode && <details ref={conversationMenuRef} className="conversation-list-menu" onKeyDown={event => { if (event.key !== "Escape" || !event.currentTarget.open) return; event.preventDefault(); event.stopPropagation(); event.currentTarget.open = false; event.currentTarget.querySelector("summary")?.focus(); }}><summary className="icon-button subtle" role="button" aria-label="More conversation actions" aria-haspopup="menu" title="More conversation actions"><MoreHorizontal size={17} /></summary><div role="menu"><button className="danger" type="button" role="menuitem" title={sending || pendingResponse ? "Wait for the active response to finish" : "Delete all conversations"} disabled={!savedConversations.length || Boolean(deletingSessionId) || deletingAllSessions || sending || Boolean(pendingResponse)} onClick={() => { if (conversationMenuRef.current) conversationMenuRef.current.open = false; void deleteAllConversations(); }}>{deletingAllSessions ? <LoaderCircle className="spin" size={14} /> : <Trash2 size={14} />} Delete all conversations</button></div></details>}<button className="icon-button subtle conversation-pane-close" type="button" aria-label="Hide conversations" title="Hide conversations" aria-expanded="true" onClick={closeConversationPanel}><PanelLeftClose size={16} /></button></div></header>
          <button className={conversationOpen && !sessionId ? "session-new-chat active" : "session-new-chat"} type="button" onClick={newConversation}><Plus size={16} /><span><strong>New chat</strong><small>{runtimeKind === "harness" ? selectedHarness?.name ?? "Choose a harness" : selectedProvider?.name ?? "Choose a provider"}</small></span></button>
          <label className="session-list-search"><Search size={14} aria-hidden="true" /><span className="sr-only">Search conversations</span><input type="search" aria-label="Search conversations" value={sessionQuery} placeholder="Search conversations" onChange={(event) => { setSessionQuery(event.target.value); if (bulkSelectionMode) setBulkSelectedIds(new Set()); }} />{sessionQuery && <button className="icon-button subtle" type="button" aria-label="Clear conversation search" onClick={() => { setSessionQuery(""); if (bulkSelectionMode) setBulkSelectedIds(new Set()); }}><X size={13} /></button>}</label>
          {bulkSelectionMode && <div className="session-bulk-toolbar" aria-label="Bulk conversation actions">
            <div className="session-bulk-summary"><strong>{bulkSelectedIds.size} selected</strong><button type="button" disabled={!bulkListReady || bulkActionBusy || !bulkMatches.length} onClick={() => { setBulkSelectedIds(new Set(bulkMatches.map(session => session.id))); setBulkActionNotice(undefined); }}>Select all {sessionQuery.trim() ? "matches" : "chats"} ({bulkMatches.length})</button><button type="button" disabled={!bulkSelectedIds.size || bulkActionBusy} onClick={() => { setBulkSelectedIds(new Set()); setBulkActionNotice(undefined); }}>Clear</button></div>
            <div className="session-bulk-apply"><label className="sr-only" htmlFor="conversation-bulk-action">Action for selected conversations</label><select id="conversation-bulk-action" value={bulkAction} disabled={!bulkListReady || bulkActionBusy} onChange={event => setBulkAction(event.target.value as ChatBulkAction)}><option value="archive">Archive</option><option value="restore">Restore</option><option value="pin">Pin to top</option><option value="unpin">Unpin</option><option value="flag:red">Flag red</option><option value="flag:orange">Flag orange</option><option value="flag:yellow">Flag yellow</option><option value="flag:green">Flag green</option><option value="flag:blue">Flag blue</option><option value="flag:purple">Flag purple</option><option value="clear-flag">Clear flag</option><option value="priority:high">High priority</option><option value="priority:normal">Normal priority</option><option value="delete">Delete permanently</option></select><button className={bulkAction === "delete" ? "button danger" : "button quiet"} type="button" disabled={!bulkListReady || !bulkSelectedIds.size || bulkActionBusy} onClick={() => void applySelectedConversationAction()}>{bulkActionBusy ? "Applying…" : "Apply"}</button></div>
            {!bulkListReady && <p role="status">{loadingAllSessions ? "Loading all project chats…" : "Full chat list unavailable."}{!loadingAllSessions && <button type="button" onClick={() => setBulkLoadRetryKey(key => key + 1)}>Retry loading</button>}</p>}
            {bulkActionNotice && (bulkActionNotice.error
              ? <DiagnosticErrorNotice error={bulkActionNotice.error} title={bulkActionNotice.text} compact />
              : <p role={bulkActionNotice.kind === "error" ? "alert" : "status"} className={bulkActionNotice.kind}>{bulkActionNotice.text}</p>)}
          </div>}
          {coreState !== "online" && savedConversations.length > 0 && <p className="session-list-reconnecting" role="status"><LoaderCircle className="spin" size={13} aria-hidden="true" /> Reconnecting…</p>}
          <nav>
            {sidebarConversations.groups.map(group => <section className="session-list-group" aria-labelledby={`conversation-group-${group.label.replaceAll(" ", "-").toLowerCase()}`} key={group.label}><h3 id={`conversation-group-${group.label.replaceAll(" ", "-").toLowerCase()}`}>{group.label === "Archived" ? <button className="session-list-group-toggle" type="button" aria-expanded={archivedGroupOpen || Boolean(sessionQuery)} onClick={() => setArchivedGroupOpen((current) => !current)}><ChevronDown size={12} aria-hidden="true" className={archivedGroupOpen || sessionQuery ? undefined : "collapsed"} /> Archived <span>{group.rootCount}</span></button> : group.label}</h3>{(group.label !== "Archived" || archivedGroupOpen || sessionQuery) && group.rows.map(({ session, depth, childCount, childKind, waitingChildren, workingChildren, expanded, searchRevealed, archiveToggle, archivedChildren }) => {
              if (archiveToggle) return <button className="session-butler-archive-toggle" type="button" key={`archive-${session.id}`} aria-label={`${expanded ? "Hide" : "Show"} ${archivedChildren} archived Butler chats`} aria-expanded={expanded} disabled={searchRevealed} onClick={() => setExpandedButlerArchives(current => { const next = new Set(current); if (next.has(session.id)) next.delete(session.id); else next.add(session.id); return next; })}><ChevronDown size={14} className={expanded ? undefined : "collapsed"} aria-hidden="true" /> Archived <span>{archivedChildren}</span></button>;
              const actionsOpen = sessionActionsId === session.id;
              // A nested Butler chat that waits, waits on the operator; a subagent waits on its supervisor.
              const ownWaiting = listActivity[session.id] === "waiting" && (!depth || !session.isSubagent);
              const activityState = ownWaiting || (childKind === "chats" && waitingChildren) ? "waiting" : listActivity[session.id] === "working" || waitingChildren || workingChildren ? "working" : "idle";
              // Only the chat's own unproven turn changes its marker; working children keep it working.
              const marker = activityMarker(activityState, listActivity[session.id] === "working" && !workingChildren ? unconfirmedActivity[session.id] : undefined);
              // The Butler chat's own stage; its case chats' needs show in the subtitle and their rows.
              const stage = butlerConversationStage(session, ownWaiting ? "waiting" : listActivity[session.id] === "working" || workingChildren ? "working" : "idle");
              const childLabel = childKind === "chats" ? "chat" : "subagent";
              const subtitle = session.isSideChat
                ? `From ${sessions.find(item => item.id === session.parentSessionId)?.title ?? "parent conversation"}`
                : childCount
                ? `${childCount} ${childLabel}${childCount === 1 ? "" : "s"}${waitingChildren ? ` · ${waitingChildren} ${childKind === "chats" ? "need you" : "with supervisor"}` : workingChildren ? ` · ${workingChildren} working` : ""}`
                : archivedChildren ? `${archivedChildren} archived ${archivedChildren === 1 ? "chat" : "chats"}`
                : depth && session.isSubagent && listActivity[session.id] === "waiting" ? "Waiting on supervisor"
                  : depth && activityState === "working" ? `Working${session.model ? ` · ${session.model}` : ""}`
                    : session.model || "Saved conversation";
              const displayTitle = session.isSideChat ? session.title.replace(/^Side chat\s*·\s*/, "")
                : depth && isButlerCaseChat(session) ? session.title.replace(/^Butler check\s*·\s*/, "")
                : depth ? session.title.replace(/^Subagent\s*·\s*/, "") : session.title;
              const actionsDisabled = bulkSelectionMode || deletingAllSessions || deletingSessionId === session.id || exportingSessionId === session.id || archivingSessionId === session.id || prioritySessionId === session.id;
              // Rename, pin, flag, priority and hold work while a response runs;
              // only archive and delete wait for it to finish.
              const responding = (session.id === sessionId && (sending || Boolean(pendingResponse))) || listActivity[session.id] === "working";
              const respondingReason = responding ? "Wait for the active response to finish" : undefined;
              const sessionHeld = Boolean(chatHoldOf(session.id));
              return <div className={`session-list-item${bulkSelectionMode ? " selecting" : ""}${bulkSelectedIds.has(session.id) ? " bulk-selected" : ""}${session.id === sessionId ? " active" : ""}${session.id === sideChatId ? " side-open" : ""}${session.isSideChat ? " side-chat-item" : ""}${renamingSessionId === session.id ? " renaming" : ""}${actionsOpen ? " actions-open" : ""}${childCount || archivedChildren ? " has-subagents" : ""}${depth === 1 ? " nested-subagent" : depth === 2 ? " nested-subagent nested-subagent-deep" : ""}${activityState === "waiting" ? " waiting" : ""}${sessionHeld ? " held" : ""}`} key={session.id}>{renamingSessionId === session.id ? <form className="session-rename-form" onSubmit={(event) => void renameConversation(event, session)}><label className="sr-only" htmlFor={`conversation-name-${session.id}`}>Conversation name</label><input id={`conversation-name-${session.id}`} aria-label={`Rename conversation ${session.title}`} autoFocus maxLength={300} value={renameDraft} onKeyDown={(event) => { if (event.key === "Escape") cancelRenamingConversation(); }} onChange={(event) => setRenameDraft(event.target.value)} /><button className="icon-button subtle" type="submit" aria-label="Save conversation name" disabled={renamingBusy || !renameDraft.trim()}><Check size={14} /></button><button className="icon-button subtle" type="button" aria-label={`Cancel renaming ${session.title}`} onClick={cancelRenamingConversation}><X size={14} /></button></form> : <>{bulkSelectionMode && <label className="session-bulk-selector"><input type="checkbox" aria-label={`Select conversation ${session.title}`} checked={bulkSelectedIds.has(session.id)} disabled={!bulkListReady || bulkActionBusy} onChange={() => toggleBulkConversation(session.id)} /></label>}<button className={`session-select${stage || session.workStage ? " has-stage" : ""}`} data-session-id={session.id} type="button" aria-pressed={bulkSelectionMode ? bulkSelectedIds.has(session.id) : undefined} disabled={bulkSelectionMode && (!bulkListReady || bulkActionBusy)} onClick={() => { if (bulkSelectionMode) toggleBulkConversation(session.id); else selectConversationFromList(session); }}><span className={`conversation-activity-marker ${marker.className}`} role="img" aria-label={marker.label} title={marker.label} /><span><strong title={session.title}><span className="conversation-title-text">{displayTitle}</span>{session.pinned && !session.archivedAt && <Bookmark className="conversation-pin-marker" size={11} aria-label="Pinned" />}{session.flagColor && <Flag className="conversation-flag-marker" data-color={session.flagColor} size={11} aria-label={`${session.flagColor} flag`} />}{session.priority === "high" && <ChevronUp className="conversation-priority-marker" size={12} aria-label="High priority" />}{sessionHeld && <Pause className="conversation-hold-marker" size={11} aria-label="On hold" />}</strong><small title={subtitle}>{subtitle}</small></span>{(stage || session.workStage) && <span className="conversation-stage-stack">{session.workStage && <WorkStageLabel stage={session.workStage} />}{stage && <ButlerStageLabel stage={stage} />}</span>}</button>{(childCount > 0 || Boolean(archivedChildren)) && <button className="icon-button subtle session-subagents-toggle" type="button" aria-label={`${expanded ? "Collapse" : "Expand"} ${childCount + (archivedChildren ?? 0)} ${childLabel}${childCount + (archivedChildren ?? 0) === 1 ? "" : "s"} for ${session.title}`} title={searchRevealed ? `Matching ${childLabel}s stay visible while searching` : `${expanded ? "Collapse" : "Expand"} ${childLabel}s`} aria-expanded={expanded} disabled={searchRevealed} onClick={() => setExpandedSubagentParents(current => { const next = new Set(current); if (next.has(session.id)) next.delete(session.id); else next.add(session.id); return next; })}><ChevronDown size={16} aria-hidden="true" /></button>}<div className="session-item-actions"><button
                ref={actionsOpen ? sessionActionsButtonRef : undefined}
                id={`conversation-actions-trigger-${session.id}`}
                className="icon-button subtle session-actions-trigger"
                type="button"
                aria-label={`More actions for ${session.title}`}
                aria-haspopup="menu"
                aria-expanded={actionsOpen}
                aria-controls={actionsOpen ? `conversation-actions-${session.id}` : undefined}
                disabled={actionsDisabled}
                title={`More actions for ${session.title}`}
                onClick={(event) => {
                  sessionActionsButtonRef.current = event.currentTarget;
                  if (sessionActionsId === session.id) {
                    setSessionActionsId(undefined);
                    return;
                  }
                  const bounds = event.currentTarget.getBoundingClientRect();
                  const menuHeight = session.backend === "harness" ? 430 : 390;
                  setSessionActionsPosition(conversationActionsPosition(bounds, menuHeight));
                  setSessionActionsId(session.id);
                }}
              >{deletingSessionId === session.id || archivingSessionId === session.id || prioritySessionId === session.id ? <LoaderCircle className="spin" size={15} /> : <MoreHorizontal size={18} />}</button>{actionsOpen && sessionActionsPosition && createPortal(<div
                ref={sessionActionsMenuRef}
                id={`conversation-actions-${session.id}`}
                className="session-actions-menu"
                role="menu"
                aria-label={`Actions for ${session.title}`}
                style={{ left: sessionActionsPosition.left, top: sessionActionsPosition.top, maxHeight: sessionActionsPosition.maxHeight, transform: sessionActionsPosition.openAbove ? "translateY(-100%)" : undefined }}
                onKeyDown={(event) => {
                  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
                  event.preventDefault();
                  const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not(:disabled):not([hidden]), [role="menuitemcheckbox"]:not(:disabled):not([hidden])')];
                  if (!items.length) return;
                  const current = items.indexOf(document.activeElement as HTMLButtonElement);
                  const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : event.key === 'ArrowDown' ? (current + 1) % items.length : (current - 1 + items.length) % items.length;
                  items[next]?.focus();
                }}
              ><button type="button" role="menuitem" onClick={() => void copyConversationLink(session)}><Copy size={15} /> Copy link</button><button type="button" role="menuitem" disabled={Boolean(exportingSessionId)} onClick={() => void exportConversation(session)}>{exportingSessionId === session.id ? <LoaderCircle className="spin" size={15} /> : <Download size={15} />} Export transcript</button>{!shellOnly && session.backend === "harness" && <button type="button" role="menuitem" disabled={sending || session.id !== sessionId} title={session.id !== sessionId ? "Open this conversation to continue it as a mission" : undefined} onClick={() => { setSessionActionsId(undefined); void continueAsMission(); }} data-guide="continue-mission"><Bot size={15} /> Continue as mission</button>}<button type="button" role="menuitem" onClick={() => startRenamingConversation(session)}><Pencil size={15} /> Rename</button><button type="button" role="menuitem" onClick={() => void setConversationPriority(session, { pinned: !session.pinned })}><Bookmark size={15} /> {session.pinned ? "Unpin" : "Pin to top"}</button><button type="button" role="menuitemcheckbox" aria-checked={session.priority === "high"} title="High-priority work is taken first wherever it waits" onClick={() => void setConversationPriority(session, { priority: session.priority === "high" ? "normal" : "high" })}><ChevronUp size={15} /> High priority{session.priority === "high" && <Check className="menu-check" size={14} aria-hidden="true" />}</button>{!session.isSubagent && !session.isSideChat && engagement && !projectHold.held && (sessionHeld ? <button type="button" role="menuitem" onClick={() => void setConversationHold(session, false)}><Play size={15} /> Release chat</button> : <button type="button" role="menuitem" title="Pause this chat's goal, subagents and follow-ups; other chats keep running" onClick={() => void setConversationHold(session, true)}><Pause size={15} /> Hold chat</button>)}<div className="session-flag-picker" role="group" aria-label={`Flag ${session.title}`}><span>Flag</span><div>{(["red", "orange", "yellow", "green", "blue", "purple"] as const).map(color => <button key={color} type="button" role="menuitem" aria-label={`Set ${color} flag for ${session.title}${session.flagColor === color ? ", selected" : ""}`} title={`${color[0].toUpperCase()}${color.slice(1)} flag`} data-selected={session.flagColor === color} data-color={color} onClick={() => void setConversationPriority(session, { flagColor: color })}><Flag size={15} aria-hidden="true" /></button>)}<button type="button" role="menuitem" aria-label={`Clear flag for ${session.title}`} title="Clear flag" disabled={!session.flagColor} onClick={() => void setConversationPriority(session, { flagColor: null })}><X size={14} aria-hidden="true" /></button></div></div><button type="button" role="menuitem" disabled={responding} title={respondingReason} onClick={() => void setConversationArchived(session, !session.archivedAt)}>{session.archivedAt ? <><ArchiveRestore size={15} /> Unarchive</> : <><Archive size={15} /> Archive</>}</button><button className="danger" type="button" role="menuitem" disabled={responding} title={respondingReason} onClick={() => { setSessionActionsId(undefined); void deleteConversation(session); }}><Trash2 size={15} /> Delete</button></div>, document.body)}</div></>}</div>;
            })}</section>)}
            {api && engagement && hasChildProjects && !embeddedSideChat && !bulkSelectionMode && <ChildProjectConversations key={engagement.id} api={api} project={engagement} query={sessionQuery} visible={conversationPanelOpen || mobileListOpen} onMatchesChange={setLinkedChatMatches} onOpen={compact ? () => setMobileListOpen(false) : undefined} />}
            {loadingAllSessions && <p role="status">Searching saved conversations…</p>}
            {sessionQuery && !loadingAllSessions && !sidebarConversations.matchCount && !linkedChatMatches && <div className="empty-state mini"><Search size={18} /><p>No conversations match “{sessionQuery}”.</p></div>}
            {!sessionQuery && sessionNextOffset !== undefined && <button className="button quiet session-list-load-more" type="button" disabled={loadingOlderSessions} onClick={() => void loadOlderConversations()}>{loadingOlderSessions ? <LoaderCircle className="spin" size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}<span>{loadingOlderSessions ? "Loading older conversations…" : "Load older conversations"}</span></button>}
            {renameError && <DiagnosticErrorNotice error={renameError} fallback="The session could not be renamed." compact />}
          </nav>
          {compact && mobileListOpen && <MobileDrawerFooter onNavigate={() => setMobileListOpen(false)} />}
        </aside>}
        <section ref={(element) => { sideChatSplit.containerRef.current = element; }} className={`session-workspace${chatTerminalVisible ? ` chat-terminal-open${chatTerminalStacked ? " stacked" : ""}${companionExpanded ? " expanded" : ""}` : ""}${sidePanelOpen ? " side-chat-open" : ""}${activeToolTab ? " side-tool-active" : ""}${sideCodeVisible ? " side-chat-code-overlay" : ""}${chatSideVisible ? ` chat-companion-open${chatTerminalStacked ? " stacked" : ""}${companionExpanded ? " expanded" : ""}` : ""}`} style={sideChatSplit.style}>

          {compact && (view === "activity" || view === "workspace" || view === "notes" || view === "missions") && <header className="mobile-view-header"><h2>{({ activity: "Activity", workspace: "Files", notes: "Notes", missions: "Missions" } as const)[view]}</h2></header>}
          {view === "chat" && compact && !fullScreen && <header className="conversation-toolbar mobile-conversation-header">
            {/* The iPhone app opens a goal chat from Butler mode; back returns to where Butler mode was (the brief), or to Butler from a link or another chat. */}
            {shellOnly && <button className="icon-button subtle mobile-back-to-butler" type="button" aria-label="Back to Butler" title="Back to Butler" onClick={() => { if ((routerLocation.state as { fromButler?: boolean } | null)?.fromButler) navigate(-1); else navigate(shellButlerPath(engagement?.id ?? routeProjectId ?? "")); }}><ArrowLeft size={20} aria-hidden="true" /></button>}
            <button className="icon-button subtle mobile-drawer-toggle" type="button" aria-label="Open conversations" title="Open conversations" aria-expanded={mobileListOpen} aria-controls="workbench-conversations" onClick={() => { setMobileMoreOpen(false); setMobileListOpen(true); }}><PanelLeft size={20} aria-hidden="true" /></button>
            <button className="mobile-conversation-title" type="button" data-assistant-settings-trigger aria-haspopup="dialog" aria-expanded={assistantSettingsOpen} aria-controls={`assistant-settings-popover${panelIdSuffix}`} onClick={() => setAssistantSettingsOpen((open) => !open)}>
              <span className="mobile-conversation-title-row"><strong>{conversationTitle}</strong>{openConversation?.workStage && <WorkStageLabel stage={openConversation.workStage} />}{openConversationStage && <ButlerStageLabel stage={openConversationStage} className="conversation-heading-stage" />}</span>
              <small><span>{assistantSource}{runtimeConfiguration && !runtimeLabelRepeatsSource(assistantSource, runtimeConfiguration) ? ` · ${runtimeConfiguration}` : ""}</span><ChevronDown size={13} aria-hidden="true" /></small>
            </button>
            <div className="mobile-conversation-menu" ref={mobileConversationMenuRef}>
              <button ref={mobileConversationActionsRef} className="icon-button subtle" type="button" aria-label="Conversation actions" title="Conversation actions" aria-haspopup="menu" aria-expanded={mobileConversationMenuOpen} aria-controls={mobileConversationMenuOpen ? "mobile-conversation-actions" : undefined} onClick={() => setMobileConversationMenuOpen((open) => !open)}><MoreHorizontal size={20} aria-hidden="true" /></button>
              {mobileConversationMenuOpen && <div className="mobile-conversation-menu-panel" id="mobile-conversation-actions" role="menu" aria-label="Conversation actions">
                {conversationOpen && <button className="workbench-menu-item" type="button" role="menuitem" onClick={() => { setMobileConversationMenuOpen(false); setTranscriptSearchOpen(true); }}><Search size={17} aria-hidden="true" /><span><strong>Search messages</strong><small>Messages and bookmarks</small></span></button>}
                {!shellOnly && <><button className="workbench-menu-item" type="button" role="menuitem" disabled={sideChatBusy || (!sideChatId && (!api || !sessionId))} onClick={() => { setMobileConversationMenuOpen(false); void openSideChat(); }}><MessageSquarePlus size={17} aria-hidden="true" /><span><strong>{sideChatId ? "Show side chats" : "Open side chat"}</strong><small>{sideChatId ? `Switch between ${sideChats.length} chats` : "Keep a side chat with this conversation"}</small></span></button>
                <button className="workbench-menu-item" type="button" role="menuitem" disabled={sideChatBusy || !api || !sessionId} onClick={() => { setMobileConversationMenuOpen(false); void openSideChat(true); }}><Plus size={17} aria-hidden="true" /><span><strong>New side chat</strong><small>Keep existing side chats</small></span></button></>}
                {!shellOnly && api && engagement && <>
                  {([
                    {kind: "terminal", label: "Terminal", icon: SquareTerminal},
                    {kind: "code", label: "Code editor", icon: Braces},
                    {kind: "browser", label: "Browser", icon: Globe2},
                    {kind: "notes", label: "Notes", icon: NotebookPen},
                    {kind: "notebook", label: "Notebook", icon: NotebookPen},
                    {kind: "details", label: "Chat details", icon: PanelRight},
                  ] as const).map(({kind, label, icon: Icon}) => <button key={kind} className="workbench-menu-item" type="button" role="menuitem" onClick={() => { setMobileConversationMenuOpen(false); addToolTab(kind); }}><Icon size={17} aria-hidden="true" /><span><strong>{label}</strong><small>Open a new side tab</small></span></button>)}
                </>}
              </div>}
            </div>
            {shellOnly && <NebulaAssistantLauncherButton />}
            {shellOnly && <MobileAttentionInbox onOpenChat={(item) => {
              setMobileListOpen(false);
              setMobileConversationMenuOpen(false);
              if (engagement?.id === item.engagementId && sessionId === item.sessionId) {
                void reloadActiveConversation();
              } else {
                navigate(`${projectSurface(item.engagementId, "workbench")}?view=chat&session=${encodeURIComponent(item.sessionId)}`);
              }
            }} />}
            {!shellOnly && focusAction}
            <button className="icon-button subtle mobile-new-chat" type="button" aria-label="New chat" title="New chat" disabled={!engagement} onClick={newConversation}><SquarePen size={20} aria-hidden="true" /></button>
          </header>}
          {view === "chat" && !compact && !fullScreen && <header className="conversation-toolbar">
          {!conversationPanelOpen && !mobileListOpen && <button
            className="icon-button subtle session-conversations-toggle"
            type="button"
            aria-label="Show conversations"
            title="Show conversations"
            aria-expanded="false"
            aria-controls="workbench-conversations"
            onClick={toggleConversationPanel}
          >
            <PanelLeft size={18} aria-hidden="true" />
          </button>}
            <div className="conversation-heading"><div className="conversation-heading-title"><strong className="conversation-toolbar-title" title={conversationTitle}>{conversationTitle}</strong>{openConversation?.workStage && <WorkStageLabel stage={openConversation.workStage} />}{openConversationStage && <ButlerStageLabel stage={openConversationStage} className="conversation-heading-stage" />}</div><small>{engagement?.name ?? "Assistant"} · {assistantSource}{runtimeConfiguration && !runtimeLabelRepeatsSource(assistantSource, runtimeConfiguration) ? ` · ${runtimeConfiguration}` : ""}</small></div>
            {conversationActions}
            {shellOnly && <NebulaAssistantLauncherButton />}
          </header>}

          {!shellOnly && api && engagement && (terminalRequested || mountedTerminalProjectId === engagement.id) && <div ref={(element) => { chatTerminalSize.panelRef.current = element; }} id="chat-side-terminal" aria-label={chatTerminalVisible ? "Terminal beside chat" : undefined} role={chatTerminalVisible ? "region" : undefined} style={chatTerminalVisible ? chatTerminalSize.panelStyle : undefined} className={`persistent-terminal integrated-browser-layout${terminalAssistantOpen && view === "terminal" ? " assistant-open" : ""}${chatTerminalVisible ? " chat-side-terminal" : ""}`} hidden={view !== "terminal" && !chatTerminalVisible}>
            {chatTerminalVisible && !companionExpanded && chatTerminalSize.resizeHandle}
            <div className="integrated-browser-page terminal-companion-page"><header className="browser-workspace-toolbar terminal-companion-toolbar"><div ref={setTerminalToolbarHost} className="terminal-toolbar-host" />{chatTerminalVisible ? <><button className="button quiet managed-browser-icon" type="button" aria-label={companionExpanded ? "Return Terminal to side" : "Expand Terminal in chat"} title={companionExpanded ? "Return Terminal to side" : "Expand Terminal in chat"} aria-expanded={companionExpanded} onClick={() => setCompanionExpanded(!companionExpanded)}>{companionExpanded ? <Minimize2 size={16} aria-hidden="true" /> : <Maximize2 size={16} aria-hidden="true" />}</button><button className="button quiet managed-browser-icon" type="button" aria-label="Hide terminal" title="Hide terminal" onClick={() => { setCompanionExpanded(false); setChatTerminalOpen(false); }}><X size={16} aria-hidden="true" /></button></> : <button className={`button quiet managed-browser-icon${compact ? " mobile-ask-button" : ""}`} type="button" aria-label={compact ? "Ask Assistant" : "Assistant"} title="Toggle Assistant" aria-expanded={terminalAssistantOpen} aria-controls="terminal-assistant-panel" onClick={() => setTerminalAssistantOpen(open => !open)}>{compact ? <><Sparkles size={15} aria-hidden="true" /><span>Ask</span></> : <PanelRight size={18} aria-hidden="true" />}</button>}</header>
            <Suspense fallback={<LoadingSurface label="Loading terminal" />}><ContainerTerminalPanel toolbarHost={terminalToolbarHost} active={view === "terminal" || chatTerminalVisible} api={api} capturedBy={activeOperator?.id} engagementId={engagement.id} engagementName={engagement.name} onUploadEvidence={uploadEvidence} setupTerminalStatus={setupStatus?.terminal.status} setupTerminalDetail={setupStatus?.terminal.detail} commandRequest={terminalCommandRequest} onCommandAccepted={(id) => setTerminalCommandRequest(current => current?.id === id ? undefined : current)} /></Suspense></div>
            {view === "terminal" && terminalAssistantOpen && <BrowserAssistantPanel panelId="terminal-assistant-panel" label="Terminal Assistant" onActionContainer={() => undefined} header={<><strong>Assistant</strong>{transcriptSearchAction}<button className="button quiet managed-browser-icon" type="button" aria-label="New conversation" title="New conversation" disabled={sending || Boolean(pendingResponse)} onClick={newConversation}><Plus size={18} aria-hidden="true" /></button><button className="button quiet" type="button" aria-label="Collapse terminal Assistant" title="Collapse Assistant" onClick={() => setTerminalAssistantOpen(false)}><X size={16} /></button></>}>
              {assistantPanel}
            </BrowserAssistantPanel>}
          </div>}
          {!shellOnly && api && engagement && <div ref={(element) => { sideSize.panelRef.current = element; }} id="chat-side-code" role={chatSideVisible || sideCodeVisible ? "region" : undefined} aria-label={chatSideVisible || sideCodeVisible ? "Code beside chat" : undefined} className={`persistent-code-editor${chatSideVisible && sideView === "code" ? " chat-companion-panel" : ""}${sideCodeVisible ? " side-chat-code-panel" : ""}`} style={chatSideVisible && sideView === "code" ? sideSize.panelStyle : undefined} hidden={view !== "code" && !(chatSideVisible && sideView === "code") && !sideCodeVisible}>
            {sideCodeVisible ? <>
              <header className="side-chat-header"><div><strong>Code editor</strong><small>Workspace files</small></div><button className="icon-button subtle" type="button" aria-label="Back to side chat" title="Back to side chat" onClick={() => sideChatActions.select(sideChatId)}><X size={16} aria-hidden="true" /></button></header>
              <SidePanelTabs idPrefix="side-code" sideChats={sideChats} toolTabs={toolTabs} activeSideId={sideChatId} activeToolId={activeToolId} onSelectSideChat={sideChatActions.select} onSelectTool={sideChatActions.selectTool} />
              <div className="side-chat-code-body" id="side-chat-code-content" role="tabpanel" aria-labelledby="side-code-code-tab">{renderCodeEditor(chatSideVisible, sideCodeVisible)}</div>
            </> : <>
              {chatSideVisible && sideView === "code" && <header className="chat-companion-header">{!companionExpanded && sideSize.resizeHandle}<strong>Code editor</strong><button className="icon-button subtle" type="button" aria-label={companionExpanded ? "Return Code editor to side" : "Expand Code editor in chat"} title={companionExpanded ? "Return Code editor to side" : "Expand Code editor in chat"} onClick={() => setCompanionExpanded(!companionExpanded)}>{companionExpanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}</button><button className="icon-button subtle" type="button" aria-label="Hide Code editor" title="Hide Code editor" onClick={() => setSideView(undefined)}><X size={16} /></button></header>}
              {renderCodeEditor(chatSideVisible, sideCodeVisible)}
            </>}

          </div>}
          {!shellOnly && api && engagement && (notebookRequested || mountedNotebookProjectId === engagement.id) && <div ref={(element) => { if (sideView === "notebook") sideSize.panelRef.current = element; }} id="chat-side-notebook" role={chatSideVisible && sideView === "notebook" ? "region" : undefined} aria-label={chatSideVisible && sideView === "notebook" ? "Notebook beside chat" : undefined} className={`persistent-notebook${chatSideVisible && sideView === "notebook" ? " chat-companion-panel" : ""}`} style={chatSideVisible && sideView === "notebook" && !compact ? sideSize.panelStyle : undefined} hidden={view !== "notebook" && !(chatSideVisible && sideView === "notebook")}>
            {chatSideVisible && sideView === "notebook" && <header className="chat-companion-header">{!compact && !companionExpanded && sideSize.resizeHandle}<strong>Notebook</strong><button className="icon-button subtle" type="button" aria-label="Open Notebook tab" title="Open Notebook tab" onClick={() => setView("notebook")}><Maximize2 size={16} /></button><button className="icon-button subtle" type="button" aria-label="Hide Notebook" title="Hide Notebook" onClick={() => setSideView(undefined)}><X size={16} /></button></header>}
            <Suspense fallback={<LoadingSurface label="Loading notebook" />}><NotebookPanel api={api} projectId={engagement.id} active={view === "notebook" || (chatSideVisible && sideView === "notebook")} path={notebookPath} onPathChange={chooseNotebookPath} pinnedPath={activeChatSession?.notebookPath} onPin={sessionId ? pinNotebook : undefined} onProjectSettings={() => openSetting?.(settingCatalogEntry("settings.network-scope"))} /></Suspense>
          </div>}
          {!shellOnly && api && engagement && <div ref={(element) => { if (sideView === "browser") sideSize.panelRef.current = element; }} id="chat-side-browser" role={chatSideVisible && sideView === "browser" ? "region" : undefined} aria-label={chatSideVisible && sideView === "browser" ? "Browser beside chat" : undefined} className={`persistent-browser integrated-browser-layout${browserAssistantOpen && view === "browser" ? " assistant-open" : ""}${chatSideVisible && sideView === "browser" ? " chat-companion-panel" : ""}`} style={chatSideVisible && sideView === "browser" ? sideSize.panelStyle : undefined} hidden={view !== "browser" && !(chatSideVisible && sideView === "browser")}>
            {chatSideVisible && sideView === "browser" && <header className="chat-companion-header">{!companionExpanded && sideSize.resizeHandle}<strong>Browser</strong><button className="icon-button subtle" type="button" aria-label={companionExpanded ? "Return Browser to side" : "Expand Browser in chat"} title={companionExpanded ? "Return Browser to side" : "Expand Browser in chat"} onClick={() => setCompanionExpanded(!companionExpanded)}>{companionExpanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}</button><button className="icon-button subtle" type="button" aria-label="Hide Browser" title="Hide Browser" onClick={() => setSideView(undefined)}><X size={16} /></button></header>}
            <div className="integrated-browser-page">
            <header className="browser-workspace-toolbar">{browserEngine === "managed" && <button className="button quiet managed-browser-icon" type="button" aria-label={browserControlsOpen ? "Hide browser controls" : "Show browser controls"} title={browserControlsOpen ? "Hide browser controls" : "Show browser controls"} aria-expanded={browserControlsOpen} aria-controls="managed-browser-controls" onClick={() => setBrowserControlsOpen(open => !open)}><Settings2 size={18} aria-hidden="true" /></button>}<button className="button quiet managed-browser-icon" type="button" aria-label="Assistant" title="Toggle Assistant" aria-expanded={browserAssistantOpen} aria-controls="browser-assistant-panel" onClick={() => setBrowserAssistantOpen((open) => !open)}><PanelRight size={18} aria-hidden="true" /></button>
            {!sideBrowserVisible && !oneBrowserCutover && <label><Globe2 size={16} aria-hidden="true" /><select aria-label="Browser engine" value={browserEngine} onChange={event => setBrowserEngine(event.target.value as "managed" | "native")}><option value="managed">Assistant browser</option><option value="native">Native browser</option></select></label>}{oneBrowserCutover && <span>Browser</span>}</header>
            {agentSecurityEnabled && !oneBrowserCutover && <details className="server-security-dashboard" onToggle={event => setSecurityDashboardOpen(event.currentTarget.open)}>
              <summary><ShieldCheck size={16} aria-hidden="true" /> Agent security</summary>
              {securityDashboardOpen && <SecurityDashboard api={api} projectId={engagement.id} />}
            </details>}
            {browserEngine === "electron" ? <ElectronBrowser api={api} projectId={engagement.id} draftId={draftEditorKey} conversationId={sessionId || undefined}
              active={view === "browser" || (chatSideVisible && sideView === "browser")}
              initialOpenUrl={searchParams.get("openUrl") ?? undefined} initialOpenRequest={searchParams.get("openUrlRequest") ?? undefined}
              onContext={(request) => { setBrowserAssistantOpen(true); requestChatContext(request, "browser"); }}
              onControlChange={setBrowserControlEnabled} /> : browserEngine === "managed" ? <ManagedAssistantBrowser key={`${engagement.id}:${sessionId || draftEditorKey}`} api={api} projectId={engagement.id} draftId={draftEditorKey} active={view === "browser" || (chatSideVisible && sideView === "browser")} controlsOpen={browserControlsOpen}
              initialOpenUrl={searchParams.get("openUrl") ?? undefined} initialOpenRequest={searchParams.get("openUrlRequest") ?? undefined}
              conversationId={sessionId || undefined} onConversation={(id) => void openAttachedChat(id)}
              onContext={(request) => { setBrowserAssistantOpen(true); requestChatContext(request, "browser"); }}
              actionContainer={browserActionContainer} onControlChange={setBrowserControlEnabled} imageSupported={imageInputEnabled} onImage={(file) => { setBrowserAssistantOpen(true); void attachImageFiles([file]); }} /> : <WorkbenchBrowser
              active={view === "browser" || (chatSideVisible && sideView === "browser")}
              initialOpenUrl={searchParams.get("openUrl") ?? undefined}
              initialOpenRequest={searchParams.get("openUrlRequest") ?? undefined}

              api={api}
              operatorId={activeOperator?.id}
              projectId={engagement.id}
              scope={browserScope}
              scopeLoading={browserScopeLoading}
              onAddKnowledgeUrl={(url) => ingestKnowledgeUrlSource({ engagementId: engagement.id, url })}
              onAskNebula={requestNebulaDraft}
              onAttachContext={attachBrowserContext}
              assistantRuntimeLabel={runtimeReady && model.trim() ? `${assistantSource} · ${runtimeConfiguration}` : undefined}
              onContinueConversation={(id) => void openAttachedChat(id)}
              onOpenFiles={() => setView("workspace")}
              onScopeUpdated={setBrowserScope}
              onUploadEvidence={uploadEvidence}
            />}
            </div>
            {view === "browser" && browserAssistantOpen && <BrowserAssistantPanel onActionContainer={setBrowserActionContainer} header={<><strong>Assistant</strong>{transcriptSearchAction}<button className="button quiet managed-browser-icon" type="button" aria-label="New conversation" title="New conversation" disabled={sending || Boolean(pendingResponse)} onClick={newConversation}><Plus size={18} aria-hidden="true" /></button><button className="button quiet" type="button" aria-label="Collapse browser Assistant" title="Collapse Assistant" onClick={collapseBrowserAssistant}><X size={16} /></button></>}>
              {assistantPanel}
            </BrowserAssistantPanel>}
          </div>}
          {!shellOnly && api && engagement && (view === "notes" || (chatSideVisible && sideView === "notes")) && <div ref={(element) => { if (sideView === "notes") sideSize.panelRef.current = element; }} id="chat-side-notes" role={chatSideVisible && sideView === "notes" ? "region" : undefined} aria-label={chatSideVisible && sideView === "notes" ? "Notes beside chat" : undefined} className={`persistent-notes${chatSideVisible && sideView === "notes" ? " chat-companion-panel" : ""}`} style={chatSideVisible && sideView === "notes" ? sideSize.panelStyle : undefined} hidden={view !== "notes" && !(chatSideVisible && sideView === "notes")}>
            {chatSideVisible && sideView === "notes" && <header className="chat-companion-header">{!companionExpanded && sideSize.resizeHandle}<strong>Notes</strong><button className="icon-button subtle" type="button" aria-label={companionExpanded ? "Return Notes to side" : "Expand Notes in chat"} title={companionExpanded ? "Return Notes to side" : "Expand Notes in chat"} onClick={() => setCompanionExpanded(!companionExpanded)}>{companionExpanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}</button><button className="icon-button subtle" type="button" aria-label="Hide Notes" title="Hide Notes" onClick={() => setSideView(undefined)}><X size={16} /></button></header>}
            <NotesPanel
              key={`${engagement.id}:${sessionId || draftEditorKey}`}
              panelSessionKey={`${engagement.id}:${sessionId || draftEditorKey}`}

              api={api}
              engagementId={engagement.id}
              requestedNoteId={view === "notes" ? searchParams.get("note") ?? undefined : undefined}
              initialNotes={observations}
              initialNotesReady={resourceStatus.notes.state === "ready" || resourceStatus.notes.state === "empty"}
              initialNotesLoading={resourceStatus.notes.state === "loading"}
              evidenceOptions={evidenceLinkOptions}
              assetOptions={assetLinkOptions}
              linksLoading={resourceStatus.evidence.state === "loading" || resourceStatus.assets.state === "loading"}
              providers={providers}
              harnesses={harnesses}
              initialDraft={view === "notes" || (chatSideVisible && sideView === "notes") ? noteDraft : undefined}
              onInitialDraftConsumed={clearNoteDraft}
              createObservation={createObservation}
              updateObservation={updateObservation}
              deleteObservation={deleteObservation}
              onAskNebula={requestNebulaDraft}
            />
          </div>}
          {(view === "terminal" || view === "code" || view === "notebook") && (!api || !engagement) ? (
            <div className="empty-state"><FolderOpen size={24} /><strong>Preparing your project</strong><p>Terminal and Code become available as soon as Nebula finishes creating or loading a project.</p></div>
          ) : view === "terminal" || view === "code" || view === "notebook" || (view === "browser" && engagement) ? null : view === "missions" && api && engagement ? (
            <AgentsPage embedded followUp={followUp} onReview={setRunCandidate} />
          ) : view === "activity" && api && engagement ? (
            <div className="workbench-activity-stack">
              {compact && <MobileApprovals />}
              <ExecutionHistory api={api} engagementId={engagement.id} refreshKey={executionRefresh} followUp={followUp} onRerun={setRunCandidate} providers={providers} harnesses={harnesses} onChatAttached={openAttachedChat} />
              <TerminalCommandHistoryPanel api={api} engagementId={engagement.id} />
            </div>
          ) : view === "workspace" && api && engagement ? (
            <WorkspacePanel key={engagement.id} api={api} engagementId={engagement.id} engagementName={engagement.name} onUseWithAssistant={requestNebulaDraft} onOpenTerminal={() => setView("terminal")} onOpenActivity={() => setView("activity")} onBackToEditor={() => setView("code")} onOpenInEditor={(path) => updateSearchParams(params => { params.set("openFile", path); params.set("openFileRequest", String(Date.now())); params.set("view", "code"); params.delete("openLine"); params.delete("codeView"); params.delete("side"); params.delete("companion"); }, { replace: true })} />
          ) : view === "notes" && api && engagement ? null : view !== "chat" ? (
            <div className="empty-state"><FolderOpen size={24} /><strong>Select a project</strong><p>Terminal, execution history, and workspace files are project-scoped.</p></div>
          ) : !conversationOpen ? (
            <div className="empty-state chat-empty-state"><MessageSquare size={24} /><strong>No conversation open</strong><p>Select a saved conversation or start a new chat when you are ready.</p><button className="button primary" type="button" disabled={!engagement} onClick={newConversation}><Plus size={15} /> Start new chat</button></div>
          ) : (
            <div className="chat-studio" data-rail={studioRailAvailable} data-goal-open={studioGoalOpen}>
              {assistantPanel}
              {studioRailAvailable && <ChatStudioRail
                goal={providerGoal}
                harnessGoal={runtimeKind === "harness" ? harnessActivity?.goal : undefined}
                subagents={subagentState.subagents}
                pendingRequests={pendingHarnessRequests}
                sessionId={sessionId}
                goalEditorOpen={studioGoalOpen}
                canEditGoal={Boolean(api)}
                onToggleGoal={() => setStudioGoalOpen(open => !open)}
                onOpenSubagents={() => updateSearchParams(next => next.set("drawer", "subagents"))}
                onOpenSessionDetails={() => updateSearchParams(next => next.set("drawer", "context"))}
              />}
            </div>
          )}
          {view === "chat" && sidePanelOpen && sideChatSplit.resizeHandle}
          {view === "chat" && sideChatId && <MemoizedSideChat key={`side-chat:${sideChatId}`} embeddedSideChat sideChatParentTitle={sessions.find(item => item.id === sessionId)?.title} sideChatTabs={sideChats} onSelectSideChat={sideChatActions.select} onSelectToolTab={sideChatActions.selectTool} onBackToMainChat={sideChatActions.back} onCloseSideChat={sideChatActions.close} onShowConversations={sideChatActions.showConversations} sideChatConversationListOpen={mobileListOpen} onSideChatUnavailable={sideChatActions.unavailable} sideChatClosing={sideChatBusy} sideChatCloseError={sideChatError} />}
          {!shellOnly && api && engagement && toolTabs.length > 0 && <SideToolSurface activeTab={activeToolTab} visible={sidePanelOpen && view === "chat"} onClose={sideChatActions.closeTool}>
            <SidePanelTabs idPrefix="side-tools" sideChats={sideChats} toolTabs={toolTabs} activeSideId={sideChatId} activeToolId={activeToolId} onSelectSideChat={sideChatActions.select} onSelectTool={sideChatActions.selectTool} />
            {toolTabs.map(tab => <div key={tab.id} id={`side-tool-content-${tab.id}`} className={`side-tool-content side-tool-${tab.kind}`} role="tabpanel" aria-labelledby={`side-tools-tool-${tab.id}`} hidden={activeToolId !== tab.id}>{renderSideToolContent(tab)}</div>)}
          </SideToolSurface>}
        </section>

        {!shellOnly && (view === "chat" || view === "browser") && projectSnapshot !== "closed" && engagement && <ProjectSnapshotPanel
          key={engagement.id}
          projectId={engagement.id}
          sessionId={sessionId}
          minimized={projectSnapshot === "minimized"}
          onMinimize={() => setProjectSnapshot("minimized")}
          onRestore={() => setProjectSnapshot("floating")}
          onClose={() => { setProjectSnapshot("closed"); requestAnimationFrame(() => projectSnapshotButtonRef.current?.focus()); }}
        />}
        {(view === "chat" || view === "browser") && sessionInspectorOpen && <ChatWorkspaceDrawer overlay={view === "browser"} minPrimaryWidth={420 + (conversationPanelWidth ?? 0)} onWidthChange={setSessionInspectorWidth} tab={drawerTab} onTab={tab => updateSearchParams(next => {next.set("drawer", tab);})} onClose={() => setSessionInspectorOpen(false)}>
          {drawerTab === "subagents" ? api && sessionId ? <ChatSubagentPane
            key={`subagents:${sessionId}`}
            api={api}
            sessionId={sessionId}
            subagents={subagentState.subagents}
            error={subagentState.error}
            compact={matchMedia("(max-width: 1100px)").matches}
            onClose={() => setSessionInspectorOpen(false)}
            onChanged={subagentState.refresh}
            onOpenConversation={id => void selectSession(id)}
            harnessDelegation={runtimeKind === "harness" ? {
              harnessName: selectedHarness?.name ?? "The harness",
              providerName: subagentHarness?.name ?? subagentProvider?.name,
              childIsHarness: Boolean(subagentHarness),
              model: allowSubagents && subagentModel ? subagentModel : undefined,
            } : undefined}
            limit={subagentLimit}
          /> : <p>Subagents appear after the first saved turn.</p>
          : drawerTab === "results" ? api && sessionId ? <ChatResults key={sessionId} api={api} sessionId={sessionId} onMessage={openDrawerMessage} onAttach={request => requestChatContext(request, view === "browser" ? "browser" : "chat")} /> : <p>Results appear after the first saved turn.</p> : <>
          {api && sessionId && searchParams.get("turn") && <ChatTurnDetails api={api} sessionId={sessionId} turnId={searchParams.get("turn")!} onMessage={openDrawerMessage} />}
          <WorkingContextPanel hasSession={Boolean(sessionId)} loading={contextStatusLoading} error={contextStatusError || undefined} status={activeContextStatus} onRetry={() => setContextRefreshKey((value) => value + 1)} />
          {api && sessionId && <ProviderGoalChildren api={api} sessionId={sessionId} goal={providerGoal} onOpenChild={id => void selectSession(id)} />}</>}
        </ChatWorkspaceDrawer>}
      </div>
      {!shellOnly && <nav className="mobile-companion-nav" aria-label="Mobile operator navigation">
        <button type="button" aria-label="Chat" aria-current={!mobileMoreOpen && view === "chat" ? "page" : undefined} onClick={() => { setMobileMoreOpen(false); setMobileListOpen(false); setView("chat"); }}><MessageSquare size={21} aria-hidden="true" /><span>Chat</span></button>
        <button type="button" aria-label="Terminal" data-guide="terminal-toggle" aria-current={!mobileMoreOpen && view === "terminal" ? "page" : undefined} onClick={() => { setMobileMoreOpen(false); setMobileListOpen(false); setView("terminal"); }}><SquareTerminal size={21} aria-hidden="true" /><span>Terminal</span></button>
        <button type="button" aria-label="Activity" aria-describedby={approvals.length ? "mobile-activity-waiting" : undefined} aria-current={!mobileMoreOpen && view === "activity" ? "page" : undefined} onClick={() => { setMobileMoreOpen(false); setMobileListOpen(false); setView("activity"); }}><Activity size={21} aria-hidden="true" /><span>Activity</span>{approvals.length > 0 && <i className="mobile-nav-badge" id="mobile-activity-waiting"><span className="sr-only">{approvals.length} waiting for you</span></i>}</button>
        <button type="button" aria-label="More workbench views" aria-expanded={mobileMoreOpen} aria-controls="mobile-workbench-more" aria-current={mobileMoreOpen || (["workspace", "notes", "missions", "code", "browser", "notebook"] as SessionView[]).includes(view) ? "page" : undefined} onClick={() => { setMobileListOpen(false); setMobileMoreOpen((value) => !value); }}><LayoutGrid size={21} aria-hidden="true" /><span>More</span></button>
        <NebulaAssistantLauncherButton mobile />
      </nav>}
      {!shellOnly && mobileMoreOpen && <MobileMorePanel view={view} onSelectView={setView} onFocusMode={() => setFullScreen(true)} onClose={() => setMobileMoreOpen(false)} />}
      {artifactInspector && <ModalSurface as="section" className="provider-dialog resource-dialog" labelledBy="artifact-inspector-title" onClose={() => setArtifactInspector(undefined)}><header><div><small>Untrusted tool data · bounded retrieval</small><h2 id="artifact-inspector-title">{artifactInspector.capability} artifacts</h2></div><button className="icon-button subtle" type="button" aria-label="Close artifact inspector" onClick={() => setArtifactInspector(undefined)}><X size={17} /></button></header>{artifactInspector.receipt && <div className="knowledge-status" role="status"><ShieldCheck size={15} /><span>Receipt {String(artifactInspector.receipt.status ?? artifactInspector.status)} · parser {String((artifactInspector.receipt.parser as Record<string, unknown> | undefined)?.state ?? "not configured")}{Array.isArray(artifactInspector.receipt.warnings) && artifactInspector.receipt.warnings.length ? ` · ${artifactInspector.receipt.warnings.join(" · ")}` : ""}</span></div>}<div className="runtime-resource-list">{artifactInspector.artifacts.length ? artifactInspector.artifacts.map((artifact) => <article className="runtime-resource-card" key={artifact.artifactId}><header><div><strong>{artifact.filename ?? artifact.kind}</strong><code title={artifact.sha256}>{artifact.sha256.slice(0, 16)}…</code></div><span>{artifact.truncated ? "truncated" : artifact.searchable ? "searchable" : "binary"}</span></header><small>{artifact.byteCount.toLocaleString()} retained byte{artifact.byteCount === 1 ? "" : "s"}{artifact.observedByteCount !== artifact.byteCount ? ` · ${artifact.observedByteCount.toLocaleString()} observed` : ""} · {artifact.mediaType}</small><footer>{artifact.searchable && <button className="button quiet" type="button" onClick={() => void readArtifact(artifact.artifactId)} disabled={artifactBusy}>Read excerpt</button>}<button className="button quiet" type="button" onClick={() => void saveRawArtifact(artifact)}>Save acknowledged raw</button></footer></article>) : <p>Artifact references are available through search for this historical or gateway result.</p>}</div><form className="chat-composer" onSubmit={(event) => void searchArtifacts(event)}><label>Search all searchable artifacts<input value={artifactQuery} maxLength={512} placeholder="open 443/tcp" onChange={(event) => setArtifactQuery(event.target.value)} /></label><button className="button primary" type="submit" disabled={artifactBusy || !artifactQuery.trim()}><Search size={14} /> {artifactBusy ? "Searching…" : "Search"}</button></form>{artifactError && <DiagnosticErrorNotice error={artifactError} fallback="Artifact retrieval failed." compact />}{artifactSearch && <section><h3>Search matches</h3>{artifactSearch.matches.length ? artifactSearch.matches.map((match, index) => <article className="panel" key={`${match.artifactId}-${match.line}-${index}`}><header><strong>{match.filename ?? match.artifactId}</strong><button className="button quiet" type="button" onClick={() => void readArtifact(match.artifactId, Math.max(1, match.line - 10))}>Read around line {match.line}</button></header><pre>{match.context.map((line) => `${line.line}: ${line.text}${line.lineTruncated ? "…" : ""}`).join("\n")}</pre></article>) : <p>No matching lines.</p>}{artifactSearch.truncated && (artifactSearch.continuationCursor
        ? <button className="button quiet" type="button" disabled={artifactBusy} onClick={() => void searchMoreArtifacts()}>More matches</button>
        : <small>More matches exist; narrow the search to see them.</small>)}</section>}{artifactRead && <section><h3>{artifactRead.filename ?? artifactRead.artifactId}</h3>{artifactRead.searchable ? <pre>{artifactRead.lines.map((line) => `${line.line}: ${line.text}${line.lineTruncated ? "…" : ""}`).join("\n")}</pre> : <p>This binary artifact is retained but not searchable.</p>}{artifactReadNext && <button className="button quiet" type="button" disabled={artifactBusy} onClick={() => void readArtifact(artifactRead.artifactId, artifactReadNext.startingLine, artifactReadNext.cursor)}>{artifactReadNext.label}</button>}</section>}<footer><span>Excerpts are redacted, line-numbered, and capped at 8 KiB.</span><button className="button secondary" type="button" onClick={() => setArtifactInspector(undefined)}>Close</button></footer></ModalSurface>}
      {shellOnly && handoffUrl && <ModalSurface as="section" className="assistant-shell-handoff" labelledBy="assistant-shell-handoff-title" onClose={() => setHandoffUrl(undefined)}><header><h2 id="assistant-shell-handoff-title">Open in full Nebula</h2><button className="icon-button subtle" type="button" aria-label="Close link details" title="Close" onClick={() => setHandoffUrl(undefined)}><X size={18} aria-hidden="true" /></button></header><p>{handoffUrl.startsWith("File: ") ? "This project file can be opened from the desktop Workbench." : "This link can be opened from a browser."}</p><label>Reference<input readOnly value={handoffUrl} onFocus={event => event.currentTarget.select()} /></label>{/^https?:\/\//i.test(handoffUrl) && <a className="button secondary" href={handoffUrl} target="_blank" rel="noopener noreferrer">Open link</a>}</ModalSurface>}
      {shellOnly && studioGoalOpen && goalEditor && <ModalSurface as="section" className="assistant-goal-dialog" labelledBy="assistant-goal-dialog-title" onClose={() => setStudioGoalOpen(false)}><header><h2 id="assistant-goal-dialog-title">Goal</h2><button className="icon-button subtle" type="button" aria-label="Close goal" title="Close goal" onClick={() => setStudioGoalOpen(false)}><X size={18} aria-hidden="true" /></button></header>{goalLoading ? <p role="status">Loading goal…</p> : providerGoalError ? <div role="alert"><p>{providerGoalError}</p><button className="button secondary" type="button" onClick={reloadGoal}>Retry goal</button></div> : goalEditor}</ModalSurface>}
      {!shellOnly && runCandidate && api && engagement && <ExecutionReviewDialog api={api} engagementId={engagement.id} candidate={runCandidate} capabilities={executionCapabilities} onClose={() => setRunCandidate(undefined)} onStarted={() => { setExecutionRefresh((value) => value + 1); setView("activity"); }} />}
    </div>}
    </WorkbenchLayout>
  );
}

const MemoizedSideChat = memo(ConversationPane);
