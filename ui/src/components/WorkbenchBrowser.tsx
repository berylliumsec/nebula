import { browserScopeStatus, proxyScopeSignal } from "./browserScopeStatus";
import { InterceptionTransport } from "./InterceptionTransport";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type FormEvent } from "react";
import { ArrowLeft, ArrowRight, BookOpenCheck, BookPlus, Bug, Check, ChevronDown, Download, ExternalLink, GitCompareArrows, Globe2, History, LoaderCircle, MessageSquareText, Network, Plus, RefreshCw, Search, Send, ShieldCheck, Sparkles, Square, Trash2, UserRound, X } from "lucide-react";
import { listen } from "@tauri-apps/api/event";
import { Link, useSearchParams } from "react-router-dom";
import { desktopDeviceId, isTauriRuntime } from "../api/runtime";
import {
  buildBrowserScopeAddition,
  evaluateBrowserScope,
  formatBrowserContextForAssistant,
  normalizeBrowserInput,
  workbenchBrowser,
  type BrowserBounds,
  type BrowserCapabilities,
  type BrowserContextEvent,
  type BrowserDownloadEvent,
  type BrowserPageEvent,
  type BrowserScopeRequestEvent,
  type BrowserSelectionRequestEvent,
  type BrowserTrafficEvent,
  type BrowserWebSocketFrameEvent,
  type BrowserActionEvent,
} from "../api/workbenchBrowser";
import type { EngagementScopePolicy, EvidenceSummary, EvidenceUploadRequest, HarnessProfile } from "../api/types";
import type { ApiClient } from "../api/client";
import type { ProviderHealth, SecurityBrowserAutomationStatus, SecurityBrowserExchange, SecurityBrowserSession, SecurityBrowserWorkspace } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { useChrome } from "../state/ChromeContext";
import type { NebulaDraftRequest } from "../state/WorkbenchDraftContext";
import { useConfirmation, useDialogOpen } from "./DialogSystem";
import { aiRuntimeLabel, aiRuntimeOptions } from "./aiRuntimes";
import { BrowserResearchSuite, type BrowserResearchToolView, type RepeaterDraftStore } from "./BrowserResearchSuite";
import { SecurityBrowserWorkspacePanel } from "./SecurityBrowserWorkspacePanel";
import { waitForBrowserInterceptListener } from "./browserInterceptReadiness";

type ResearchView = "target" | "traffic" | "intercepts" | "repeater" | "analyze" | "actions" | "identities" | "session";
const RESEARCH_VIEWS = new Set<ResearchView>(["target", "traffic", "intercepts", "repeater", "analyze", "actions", "identities", "session"]);

/** Number("") is 0, so an emptied budget field must stay empty and fail validation instead. */
function integerBudget(value: string): number {
  return value.trim() === "" ? Number.NaN : Number(value);
}

function normalizedResearchView(value: string | null): ResearchView {
  if (value === "utilities") return "analyze";
  return value && RESEARCH_VIEWS.has(value as ResearchView) ? value as ResearchView : "traffic";
}

interface BrowserTab {
  id: string;
  address: string;
  url?: string;
  title: string;
  loading: boolean;
  created: boolean;
  error?: string;
}

interface WorkbenchBrowserProps {
  active: boolean;
  initialOpenUrl?: string;
  initialOpenRequest?: string;
  api: ApiClient;
  operatorId?: string;
  projectId: string;
  scope?: EngagementScopePolicy;
  scopeLoading?: boolean;
  onAddKnowledgeUrl: (url: string) => Promise<{ id: string; name: string }>;
  onAskNebula: (request: NebulaDraftRequest) => void;
  onAttachContext?: (request: NebulaDraftRequest) => void;
  assistantRuntimeLabel?: string;
  onAskSelection?: (
    request: { question: string; context: NebulaDraftRequest },
    signal: AbortSignal,
    onDelta: (answer: string) => void,
  ) => Promise<{ sessionId: string; answer: string }>;
  onContinueConversation?: (sessionId: string) => void;
  onOpenFiles: () => void;
  onScopeUpdated: (scope: EngagementScopePolicy) => void;
  onUploadEvidence?: (request: EvidenceUploadRequest) => Promise<EvidenceSummary>;
}

type BrowserNotice =
  | { kind: "download"; message: string }
  | { kind: "knowledge"; message: string; sourceId: string }
  | { kind: "info"; message: string };

const MAX_TABS = 16;
const MAX_SESSION_TRAFFIC = 500;
const MAX_SESSION_FRAMES = 1000;
const CLIPPING_OVERFLOW = new Set(["auto", "clip", "hidden", "scroll"]);
const ASK_NEBULA_LAYOUT_EVENT = "nebula-ask-nebula-layout";

export function largestUnoccludedBrowserRect(surface: BrowserBounds, occlusions: BrowserBounds[]): BrowserBounds {
  let candidates = [surface];
  for (const occlusion of occlusions) {
    const next: BrowserBounds[] = [];
    for (const candidate of candidates) {
      const left = Math.max(candidate.x, occlusion.x);
      const top = Math.max(candidate.y, occlusion.y);
      const right = Math.min(candidate.x + candidate.width, occlusion.x + occlusion.width);
      const bottom = Math.min(candidate.y + candidate.height, occlusion.y + occlusion.height);
      if (right <= left || bottom <= top) { next.push(candidate); continue; }
      next.push(
        { x: candidate.x, y: candidate.y, width: candidate.width, height: top - candidate.y },
        { x: candidate.x, y: bottom, width: candidate.width, height: candidate.y + candidate.height - bottom },
        { x: candidate.x, y: candidate.y, width: left - candidate.x, height: candidate.height },
        { x: right, y: candidate.y, width: candidate.x + candidate.width - right, height: candidate.height },
      );
    }
    candidates = next.filter((candidate) => candidate.width >= 1 && candidate.height >= 1);
  }
  if (!candidates.length) return { ...surface, width: 0, height: 0 };
  return candidates.reduce((largest, candidate) =>
    candidate.width * candidate.height > largest.width * largest.height ? candidate : largest);
}

function tabId(): string {
  return `tab-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`.replace(/[^a-zA-Z0-9_-]/g, "-");
}

function blankTab(): BrowserTab {
  return { id: tabId(), address: "", title: "New tab", loading: false, created: false };
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Appends a captured entry once and keeps each session's history bounded by dropping its oldest entries. */
export function boundSessionHistory<T extends { id: string; sessionId: string }>(items: T[], item: T, limit: number): T[] {
  if (items.some((entry) => entry.id === item.id)) return items;
  const next = [...items, item];
  let excess = next.filter((entry) => entry.sessionId === item.sessionId).length - limit;
  if (excess <= 0) return next;
  return next.filter((entry) => {
    if (excess > 0 && entry.sessionId === item.sessionId) { excess -= 1; return false; }
    return true;
  });
}

function utf8Base64(value: string): string {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return btoa(binary);
}

function snapInsideStart(value: number): number {
  const scale = window.devicePixelRatio || 1;
  return Math.ceil(value * scale) / scale;
}

function snapInsideEnd(value: number): number {
  const scale = window.devicePixelRatio || 1;
  return Math.floor(value * scale) / scale;
}

function visibleSurfaceRect(element: HTMLElement): DOMRect {
  const rect = element.getBoundingClientRect();
  let top = Math.max(0, rect.top);
  let right = Math.min(window.innerWidth, rect.right);
  let bottom = Math.min(window.innerHeight, rect.bottom);
  let left = Math.max(0, rect.left);
  for (let ancestor = element.parentElement; ancestor; ancestor = ancestor.parentElement) {
    const style = getComputedStyle(ancestor);
    const ancestorRect = ancestor.getBoundingClientRect();
    if (CLIPPING_OVERFLOW.has(style.overflowX)) {
      left = Math.max(left, ancestorRect.left);
      right = Math.min(right, ancestorRect.right);
    }
    if (CLIPPING_OVERFLOW.has(style.overflowY)) {
      top = Math.max(top, ancestorRect.top);
      bottom = Math.min(bottom, ancestorRect.bottom);
    }
  }
  return new DOMRect(left, top, Math.max(0, right - left), Math.max(0, bottom - top));
}

/** Kept while the panel moves between projects, which each get their own browser below. */
interface CarriedBrowserState {
  repeaterDraftStore: { readonly current: RepeaterDraftStore };
  openedLinkedUrlRef: { current: string | undefined };
}

/**
 * One browser per project: a read or navigation that finishes after the
 * operator opened another project ends with the browser it began in.
 */
export function WorkbenchBrowser(props: WorkbenchBrowserProps) {
  const { projectId, onScopeUpdated } = props;
  const repeaterDraftStore = useRef<RepeaterDraftStore>(new Map());
  const openedLinkedUrlRef = useRef<string | undefined>(undefined);
  const latest = useRef({ projectId, onScopeUpdated });
  latest.current = { projectId, onScopeUpdated };
  // The page holds one scope, so only the open project's may replace it.
  const updateScope = useCallback((scope: EngagementScopePolicy) => {
    if (scope.engagementId === latest.current.projectId) latest.current.onScopeUpdated(scope);
  }, []);
  return <ProjectBrowser key={projectId} {...props} onScopeUpdated={updateScope} repeaterDraftStore={repeaterDraftStore} openedLinkedUrlRef={openedLinkedUrlRef} />;
}

function ProjectBrowser({ active, initialOpenUrl, initialOpenRequest, api, operatorId = "operator", projectId, scope, scopeLoading = false, onAddKnowledgeUrl, onAskNebula, onAttachContext, assistantRuntimeLabel, onAskSelection, onContinueConversation, onOpenFiles, onScopeUpdated, onUploadEvidence, repeaterDraftStore, openedLinkedUrlRef }: WorkbenchBrowserProps & CarriedBrowserState) {
  const [searchParams, setSearchParams] = useSearchParams();
  const confirm = useConfirmation();
  const dialogOpen = useDialogOpen();
  const { activityOpen, paletteOpen, settingLensOpen, sidebarCollapsed } = useChrome();
  const desktop = isTauriRuntime();
  const [deviceId, setDeviceId] = useState<string | undefined>(desktop ? undefined : "paired-browser");
  const [tabs, setTabs] = useState<BrowserTab[]>(() => [blankTab()]);
  const [activeId, setActiveId] = useState(() => tabs[0].id);
  // A tab opened on this device is not Core's embedded desktop tab. In
  // particular, restoring desktop history must never replace unsent input.
  const [deviceAddressDraft, setDeviceAddressDraft] = useState<{ projectId: string; address: string; url?: string }>();
  const [capabilities, setCapabilities] = useState<BrowserCapabilities>();
  const [notice, setNotice] = useState<BrowserNotice>();
  const [error, setError] = useState<string>();
  useEffect(() => { if (desktop) void desktopDeviceId().then(setDeviceId).catch((caught) => {
    void logCaughtDiagnostic("interface.security_browser.device_identity_unavailable", "The desktop browser identity could not be loaded.", caught, "workbench_browser");
    setError("This desktop's Browser identity is unavailable. Retry after restoring access to the protected app configuration.");
  }); }, [desktop]);
  const [addingKnowledge, setAddingKnowledge] = useState(false);
  const addingScopeRef = useRef(false);
  const [capturingContext, setCapturingContext] = useState(false);
  const [selectionContext, setSelectionContext] = useState<NebulaDraftRequest>();
  const [selectionPreview, setSelectionPreview] = useState("");
  const [selectionQuestion, setSelectionQuestion] = useState("");
  const [selectionAnswer, setSelectionAnswer] = useState("");
  const [selectionSessionId, setSelectionSessionId] = useState<string>();
  const [selectionAskState, setSelectionAskState] = useState<"idle" | "sending" | "complete" | "failed">("idle");
  const [selectionAskError, setSelectionAskError] = useState<string>();
  const selectionAbortRef = useRef<AbortController | undefined>(undefined);
  const [workspace, setWorkspace] = useState<SecurityBrowserWorkspace>();
  const [workspaceLoading, setWorkspaceLoading] = useState(true);
  const [sessionHydrated, setSessionHydrated] = useState(false);
  // A failed load of the saved research state, apart from a failed action on it.
  const [workspaceError, setWorkspaceError] = useState<string>();
  const [researchError, setResearchError] = useState<string>();
  const [startingActionId, setStartingActionId] = useState<string>();
  const [nativeScopeSignals, setNativeScopeSignals] = useState<Record<string, string | null>>({});
  const [sessionId, setSessionId] = useState<string | undefined>(() => searchParams.get("browserSession") ?? undefined);
  const [retiredResearchView] = useState(() => searchParams.has("assessment") || searchParams.has("candidate") || ["intruder", "automate"].includes(searchParams.get("tool") ?? searchParams.get("browserTool") ?? ""));
  const [researchOpen, setResearchOpen] = useState(retiredResearchView);
  const [researchPanelWidth, setResearchPanelWidth] = useState<number>();
  const browserRootRef = useRef<HTMLDivElement>(null);
  const [browserPanelWidth, setBrowserPanelWidth] = useState(0);
  useLayoutEffect(() => {
    const root = browserRootRef.current;
    if (!root) return;
    const measure = () => setBrowserPanelWidth(root.getBoundingClientRect().width);
    const observer = new ResizeObserver(measure);
    observer.observe(root);
    measure();
    return () => observer.disconnect();
  }, [desktop]);
  useEffect(() => {
    const warn = (event: BeforeUnloadEvent) => {
      if ([...repeaterDraftStore.current.values()].some((entry) => Object.values(entry.drafts).some((draft) => JSON.stringify([draft.name, draft.method, draft.url, draft.headers, draft.body]) !== draft.baseline))) {
        event.preventDefault(); event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, []);
  const [interceptionUpdating, setInterceptionUpdating] = useState(false);
  const [researchView, setResearchView] = useState<ResearchView>(() => normalizedResearchView(searchParams.get("tool") ?? searchParams.get("browserTool")));
  const [selectedExchangeIds, setSelectedExchangeIds] = useState<string[]>(() => searchParams.get("browserExchange") ? [searchParams.get("browserExchange")!] : []);
  const [identityName, setIdentityName] = useState("");
  const [identityBusy, setIdentityBusy] = useState(false);
  const [replayExchange, setReplayExchange] = useState<SecurityBrowserExchange>();
  const [replayMethod, setReplayMethod] = useState("GET");
  const [replayUrl, setReplayUrl] = useState("");
  const [replayHeaders, setReplayHeaders] = useState("{}");
  const [replayBody, setReplayBody] = useState("");
  const [replayBusy, setReplayBusy] = useState(false);
  const [upstreamProxyEnabledDraft, setUpstreamProxyEnabledDraft] = useState(false);
  const [upstreamProxyUrlDraft, setUpstreamProxyUrlDraft] = useState("");
  const [upstreamProxyCredentialRefDraft, setUpstreamProxyCredentialRefDraft] = useState("");
  const [caStatus, setCaStatus] = useState<import("../api/workbenchBrowser").BrowserCaStatus>();
  const [caTrustAcknowledged, setCaTrustAcknowledged] = useState(false);
  const [automationStatus, setAutomationStatus] = useState<SecurityBrowserAutomationStatus>();
  const [automationFormOpen, setAutomationFormOpen] = useState(false);

  useEffect(() => {
    if (!active) return;
    const current = new URLSearchParams(window.location.search);
    // The Browser owns only its nested URL fields. Checking the live location
    // prevents a stale active render from writing after Workbench has moved to
    // another view, while avoiding stale-hook races when Browser is entered.
    if (current.get("view") !== "browser") return;
    const next = new URLSearchParams(current);
    next.set("tool", researchView);
    next.delete("browserTool");
    if (sessionId) next.set("browserSession", sessionId); else next.delete("browserSession");
    if (activeId) next.set("browserTab", activeId); else next.delete("browserTab");
    if (next.toString() !== current.toString()) setSearchParams(next, { replace: true });
  }, [active, activeId, researchView, searchParams, sessionId, setSearchParams]);
  const [automationBusy, setAutomationBusy] = useState(false);
  const [automationProviders, setAutomationProviders] = useState<ProviderHealth[]>([]);
  const [automationHarnesses, setAutomationHarnesses] = useState<HarnessProfile[]>([]);
  const [automationRuntimeKey, setAutomationRuntimeKey] = useState("");
  const [automationModel, setAutomationModel] = useState("");
  const [automationTarget, setAutomationTarget] = useState("");
  const [automationRisks, setAutomationRisks] = useState<string[]>(["passive", "network_action", "credential_use"]);
  const [automationCredentialRefs, setAutomationCredentialRefs] = useState("");
  const [automationDuration, setAutomationDuration] = useState("30");
  const [automationMaxCommands, setAutomationMaxCommands] = useState("100");
  const [automationMaxRequests, setAutomationMaxRequests] = useState("1000");
  const toolbarRef = useRef<HTMLDivElement>(null);
  const surfaceRef = useRef<HTMLDivElement>(null);
  const tabsRef = useRef(tabs);
  const activeRef = useRef(activeId);
  const captureRef = useRef<{ requestId: string; tabId: string; purpose: "assistant" | "evidence" | "selection" } | undefined>(undefined);
  const hydratedProjectRef = useRef<string | undefined>(undefined);
  const websocketExchangeRef = useRef(new Map<string, Promise<SecurityBrowserExchange>>());
  const actionExecutionRef = useRef(new Map<string, import("../api/types").SecurityBrowserAction>());
  const addressDraftRef = useRef(new Map<string, string>());
  const scopeRef = useRef(scope);
  tabsRef.current = tabs;
  activeRef.current = activeId;
  scopeRef.current = scope;

  useEffect(() => () => selectionAbortRef.current?.abort(), []);
  const closedRef = useRef(false);
  useEffect(() => { closedRef.current = false; return () => { closedRef.current = true; }; }, []);

  const activeSession = workspace?.sessions.find((session) => session.id === sessionId)
    ?? workspace?.sessions.find((session) => session.status === "active")
    ?? workspace?.sessions[0];
  const activeIdentity = workspace?.identities.find((identity) => identity.id === activeSession?.identityId);
  const interceptionActive = !!activeSession?.proxyEnabled && !!activeSession?.interceptionEnabled;

  useEffect(() => {
    if (!activeSession) return;
    setUpstreamProxyEnabledDraft(activeSession.upstreamProxyEnabled);
    setUpstreamProxyUrlDraft(activeSession.upstreamProxyUrl ?? "");
    setUpstreamProxyCredentialRefDraft(activeSession.upstreamProxyCredentialRef ?? "");
  }, [activeSession?.id]);

  const activeTab = tabs.find((tab) => tab.id === activeId) ?? tabs[0];
  const deviceAddress = deviceAddressDraft?.projectId === projectId ? deviceAddressDraft : activeTab;
  const automationTargetOptions = useMemo(() => Array.from(new Set([
    ...(activeTab?.url && evaluateBrowserScope(activeTab.url, scope).state === "in_scope" ? [activeTab.url] : []),
    ...(scope?.allowedUrls ?? []),
    ...(scope?.allowedDomains ?? []).map((domain) => `https://${domain}/`),
  ].filter(Boolean))), [activeTab?.url, scope]);
  const automationRuntimes = useMemo(
    () => aiRuntimeOptions(automationProviders, automationHarnesses),
    [automationHarnesses, automationProviders],
  );
  const selectedAutomationRuntime = automationRuntimes.find((runtime) => runtime.key === automationRuntimeKey);
  const activeAutomationLease = automationStatus?.leases.find((lease) => lease.sessionId === activeSession?.id && lease.status === "active");
  const scopeDecision = scopeLoading
    ? { state: "unknown" as const, label: "Checking scope", detail: "Loading the durable Project scope." }
    : evaluateBrowserScope(desktop ? activeTab?.url : deviceAddress?.url, scope);
  // A saved proxy block describes the policy that was active when it happened.
  // Do not turn traffic from an older Project revision into a current warning.
  const savedScopeSignal = scope && workspace?.traffic.slice().sort((a, b) => b.startedAt.localeCompare(a.startedAt)).find(item =>
    item.sessionId === activeSession?.id && item.scopePolicyRevision === scope.revision && proxyScopeSignal(item) !== undefined);
  const nativeScopeError = activeSession && Object.hasOwn(nativeScopeSignals, activeSession.id)
    ? nativeScopeSignals[activeSession.id]
    : savedScopeSignal ? proxyScopeSignal(savedScopeSignal) : undefined;
  const scopeBadge = browserScopeStatus(scopeDecision, nativeScopeError);
  const compactResearch = browserPanelWidth === 0 || browserPanelWidth <= 1100;
  const researchCoversBrowser = researchOpen && compactResearch;
  const browserVisible = desktop && active && !researchCoversBrowser && !activityOpen && !paletteOpen && !settingLensOpen && !dialogOpen
    && (sidebarCollapsed || !window.matchMedia("(max-width: 760px)").matches);

  const bounds = useCallback((): BrowserBounds | undefined => {
    const surface = surfaceRef.current;
    if (!surface) return undefined;
    const rect = visibleSurfaceRect(surface);
    // Native webviews and the DOM can round fractional high-DPI coordinates in opposite
    // directions. Keep every native edge inside the CSS surface so the page can never bleed
    // upward over the address bar (or outside another clipped ancestor) by a device pixel.
    const occlusions = Array.from(document.querySelectorAll<HTMLElement>("[data-ask-nebula-popup]"))
      .map((popup) => popup.getBoundingClientRect())
      .filter((popup) => popup.width > 0 && popup.height > 0)
      .map((popup) => ({ x: popup.left, y: popup.top, width: popup.width, height: popup.height }));
    const visible = largestUnoccludedBrowserRect(
      { x: rect.left, y: Math.max(0, rect.top, toolbarRef.current?.getBoundingClientRect().bottom ?? rect.top), width: rect.width, height: rect.bottom - Math.max(0, rect.top, toolbarRef.current?.getBoundingClientRect().bottom ?? rect.top) },
      occlusions,
    );
    const x = snapInsideStart(visible.x);
    const toolbarBottom = toolbarRef.current?.getBoundingClientRect().bottom ?? rect.top;
    const y = snapInsideStart(Math.max(visible.y, toolbarBottom));
    const right = snapInsideEnd(visible.x + visible.width);
    const bottom = snapInsideEnd(visible.y + visible.height);
    if (right - x < 1 || bottom - y < 1) return undefined;
    return { x, y, width: right - x, height: bottom - y };
  }, []);

  const updateTab = useCallback((id: string, change: Partial<BrowserTab>) => {
    const next = tabsRef.current.map((tab) => tab.id === id ? { ...tab, ...change } : tab);
    tabsRef.current = next;
    setTabs(next);
  }, []);

  const addPageToScope = useCallback(async (request: BrowserScopeRequestEvent) => {
    if (request.projectId !== projectId) return;
    if (request.state !== "ready") {
      setError(request.detail ?? "The page changed. Right-click the current page and try Add to scope again.");
      return;
    }
    const tab = tabsRef.current.find((item) => item.id === request.tabId);
    if (!tab?.created || !tab.url || new URL(tab.url).href !== new URL(request.url).href) {
      setError("The page changed after the context menu opened. Right-click the current page and try again.");
      return;
    }
    const currentScope = scopeRef.current;
    if (!currentScope) {
      setError("Project scope is unavailable. Reconnect to Core, then right-click the page and try again.");
      return;
    }
    if (currentScope.bypassPermissions || currentScope.allowAllTargets || evaluateBrowserScope(request.url, currentScope).state === "in_scope") {
      setNotice({ kind: "info", message: `${new URL(request.url).origin} is already in Project scope.` });
      setError(undefined);
      return;
    }
    const addition = buildBrowserScopeAddition(request.url, currentScope);
    if (!addition.changed) {
      setError("This target is already listed, but the Project scope is inactive. Review its time window in Settings.");
      return;
    }
    const approved = await confirm({
      title: `Add ${addition.origin} to scope?`,
      message: <>
        Nebula will add this exact HTTP(S) origin to URL-only browser scope revision {currentScope.revision}. This authorizes every path on the same scheme, host, and port, but does not by itself authorize shell networking.
        {addition.addsPort && <> Because the current allowlist excludes port <code>{addition.port}</code>, this also adds that port for every currently scoped target.</>}
      </>,
      confirmLabel: "Add to scope",
      tone: "danger",
    });
    if (!approved || addingScopeRef.current) return;
    addingScopeRef.current = true;
    setError(undefined);
    setNotice(undefined);
    try {
      const latestTab = tabsRef.current.find((item) => item.id === request.tabId);
      if (!latestTab?.url || new URL(latestTab.url).href !== new URL(request.url).href) {
        throw new Error("The page changed before scope was saved. Right-click the current page and try again.");
      }
      const updated = await api.updateEngagementScope(projectId, {
        ...addition.update,
        expectedRevision: currentScope.revision,
      });
      scopeRef.current = updated;
      onScopeUpdated(updated);
      setNotice({ kind: "info", message: `${addition.origin} was added to Project scope revision ${updated.revision}.` });
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.scope_add_failed", "A browser origin could not be added to Project scope.", caught, "workbench_browser");
      try {
        const latest = await api.getEngagementScope(projectId);
        if (latest.revision !== currentScope.revision) {
          scopeRef.current = latest;
          onScopeUpdated(latest);
          setError("Project scope changed before this addition could be saved. The latest revision is loaded; right-click the page and review Add to scope again.");
        } else {
          setError(`${errorMessage(caught)} Project scope was not changed; right-click the page to retry.`);
        }
      } catch (refreshCaught) {
        void logCaughtDiagnostic("interface.workbench_browser.scope_refresh_failed", "Project scope could not be refreshed after an Add to scope conflict.", refreshCaught, "workbench_browser");
        setError(`${errorMessage(caught)} Project scope was not changed. Reconnect to Core, then right-click the page to retry.`);
      }
    } finally {
      addingScopeRef.current = false;
    }
  }, [api, confirm, onScopeUpdated, projectId]);

  const openAddress = useCallback(async (id: string, input: string) => {
    setError(undefined);
    let url: string;
    try { url = normalizeBrowserInput(input); }
    catch (caught) {
      // diagnostic-expected: local operator input validation is presented inline.
      setError(errorMessage(caught)); return false;
    }
    const navigationScope = evaluateBrowserScope(url, scope);
    if (navigationScope.state !== "in_scope") {
      setError(`Nebula blocked this navigation because the target is not confirmed in Project scope. ${navigationScope.detail}`);
      return false;
    }
    const tab = tabsRef.current.find((item) => item.id === id);
    const nextBounds = bounds();
    if (!tab) {
      setError("The selected browser tab changed before navigation. Select the tab and try again.");
      return false;
    }
    if (!nextBounds) {
      setError("The embedded browser surface is not visible yet. Restore the Browser panel and try again.");
      return false;
    }
    updateTab(id, { address: url, url, loading: true, error: undefined });
    try {
      if (!activeSession) throw new Error("The durable browser session is unavailable.");
      const currentScope = await api.getEngagementScope(projectId);
      onScopeUpdated?.(currentScope);
      const currentDecision = evaluateBrowserScope(url, currentScope);
      if (currentDecision.state !== "in_scope") throw new Error(`Navigation blocked. ${currentDecision.detail}`);
      const durableTabs = tabsRef.current.map((item, position) => {
        const nextUrl = item.id === id ? url : item.url;
        const decision = evaluateBrowserScope(nextUrl, currentScope);
        return {
          id: item.id,
          url: nextUrl,
          title: item.title,
          position,
          lastScopeState: decision.state,
          lastScopeRevision: decision.revision,
        };
      });
      if (!deviceId) throw new Error("The stable desktop Browser identity is still loading.");
      const persistedSession = await api.syncSecurityBrowserSession(activeSession, durableTabs, id, deviceId);
      setWorkspace((current) => current ? {
        ...current,
        sessions: current.sessions.map((session) => session.id === persistedSession.id ? persistedSession : session),
      } : current);
      if (persistedSession.proxyEnabled && persistedSession.interceptionEnabled) {
        await waitForBrowserInterceptListener();
      }
      // A page opened now would cover the project that replaced this browser.
      if (closedRef.current) return false;
      if (tab.created) {
        if (persistedSession.proxyEnabled) {
          await workbenchBrowser.applyProxyScope(projectId, persistedSession.id, currentScope);
          setNativeScopeSignals(current => ({...current, [persistedSession.id]: null}));
        }
        await workbenchBrowser.navigate(id, projectId, url);
      }
      else {
        if (!activeIdentity) throw new Error("Select a healthy browser identity before opening a page.");
        // A document reload can restore the durable tab ID before the previous
        // WebView's unload cleanup has completed. Close that native identity
        // explicitly so browser_create_tab cannot mistake a stale tab for the
        // newly requested proxied navigation.
        await workbenchBrowser.close(id, projectId).catch((caught) => {
          if (!/no longer open/i.test(errorMessage(caught))) throw caught;
        });
        if (closedRef.current) return false;
        await workbenchBrowser.create(
          id,
          projectId,
          activeIdentity.storagePartition,
          persistedSession.id,
          persistedSession.proxyEnabled,
          url,
          nextBounds,
          {
            enabled: persistedSession.upstreamProxyEnabled,
            url: persistedSession.upstreamProxyUrl,
            credentialRef: persistedSession.upstreamProxyCredentialRef,
          },
          persistedSession.captureMode === "bodies",
          persistedSession.proxyEnabled && persistedSession.interceptionEnabled,
          currentScope,
        );
        if (closedRef.current) {
          await workbenchBrowser.close(id, projectId);
          return false;
        }
        if (persistedSession.proxyEnabled) setNativeScopeSignals(current => ({...current, [persistedSession.id]: null}));
        updateTab(id, { created: true });
      }
      return true;
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.navigation_failed", "The embedded browser could not navigate.", caught, "workbench_browser");
      updateTab(id, { loading: false, error: errorMessage(caught) });
      return false;
    }
  }, [activeIdentity, activeSession, api, bounds, deviceId, onScopeUpdated, projectId, scope, updateTab]);

  useEffect(() => {
    if (!desktop || !active || !initialOpenUrl || !sessionHydrated || scopeLoading || !deviceId || !activeSession || !activeIdentity || !activeTab) return;
    const request = `${initialOpenUrl}:${initialOpenRequest ?? ""}`;
    if (openedLinkedUrlRef.current === request) return;
    openedLinkedUrlRef.current = request;
    void openAddress(activeTab.id, initialOpenUrl);
  }, [active, activeIdentity, activeSession, activeTab, desktop, deviceId, initialOpenRequest, initialOpenUrl, openAddress, scopeLoading, sessionHydrated]);

  const addTab = useCallback((url?: string) => {
    if (tabsRef.current.length >= MAX_TABS) {
      setError(`A Project may have at most ${MAX_TABS} browser tabs.`);
      return;
    }
    const tab = blankTab();
    if (url) { tab.address = url; tab.url = url; }
    setTabs((current) => [...current, tab]);
    setActiveId(tab.id);
    if (url) requestAnimationFrame(() => void openAddress(tab.id, url));
  }, [openAddress]);

  const closeTab = useCallback(async (id: string) => {
    const tab = tabsRef.current.find((item) => item.id === id);
    if (tab?.created) {
      try { await workbenchBrowser.close(id, projectId); }
      catch (caught) { void logCaughtDiagnostic("interface.workbench_browser.close_failed", "An embedded browser tab could not close.", caught, "workbench_browser"); }
    }
    if (captureRef.current?.tabId === id) {
      captureRef.current = undefined;
      setCapturingContext(false);
    }
    setTabs((current) => {
      const index = current.findIndex((item) => item.id === id);
      const remaining = current.filter((item) => item.id !== id);
      const next = remaining.length ? remaining : [blankTab()];
      if (activeRef.current === id) setActiveId(next[Math.min(index, next.length - 1)].id);
      return next;
    });
  }, [projectId]);

  useEffect(() => {
    if (!desktop) return;
    void workbenchBrowser.capabilities().then(setCapabilities).catch((caught) => {
      void logCaughtDiagnostic("interface.workbench_browser.capabilities_failed", "Browser capabilities could not be read.", caught, "workbench_browser");
      setError(errorMessage(caught));
    });
  }, [desktop]);

  useEffect(() => {
    if (!desktop || !capabilities?.interceptionProxy || typeof workbenchBrowser.proxyCaStatus !== "function") return;
    let disposed = false;
    void workbenchBrowser.proxyCaStatus(projectId).then((status) => {
      if (!disposed) setCaStatus(status);
    }).catch((caught) => {
      void logCaughtDiagnostic("interface.security_browser.proxy_ca_status_failed", "The Project browser CA status could not be read.", caught, "workbench_browser");
    });
    return () => { disposed = true; };
  }, [capabilities?.interceptionProxy, desktop, projectId]);

  const refreshWorkspace = useCallback(async () => {
    setWorkspaceError(undefined);
    try {
      const next = await api.getSecurityBrowserWorkspace(projectId);
      setWorkspace(next);
      setSessionId((current) => next.sessions.some((session) => session.id === current)
        ? current
        : next.sessions.find((session) => session.status === "active")?.id ?? next.sessions[0]?.id);
      return next;
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.workspace_load_failed", "The durable browser research workspace could not be loaded.", caught, "workbench_browser");
      setWorkspaceError(errorMessage(caught));
      return undefined;
    } finally {
      setWorkspaceLoading(false);
    }
  }, [api, projectId]);

  const refreshAutomationStatus = useCallback(async () => {
    if (typeof api.getSecurityBrowserAutomation !== "function") return undefined;
    try {
      const next = await api.getSecurityBrowserAutomation(projectId);
      setAutomationStatus(next);
      return next;
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.automation_status_failed", "Autonomous browser status could not be refreshed.", caught, "workbench_browser");
      return undefined;
    }
  }, [api, projectId]);

  const startAutonomousRun = async (event: FormEvent) => {
    event.preventDefault();
    if (automationBusy || !activeSession || !activeIdentity || !activeTab?.created) return;
    if (!deviceId || activeSession.deviceOwner !== deviceId) {
      setResearchError("This desktop browser is not paired to the selected session yet. Keep the session open, then retry after its device owner is saved.");
      return;
    }
    const target = automationTarget.trim() || activeTab.url || "";
    const targetDecision = evaluateBrowserScope(target, scope);
    if (targetDecision.state !== "in_scope") {
      setResearchError(`The autonomous run was not started because its target is not in Project scope. ${targetDecision.detail}`);
      return;
    }
    const runtime = selectedAutomationRuntime;
    const model = automationModel.trim() || runtime?.defaultModel || runtime?.models[0] || "";
    if (!runtime || !model) {
      setResearchError("Choose a healthy provider or harness and model before starting the autonomous web test.");
      return;
    }
    const credentialRefs = automationCredentialRefs.split(",").map((value) => value.trim()).filter(Boolean);
    if (automationRisks.includes("credential_use") && !credentialRefs.length) {
      setResearchError("Credential use is selected, but no credential reference was supplied. Enter an existing vault reference; never enter the secret itself.");
      return;
    }
    const durationMinutes = integerBudget(automationDuration);
    const maxCommands = integerBudget(automationMaxCommands);
    const maxRequests = integerBudget(automationMaxRequests);
    if (!Number.isInteger(durationMinutes) || durationMinutes < 1 || durationMinutes > 60) {
      setResearchError("Duration must be a whole number of minutes from 1 through 60.");
      return;
    }
    if (!Number.isInteger(maxCommands) || maxCommands < 1 || maxCommands > 100) {
      setResearchError("Tool-call budget must be a whole number from 1 through 100.");
      return;
    }
    if (!Number.isInteger(maxRequests) || maxRequests < 1 || maxRequests > 1_000_000) {
      setResearchError("Request budget must be a whole number from 1 through 1000000.");
      return;
    }
    setAutomationBusy(true);
    setResearchError(undefined);
    try {
      const run = await api.createMission({
        engagementId: projectId,
        name: "Browser automation",
        objective: `Work with the browser at ${target} using the operator’s instructions`,
        backend: runtime.kind === "harness" ? "harness" : "native",
        providerId: runtime.kind === "provider" ? runtime.id : undefined,
        harnessProfileId: runtime.kind === "harness" ? runtime.id : undefined,
        model,
        maxDurationSeconds: durationMinutes * 60,
        maxToolCalls: maxCommands,
        maxConcurrency: 1,
        browserAutonomy: {
          sessionId: activeSession.id,
          targets: [target],
          allowedRiskClasses: automationRisks,
          credentialRefs,
          durationSeconds: durationMinutes * 60,
          maxCommands,
          maxRequests,
          maxBodyBytes: 1_048_576,
        },
      });
      setAutomationFormOpen(false);
      setNotice({ kind: "info", message: `Autonomous browser test ${run.id.slice(0, 12)} started. It remains active if this Browser panel is closed.` });
      await refreshAutomationStatus();
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.automation_start_failed", "The autonomous browser test could not be started.", caught, "workbench_browser");
      setResearchError(`${errorMessage(caught)} No browser lease was started.`);
    } finally {
      setAutomationBusy(false);
    }
  };

  useEffect(() => {
    if (!automationTarget && automationTargetOptions[0]) setAutomationTarget(automationTargetOptions[0]);
  }, [automationTarget, automationTargetOptions]);

  useEffect(() => {
    if (!desktop || !researchOpen || typeof api.listProviders !== "function") return;
    let disposed = false;
    void Promise.all([api.listProviders(), api.listHarnesses()]).then(([page, harnesses]) => {
      if (disposed) return;
      const available = page.items.filter((provider) => provider.enabled && !provider.hold && provider.state !== "offline" && provider.state !== "unconfigured");
      setAutomationProviders(available);
      const availableHarnesses = harnesses.filter((harness) => harness.enabled && !harness.hold && harness.models.length > 0);
      setAutomationHarnesses(availableHarnesses);
      const options = aiRuntimeOptions(available, availableHarnesses);
      setAutomationRuntimeKey((current) => options.some((runtime) => runtime.key === current) ? current : options[0]?.key ?? "");
    }).catch((caught) => {
      void logCaughtDiagnostic("interface.security_browser.automation_provider_load_failed", "Model providers could not be loaded for the autonomous browser form.", caught, "workbench_browser");
    });
    return () => { disposed = true; };
  }, [api, desktop, researchOpen]);

  useEffect(() => {
    if (!selectedAutomationRuntime) return;
    const defaultModel = selectedAutomationRuntime.defaultModel || selectedAutomationRuntime.models[0] || "";
    if (!automationModel || !selectedAutomationRuntime.models.includes(automationModel)) setAutomationModel(defaultModel);
  }, [automationModel, selectedAutomationRuntime]);

  useEffect(() => {
    setWorkspace(undefined);
    setWorkspaceLoading(true);
    setSessionHydrated(false);
    setWorkspaceError(undefined);
    setResearchError(undefined);
    setSessionId(undefined);
    hydratedProjectRef.current = undefined;
    void refreshWorkspace();
  }, [refreshWorkspace]);

  useEffect(() => {
    if (!desktop || !active || !activeSession || !deviceId) return;
    let disposed = false;
    let handling = false;
    const process = async () => {
      if (handling || disposed) return;
      handling = true;
      try {
        const next = await api.getSecurityBrowserWorkspace(projectId);
        if (disposed) return;
        const queued = next.handoffs.find((handoff) => handoff.sessionId === activeSession.id && handoff.status === "queued");
        if (!queued) return;
        setWorkspace(next);
        const claimed = await api.claimSecurityBrowserHandoff(queued, deviceId);
        try {
          if (claimed.command === "focus_tab") {
            const target = tabsRef.current.find((tab) => tab.id === claimed.tabId);
            if (!target) throw new Error("The requested durable tab is not available on this desktop.");
            setActiveId(target.id);
          } else {
            if (!claimed.url) throw new Error("The navigation handoff has no URL.");
            let target = tabsRef.current.find((tab) => tab.id === claimed.tabId);
            if (!target) {
              target = blankTab();
              setTabs((current) => [...current, target!].slice(0, MAX_TABS));
            }
            setActiveId(target.id);
            if (!await openAddress(target.id, claimed.url)) throw new Error("The desktop browser could not complete the queued navigation.");
          }
          await api.finishSecurityBrowserHandoff(claimed, "complete", undefined, deviceId);
          setNotice({ kind: "info", message: "Paired-device browser handoff completed on this desktop." });
        } catch (caught) {
          void logCaughtDiagnostic("interface.security_browser.handoff_execution_failed", "A claimed browser handoff could not be completed.", caught, "workbench_browser");
          await api.finishSecurityBrowserHandoff(claimed, "failed", errorMessage(caught), deviceId).catch((receiptCaught) => {
            void logCaughtDiagnostic("interface.security_browser.handoff_receipt_failed", "A failed browser handoff could not be recorded.", receiptCaught, "workbench_browser");
          });
          setResearchError(errorMessage(caught));
        }
        await refreshWorkspace();
      } catch (caught) {
        void logCaughtDiagnostic("interface.security_browser.handoff_poll_failed", "Browser handoffs could not be synchronized.", caught, "workbench_browser");
      } finally {
        handling = false;
      }
    };
    void process();
    const timer = window.setInterval(() => void process(), 3000);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [active, activeSession, api, desktop, deviceId, openAddress, projectId, refreshWorkspace]);

  useEffect(() => {
    if (!activeSession || hydratedProjectRef.current === `${projectId}:${activeSession.id}`) return;
    hydratedProjectRef.current = `${projectId}:${activeSession.id}`;
    const restored = activeSession.tabs.length
      ? activeSession.tabs.map((tab) => ({
          id: tab.id,
          address: tab.url ?? "",
          url: tab.url,
          title: tab.title,
          loading: false,
          created: false,
        }))
      : [blankTab()];
    setTabs(restored);
    const requestedTabId = searchParams.get("browserTab");
    setActiveId(requestedTabId && restored.some((tab) => tab.id === requestedTabId)
      ? requestedTabId
      : activeSession.activeTabId && restored.some((tab) => tab.id === activeSession.activeTabId)
        ? activeSession.activeTabId
        : restored[0].id);
    setSessionHydrated(true);
  }, [activeSession, projectId, searchParams]);

  useEffect(() => {
    selectionAbortRef.current?.abort();
    selectionAbortRef.current = undefined;
    const next = blankTab();
    setTabs([next]);
    setActiveId(next.id);
    setDeviceAddressDraft(undefined);
    setNotice(undefined);
    setError(undefined);
    captureRef.current = undefined;
    setCapturingContext(false);
    setSelectionContext(undefined);
    setSelectionPreview("");
    setSelectionQuestion("");
    setSelectionAnswer("");
    setSelectionSessionId(undefined);
    setSelectionAskState("idle");
    setSelectionAskError(undefined);
  }, [projectId]);

  // The native listeners are registered once per desktop project. Everything
  // they need from the current render is read through this ref: re-running the
  // effect for each new callback identity or session object unlistened
  // synchronously while the replacements were still registering, and a capture
  // reply, download or traffic event emitted in that window was lost.
  const listenerContextRef = useRef({ activeIdentity, activeSession, addPageToScope, addTab, api, confirm, onAskNebula, onAttachContext, onUploadEvidence, operatorId, updateTab });
  listenerContextRef.current = { activeIdentity, activeSession, addPageToScope, addTab, api, confirm, onAskNebula, onAttachContext, onUploadEvidence, operatorId, updateTab };

  useEffect(() => {
    if (!desktop) return;
    let disposed = false;
    const stops: Array<() => void> = [];
    void Promise.all([
      listen<BrowserPageEvent>("nebula-browser-page", ({ payload }) => {
        if (payload.state === "new_tab") { listenerContextRef.current.addTab(payload.url); return; }
        if (payload.state === "blocked") { setError(payload.detail ?? "The navigation was blocked."); return; }
        if (payload.state === "title") { if (payload.title) listenerContextRef.current.updateTab(payload.tabId, { title: payload.title }); return; }
        listenerContextRef.current.updateTab(payload.tabId, { url: payload.url, address: payload.url, loading: payload.state === "loading", error: undefined });
      }),
      listen<BrowserScopeRequestEvent>("nebula-browser-scope-request", ({ payload }) => {
        void listenerContextRef.current.addPageToScope(payload);
      }),
      listen<BrowserSelectionRequestEvent>("nebula-browser-selection-request", ({ payload }) => {
        if (payload.projectId !== projectId || captureRef.current) return;
        const tab = tabsRef.current.find((item) => item.id === payload.tabId);
        if (!tab?.created || !tab.url) return;
        try {
          if (new URL(tab.url).href !== new URL(payload.url).href) return;
        } catch {
          // diagnostic-expected: malformed or stale native page provenance fails closed before capture.
          return;
        }
        const decision = evaluateBrowserScope(payload.url, scopeRef.current);
        if (decision.state !== "in_scope") {
          setError(`Nebula can answer about selections only on a page confirmed in scope. ${decision.detail}`);
          return;
        }
        const requestId = `selection-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`.replace(/[^a-zA-Z0-9_-]/g, "-");
        captureRef.current = { requestId, tabId: payload.tabId, purpose: "selection" };
        setCapturingContext(true);
        setError(undefined);
        void workbenchBrowser.captureContext(payload.tabId, projectId, requestId).catch((caught) => {
          captureRef.current = undefined;
          setCapturingContext(false);
          void logCaughtDiagnostic("interface.workbench_browser.selection_capture_failed", "Selected browser text could not be prepared for Nebula.", caught, "workbench_browser");
          setError(`${errorMessage(caught)} Select the text again and retry.`);
        });
      }),
      listen<BrowserDownloadEvent>("nebula-browser-download", ({ payload }) => {
        if (payload.state !== "ready" || !payload.downloadId || !payload.filename) {
          setError(payload.detail ?? "The website download failed.");
          if (payload.state === "rejected") listenerContextRef.current.updateTab(payload.tabId, { created: false, loading: false });
          return;
        }
        void (async () => {
          try {
            let result = await workbenchBrowser.importDownload(payload.downloadId!, projectId, false);
            if (result.state === "conflict") {
              const replace = await listenerContextRef.current.confirm({ title: `Replace ${payload.filename}?`, message: <>A file with this name already exists in Project Files. Replace it with the website download?</>, confirmLabel: "Replace file", tone: "danger" });
              if (!replace) { await workbenchBrowser.discardDownload(payload.downloadId!, projectId); setNotice({ kind: "info", message: `${payload.filename} was discarded.` }); return; }
              result = await workbenchBrowser.importDownload(payload.downloadId!, projectId, true);
            }
            setNotice({ kind: "download", message: `${result.overwritten ? "Replaced" : "Downloaded"} ${result.path} in Project Files.` });
          } catch (caught) {
            void logCaughtDiagnostic("interface.workbench_browser.download_import_failed", "A website download could not be imported into Project Files.", caught, "workbench_browser");
            setError(errorMessage(caught));
          }
        })();
      }),
      listen<BrowserContextEvent>("nebula-browser-context", ({ payload }) => {
        const pending = captureRef.current;
        if (!pending || pending.requestId !== payload.requestId || pending.tabId !== payload.tabId) return;
        captureRef.current = undefined;
        setCapturingContext(false);
        const { activeIdentity, activeSession, onAskNebula, onAttachContext, onUploadEvidence, operatorId } = listenerContextRef.current;
        if (payload.state !== "ready" || !payload.context) {
          setError(payload.detail ?? "The live page context could not be captured. Reload the page and try again.");
          return;
        }
        const decision = evaluateBrowserScope(payload.context.url, scopeRef.current);
        if (decision.state !== "in_scope") {
          setError(`Nebula did not prepare this capture because the final page is not confirmed in scope. ${decision.detail}`);
          return;
        }
        let hostname = "page";
        try { hostname = new URL(payload.context.url).hostname; }
        catch {
          // diagnostic-expected: the desktop boundary already validates capture provenance; retain the safe fallback label.
        }
        if (pending.purpose === "selection") {
          const selectedText = payload.context.selectedText.trim();
          if (!selectedText) {
            setError("The selection changed before Nebula could capture it. Select the text again and retry.");
            return;
          }
          const contextText = [
            "LIVE BROWSER SELECTION",
            `URL: ${payload.context.url}`,
            `Title: ${payload.context.title || "Untitled page"}`,
            `Project scope: ${decision.label}${decision.revision ? ` (revision ${decision.revision})` : ""}`,
            "",
            "OPERATOR SELECTION",
            selectedText,
          ].join("\n");
          if (onAttachContext) {
            onAskNebula({ text: contextText, sourceKind: "browser_selection", sourceId: activeSession?.id,
              sourceLabel: `Browser selection · ${payload.context.title || hostname}`.slice(0, 500),
              truncated: payload.context.selectedText.length >= 4_000 });
            return;
          }
          selectionAbortRef.current?.abort();
          selectionAbortRef.current = undefined;
          setSelectionContext({
            text: contextText,
            sourceKind: "browser_selection",
            sourceId: activeSession?.id,
            sourceLabel: `Browser selection · ${payload.context.title || hostname}`.slice(0, 500),
            truncated: payload.context.selectedText.length >= 4_000,
          });
          setSelectionPreview(selectedText);
          setSelectionQuestion("");
          setSelectionAnswer("");
          setSelectionSessionId(undefined);
          setSelectionAskState("idle");
          setSelectionAskError(undefined);
          globalThis.requestAnimationFrame?.(() => document.querySelector<HTMLTextAreaElement>("#browser-selection-question")?.focus());
        } else if (pending.purpose === "assistant") {
          const captured = formatBrowserContextForAssistant(payload.context, decision);
          onAskNebula({
            text: captured.text,
            sourceKind: "browser_page",
            sourceId: activeSession?.id,
            sourceLabel: `Browser · ${payload.context.title || hostname}`.slice(0, 500),
            truncated: captured.truncated,
          });
        } else if (onUploadEvidence && activeSession && activeIdentity) {
          const captured = formatBrowserContextForAssistant(payload.context, decision);
          const capturedAt = new Date().toISOString();
          void onUploadEvidence({
            engagementId: projectId,
            filename: `browser-page-${hostname.replace(/[^a-z0-9.-]/gi, "-")}-${capturedAt.replace(/[:.]/g, "-")}.txt`,
            title: `Browser page · ${payload.context.title || hostname}`,
            evidenceType: "browser-page-capture",
            contentBase64: utf8Base64(captured.text),
            mediaType: "text/plain; charset=utf-8",
            description: "Immutable, scope-checked semantic capture of the live authenticated browser page. Form values and cookies are excluded.",
            source: "security-browser",
            capturedBy: operatorId,
            sourceVersion: "browser-semantic-context-v1",
            sourceContext: {
              project_id: projectId,
              browser_session_id: activeSession.id,
              browser_tab_id: pending.tabId,
              browser_identity_id: activeIdentity.id,
              url: payload.context.url,
              scope_revision: decision.revision,
              captured_at: capturedAt,
              truncated: captured.truncated,
            },
            metadata: { browser_session_id: activeSession.id, browser_identity_id: activeIdentity.id, url: payload.context.url },
          }).then((evidence) => {
            setNotice({ kind: "info", message: `${evidence.title} was preserved as immutable Evidence.` });
          }).catch((caught) => {
            void logCaughtDiagnostic("interface.security_browser.evidence_failed", "The browser page capture could not be preserved.", caught, "workbench_browser");
            setError(errorMessage(caught));
          });
        }
      }),
      listen<BrowserTrafficEvent>("nebula-browser-traffic", ({ payload }) => {
        const signal = proxyScopeSignal(payload);
        if (signal !== undefined) setNativeScopeSignals(current => ({...current, [payload.sessionId]: signal}));
        if (payload.blocked && signal === undefined && payload.sessionId === listenerContextRef.current.activeSession?.id) {
          setError(`Request blocked: ${payload.url}. ${payload.error ?? "Review Project scope and active proxy rules."}`);
        }
        const save = async () => {
          const artifactIds: { requestBodyArtifactId?: string; responseBodyArtifactId?: string } = {};
          for (const [direction, body] of [["request", payload.requestBody], ["response", payload.responseBody]] as const) {
            if (!body) continue;
            try {
              const artifact = await listenerContextRef.current.api.uploadSecurityBrowserBodyArtifact(payload.sessionId, {
                direction,
                contentBase64: body.base64,
                mediaType: body.mediaType,
                truncated: body.truncated,
              });
              if (direction === "request") artifactIds.requestBodyArtifactId = artifact.id;
              else artifactIds.responseBodyArtifactId = artifact.id;
            } catch (caught) {
              void logCaughtDiagnostic("interface.security_browser.body_artifact_failed", "A bounded browser body could not be redacted and stored as an artifact.", caught, "workbench_browser");
              setResearchError(`${errorMessage(caught)} The traffic metadata was retained without the unsafe body.`);
            }
          }
          const exchange = await listenerContextRef.current.api.recordSecurityBrowserTraffic(payload.sessionId, {
            tabId: payload.tabId,
            method: payload.method,
            url: payload.url,
            protocol: payload.protocol,
            statusCode: payload.statusCode,
            requestHeaders: payload.requestHeaders,
            responseHeaders: payload.responseHeaders,
            ...artifactIds,
            requestBytes: payload.requestBytes,
            responseBytes: payload.responseBytes,
            durationMs: payload.durationMs,
            error: payload.error,
            blocked: payload.blocked,
            truncated: Boolean(payload.requestBody?.truncated || payload.responseBody?.truncated),
          });
          setWorkspace((current) => current ? {
            ...current,
            traffic: boundSessionHistory(current.traffic, exchange, MAX_SESSION_TRAFFIC),
          } : current);
        };
        void save().catch((caught) => {
          void logCaughtDiagnostic("interface.security_browser.traffic_persist_failed", "Captured browser traffic could not be persisted.", caught, "workbench_browser");
          setResearchError(`${errorMessage(caught)} Traffic remained local to the native capture event and was not added to the durable timeline.`);
        });
      }),
      listen<BrowserWebSocketFrameEvent>("nebula-browser-websocket-frame", ({ payload }) => {
        const key = `${payload.sessionId}:${payload.tabId}:${payload.url}`;
        let exchangeRequest = websocketExchangeRef.current.get(key);
        if (!exchangeRequest) {
          exchangeRequest = listenerContextRef.current.api.recordSecurityBrowserTraffic(payload.sessionId, {
            tabId: payload.tabId,
            method: "GET",
            url: payload.url.replace(/^ws:/, "http:").replace(/^wss:/, "https:"),
            protocol: "websocket",
            statusCode: 101,
            requestHeaders: {},
            responseHeaders: {},
          });
          websocketExchangeRef.current.set(key, exchangeRequest);
        }
        void exchangeRequest.then((exchange) => listenerContextRef.current.api.recordSecurityBrowserWebSocketFrame(payload.sessionId, {
          exchangeId: exchange.id,
          direction: payload.direction,
          opcode: payload.opcode,
          payloadPreview: payload.payloadPreview,
          payloadSha256: payload.payloadSha256,
          payloadBytes: payload.payloadBytes,
          truncated: payload.truncated,
        }).then((frame) => setWorkspace((current) => current ? {
          ...current,
          traffic: boundSessionHistory(current.traffic, exchange, MAX_SESSION_TRAFFIC),
          frames: boundSessionHistory(current.frames, frame, MAX_SESSION_FRAMES),
        } : current))).catch((caught) => {
          websocketExchangeRef.current.delete(key);
          void logCaughtDiagnostic("interface.security_browser.websocket_persist_failed", "A WebSocket frame could not be persisted.", caught, "workbench_browser");
          setResearchError(`${errorMessage(caught)} The frame was not added to the durable timeline.`);
        });
      }),
      listen<BrowserActionEvent>("nebula-browser-action", ({ payload }) => {
        const executing = actionExecutionRef.current.get(payload.actionId);
        if (!executing) return;
        actionExecutionRef.current.delete(payload.actionId);
        void listenerContextRef.current.api.finishSecurityBrowserAction(executing, {
          state: payload.state,
          result: payload.result,
          error: payload.detail,
        }).then((updated) => setWorkspace((current) => current ? {
          ...current,
          actions: current.actions.map((action) => action.id === updated.id ? updated : action),
        } : current)).catch((caught) => {
          void logCaughtDiagnostic("interface.security_browser.action_receipt_failed", "A browser action receipt could not be persisted.", caught, "workbench_browser");
          setResearchError(`${errorMessage(caught)} The native action result requires recovery before another action runs.`);
        });
      }),
    ]).then((unlisteners) => { if (disposed) unlisteners.forEach((stop) => stop()); else stops.push(...unlisteners); });
    return () => { disposed = true; stops.forEach((stop) => stop()); };
  }, [desktop, projectId]);

  useEffect(() => {
    if (typeof api.getSecurityBrowserAutomation !== "function") return;
    let disposed = false;
    const refresh = () => {
      void refreshAutomationStatus().catch((caught) => {
        void logCaughtDiagnostic("interface.security_browser.automation_refresh_failed", "Autonomous browser status could not be refreshed.", caught, "workbench_browser");
      });
    };
    refresh();
    const timer = window.setInterval(() => {
      if (!disposed) refresh();
    }, 3000);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [api, projectId, refreshAutomationStatus]);

  useEffect(() => {
    if (!desktop) return;
    for (const tab of tabs) {
      if (!tab.created) continue;
      void workbenchBrowser.visible(tab.id, projectId, browserVisible && tab.id === activeId).catch((caught) => {
        void logCaughtDiagnostic("interface.workbench_browser.visibility_failed", "An embedded browser tab could not change visibility.", caught, "workbench_browser");
      });
    }
  }, [activeId, browserVisible, desktop, projectId, tabs]);

  useEffect(() => {
    if (!activeSession || !deviceId || hydratedProjectRef.current !== `${projectId}:${activeSession.id}`) return;
    const durableTabs = tabs.map((tab, position) => {
      const decision = evaluateBrowserScope(tab.url, scope);
      return {
        id: tab.id,
        url: tab.url,
        title: tab.title,
        position,
        lastScopeState: decision.state,
        lastScopeRevision: decision.revision,
      };
    });
    const previous = JSON.stringify({ tabs: activeSession.tabs, active: activeSession.activeTabId });
    const next = JSON.stringify({ tabs: durableTabs, active: activeId });
    if (previous === next) return;
    const timer = window.setTimeout(() => {
      void api.syncSecurityBrowserSession(activeSession, durableTabs, activeId, deviceId)
        .then((updated) => setWorkspace((current) => current ? {
          ...current,
          sessions: current.sessions.map((session) => session.id === updated.id ? updated : session),
        } : current))
        .catch((caught) => {
          void logCaughtDiagnostic("interface.security_browser.session_sync_failed", "Browser tabs could not be persisted.", caught, "workbench_browser");
          setResearchError(`${errorMessage(caught)} Refresh the research session and retry.`);
        });
    }, 350);
    return () => window.clearTimeout(timer);
  }, [activeId, activeSession, api, deviceId, projectId, scope, tabs]);

  useEffect(() => {
    if (!desktop || !browserVisible || !activeTab?.created) return;
    let frame = 0;
    const sync = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const next = bounds();
        if (next) void workbenchBrowser.bounds(activeTab.id, projectId, next).catch((caught) => void logCaughtDiagnostic("interface.workbench_browser.bounds_failed", "The embedded browser surface could not be resized.", caught, "workbench_browser"));
      });
    };
    const observer = new ResizeObserver(sync);
    if (surfaceRef.current) observer.observe(surfaceRef.current);
    if (toolbarRef.current) observer.observe(toolbarRef.current);
    const layoutRoot = surfaceRef.current?.parentElement;
    const mutationObserver = layoutRoot ? new MutationObserver(sync) : undefined;
    if (layoutRoot) {
      for (let ancestor: HTMLElement | null = layoutRoot; ancestor; ancestor = ancestor.parentElement) observer.observe(ancestor);
      mutationObserver?.observe(layoutRoot, { childList: true });
    }
    window.addEventListener("resize", sync);
    window.addEventListener("scroll", sync, true);
    window.addEventListener(ASK_NEBULA_LAYOUT_EVENT, sync);
    window.addEventListener("nebula:ui-zoom", sync);
    sync();
    return () => { observer.disconnect(); mutationObserver?.disconnect(); window.removeEventListener("resize", sync); window.removeEventListener("scroll", sync, true); window.removeEventListener(ASK_NEBULA_LAYOUT_EVENT, sync); window.removeEventListener("nebula:ui-zoom", sync); cancelAnimationFrame(frame); };
  }, [activeTab?.created, activeTab?.id, bounds, browserPanelWidth, browserVisible, capabilities?.projectStorage, desktop, error, notice, projectId, researchOpen, researchPanelWidth, sidebarCollapsed]);

  useEffect(() => () => {
    for (const tab of tabsRef.current) if (tab.created) void workbenchBrowser.close(tab.id, projectId).catch((caught) => {
      void logCaughtDiagnostic("interface.workbench_browser.cleanup_failed", "An embedded browser tab could not be cleaned up.", caught, "workbench_browser");
    });
  }, [projectId]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (activeTab) {
      const formValue = event.currentTarget.querySelector("input")?.value;
      const latest = addressDraftRef.current.get(activeTab.id)
        ?? formValue
        ?? tabsRef.current.find((tab) => tab.id === activeTab.id)?.address
        ?? activeTab.address;
      void openAddress(activeTab.id, latest);
    }
  };

  const runControl = async (action: "back" | "forward" | "stop" | "reload") => {
    if (!activeTab) return;
    try {
      if (action !== "stop" && activeSession?.proxyEnabled) {
        const currentScope = await api.getEngagementScope(projectId);
        onScopeUpdated?.(currentScope);
        await workbenchBrowser.applyProxyScope(projectId, activeSession.id, currentScope);
        setNativeScopeSignals(current => ({...current, [activeSession.id]: null}));
      }
      await workbenchBrowser.control(activeTab.id, projectId, action);
    }
    catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.control_failed", "An embedded browser control failed.", caught, "workbench_browser");
      setError(errorMessage(caught));
    }
  };

  const clearData = async () => {
    const approved = await confirm({ title: "Clear Project browser data?", message: <>This closes all browser tabs and removes cookies, cache, and site storage for this Project only.</>, confirmLabel: "Clear browser data", tone: "danger" });
    if (!approved) return;
    try {
      await workbenchBrowser.clear(projectId);
      const next = blankTab();
      setTabs([next]); setActiveId(next.id); setNotice({ kind: "info", message: "Project browser data was cleared." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.clear_failed", "Project browser data could not be cleared.", caught, "workbench_browser");
      setError(errorMessage(caught));
    }
  };

  const addCurrentPageToKnowledge = async () => {
    if (!activeTab?.created || activeTab.loading || !activeTab.url || addingKnowledge) return;
    setAddingKnowledge(true);
    setNotice(undefined);
    setError(undefined);
    try {
      const created = await onAddKnowledgeUrl(activeTab.url);
      setNotice({
        kind: "knowledge",
        message: `${created.name} is ready for cited retrieval.`,
        sourceId: created.id,
      });
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.knowledge_ingest_failed", "The current browser page could not be added to Project Sources.", caught, "workbench_browser");
      setError(errorMessage(caught));
    } finally {
      setAddingKnowledge(false);
    }
  };

  const askNebulaAboutCurrentPage = async () => {
    if (!activeTab?.created || activeTab.loading || !activeTab.url || capturingContext) return;
    if (scopeDecision.state !== "in_scope") {
      setError(`Nebula can capture live context only for a page confirmed in scope. ${scopeDecision.detail}`);
      return;
    }
    const requestId = `capture-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`.replace(/[^a-zA-Z0-9_-]/g, "-");
    captureRef.current = { requestId, tabId: activeTab.id, purpose: "assistant" };
    setCapturingContext(true);
    setError(undefined);
    setNotice(undefined);
    try {
      await workbenchBrowser.captureContext(activeTab.id, projectId, requestId);
    } catch (caught) {
      captureRef.current = undefined;
      setCapturingContext(false);
      void logCaughtDiagnostic("interface.workbench_browser.context_capture_failed", "The live browser page could not be prepared for Nebula.", caught, "workbench_browser");
      setError(`${errorMessage(caught)} Reload the page and try again.`);
    }
  };

  const closeSelectionAsk = () => {
    selectionAbortRef.current?.abort();
    selectionAbortRef.current = undefined;
    setSelectionContext(undefined);
    setSelectionPreview("");
    setSelectionQuestion("");
    setSelectionAnswer("");
    setSelectionSessionId(undefined);
    setSelectionAskState("idle");
    setSelectionAskError(undefined);
  };

  const submitSelectionAsk = async (event: FormEvent) => {
    event.preventDefault();
    const question = selectionQuestion.trim();
    if (!selectionContext || !question || selectionAskState === "sending") return;
    if (!onAskSelection) {
      setSelectionAskState("failed");
      setSelectionAskError("No Assistant runtime is ready. Configure a provider or harness in Assistant, then retry here.");
      return;
    }
    const controller = new AbortController();
    selectionAbortRef.current?.abort();
    selectionAbortRef.current = controller;
    setSelectionAskState("sending");
    setSelectionAnswer("");
    setSelectionSessionId(undefined);
    setSelectionAskError(undefined);
    try {
      const result = await onAskSelection(
        { question, context: selectionContext },
        controller.signal,
        setSelectionAnswer,
      );
      if (controller.signal.aborted) return;
      setSelectionAnswer(result.answer);
      setSelectionSessionId(result.sessionId);
      setSelectionAskState("complete");
    } catch (caught) {
      if (controller.signal.aborted) {
        setSelectionAskState("idle");
        setSelectionAskError("Response stopped. Your question was not replayed automatically.");
      } else {
        void logCaughtDiagnostic("interface.workbench_browser.selection_ask_failed", "Nebula could not answer a browser selection question.", caught, "workbench_browser");
        setSelectionAskState("failed");
        setSelectionAskError(`${errorMessage(caught)} Retry when the Assistant runtime is available.`);
      }
    } finally {
      if (selectionAbortRef.current === controller) selectionAbortRef.current = undefined;
    }
  };

  const preserveCurrentPageEvidence = async () => {
    if (!onUploadEvidence || !activeTab?.created || activeTab.loading || !activeTab.url || capturingContext) return;
    if (scopeDecision.state !== "in_scope") {
      setError(`Nebula can preserve page Evidence only for a page confirmed in scope. ${scopeDecision.detail}`);
      return;
    }
    const requestId = `evidence-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`}`.replace(/[^a-zA-Z0-9_-]/g, "-");
    captureRef.current = { requestId, tabId: activeTab.id, purpose: "evidence" };
    setCapturingContext(true);
    setError(undefined);
    setNotice(undefined);
    try {
      await workbenchBrowser.captureContext(activeTab.id, projectId, requestId);
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.evidence_capture_failed", "The current browser page could not be captured for Evidence.", caught, "workbench_browser");
      captureRef.current = undefined;
      setCapturingContext(false);
      setError(`${errorMessage(caught)} Reload the page and try again.`);
    }
  };

  const normalizedWebAddress = () => {
    try { return normalizeBrowserInput(deviceAddress?.address ?? ""); }
    catch (caught) {
      // diagnostic-expected: local operator input validation is presented inline.
      setError(errorMessage(caught));
      return undefined;
    }
  };

  const openWebAddress = (event: FormEvent) => {
    event.preventDefault();
    setError(undefined);
    setNotice(undefined);
    const url = normalizedWebAddress();
    if (!url) return;
    setDeviceAddressDraft({ projectId, address: url, url });
    try {
      // With noopener a successfully opened tab may have no returned handle.
      // Keep isolation and report the request, not an unverifiable outcome.
      window.open(url, "_blank", "noopener,noreferrer");
      setNotice({ kind: "info", message: "New tab requested. If no tab appeared, allow pop-ups for Nebula and choose Open again." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.device_tab_failed", "A device-browser tab could not be requested.", caught, "workbench_browser");
      setError("Could not request a new tab. Check this browser's pop-up settings and choose Open again.");
    }
  };

  const addWebAddressToKnowledge = async () => {
    if (addingKnowledge) return;
    setError(undefined);
    setNotice(undefined);
    const url = normalizedWebAddress();
    if (!url) return;
    setDeviceAddressDraft({ projectId, address: url, url });
    setAddingKnowledge(true);
    try {
      const created = await onAddKnowledgeUrl(url);
      setNotice({ kind: "knowledge", message: `${created.name} is ready for cited retrieval.`, sourceId: created.id });
    } catch (caught) {
      void logCaughtDiagnostic("interface.workbench_browser.web_knowledge_ingest_failed", "A browser URL could not be added to Project Sources.", caught, "workbench_browser");
      setError(errorMessage(caught));
    } finally {
      setAddingKnowledge(false);
    }
  };

  const selectResearchSession = async (nextSession: SecurityBrowserSession) => {
    if (nextSession.id === activeSession?.id) return;
    for (const tab of tabsRef.current) {
      if (tab.created) await workbenchBrowser.close(tab.id, projectId).catch((caught) => {
        void logCaughtDiagnostic("interface.security_browser.identity_tab_close_failed", "A browser tab could not close before the identity switch.", caught, "workbench_browser");
      });
    }
    hydratedProjectRef.current = undefined;
    setSessionHydrated(false);
    setSessionId(nextSession.id);
  };

  const selectIdentity = async (identityId: string) => {
    if (!workspace) return;
    const existing = workspace.sessions.find((session) => session.identityId === identityId && session.status === "active");
    if (existing) {
      await selectResearchSession(existing);
      return;
    }
    const identity = workspace.identities.find((item) => item.id === identityId);
    if (!identity) return;
    setIdentityBusy(true);
    try {
      const session = await api.createSecurityBrowserSession(projectId, {
        name: `${identity.name} research`,
        identityId,
        captureMode: activeSession?.captureMode ?? "headers",
      });
      setWorkspace((current) => current ? { ...current, sessions: [...current.sessions, session] } : current);
      await selectResearchSession(session);
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.identity_session_select_failed", "A browser session could not be created for the selected identity.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    } finally {
      setIdentityBusy(false);
    }
  };

  const createIdentity = async (event: FormEvent) => {
    event.preventDefault();
    const name = identityName.trim();
    if (!name || identityBusy) return;
    setIdentityBusy(true);
    setResearchError(undefined);
    try {
      const identity = await api.createSecurityBrowserIdentity(projectId, { name });
      const session = await api.createSecurityBrowserSession(projectId, {
        name: `${identity.name} research`,
        identityId: identity.id,
        captureMode: activeSession?.captureMode ?? "headers",
      });
      setWorkspace((current) => current ? {
        ...current,
        identities: [...current.identities, identity],
        sessions: [...current.sessions, session],
      } : current);
      setIdentityName("");
      await selectResearchSession(session);
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.identity_create_failed", "A browser identity and its initial session could not be created.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    } finally {
      setIdentityBusy(false);
    }
  };

  const updateCaptureMode = async (captureMode: SecurityBrowserSession["captureMode"]) => {
    if (!activeSession) return;
    setResearchError(undefined);
    let saved = false;
    try {
      const updated = await api.updateSecurityBrowserCapture(activeSession, {
        captureMode,
        proxyEnabled: activeSession.proxyEnabled,
        trustAcknowledged: activeSession.proxyTrustAcknowledged,
        interceptionEnabled: interceptionActive,
        upstreamProxyEnabled: activeSession.upstreamProxyEnabled,
        upstreamProxyUrl: activeSession.upstreamProxyUrl,
        upstreamProxyCredentialRef: activeSession.upstreamProxyCredentialRef,
      });
      saved = true;
      if (updated.proxyEnabled && typeof workbenchBrowser.configureProxy === "function") {
        await workbenchBrowser.configureProxy(projectId, updated.id, {
          enabled: updated.upstreamProxyEnabled,
          url: updated.upstreamProxyUrl,
          credentialRef: updated.upstreamProxyCredentialRef,
        }, updated.captureMode === "bodies", updated.interceptionEnabled);
      }
      setWorkspace((current) => current ? {
        ...current,
        sessions: current.sessions.map((session) => session.id === updated.id ? updated : session),
      } : current);
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.capture_mode_update_failed", "The browser capture detail could not be updated.", caught, "workbench_browser");
      if (saved) await refreshWorkspace();
      setResearchError(saved
        ? `Capture detail was saved, but the native proxy could not apply it: ${errorMessage(caught)} Reopen the tab or retry this setting.`
        : errorMessage(caught));
    }
  };

  const updateUpstreamProxy = async () => {
    if (!activeSession) return;
    setResearchError(undefined);
    let saved = false;
    try {
      const updated = await api.updateSecurityBrowserCapture(activeSession, {
        captureMode: activeSession.captureMode,
        proxyEnabled: activeSession.proxyEnabled,
        trustAcknowledged: activeSession.proxyTrustAcknowledged,
        interceptionEnabled: interceptionActive,
        upstreamProxyEnabled: upstreamProxyEnabledDraft,
        upstreamProxyUrl: upstreamProxyUrlDraft.trim() || undefined,
        upstreamProxyCredentialRef: upstreamProxyCredentialRefDraft.trim() || undefined,
      });
      saved = true;
      if (updated.proxyEnabled && typeof workbenchBrowser.configureProxy === "function") {
        await workbenchBrowser.configureProxy(projectId, updated.id, {
          enabled: updated.upstreamProxyEnabled,
          url: updated.upstreamProxyUrl,
          credentialRef: updated.upstreamProxyCredentialRef,
        }, updated.captureMode === "bodies", updated.interceptionEnabled);
      }
      setWorkspace((current) => current ? {
        ...current,
        sessions: current.sessions.map((session) => session.id === updated.id ? updated : session),
      } : current);
      setNotice({ kind: "info", message: updated.upstreamProxyEnabled ? "The native session proxy is now chaining through the protected upstream reference." : "Upstream proxy chaining is disabled for this session." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.upstream_proxy_update_failed", "The upstream proxy configuration could not be applied.", caught, "workbench_browser");
      if (saved) await refreshWorkspace();
      setResearchError(saved
        ? `Upstream settings were saved, but the native proxy could not apply them: ${errorMessage(caught)} Reopen the tab or retry these settings.`
        : `${errorMessage(caught)} No upstream credentials were returned to the UI or AI.`);
    }
  };

  const setInterceptionEnabled = async (interceptionEnabled: boolean) => {
    if (!activeSession?.proxyEnabled || interceptionUpdating) return;
    setInterceptionUpdating(true);
    if (interceptionEnabled) {
      const approved = await confirm({
        title: "Pause every in-scope request?",
        message: "The native proxy will pause each non-CONNECT request for up to 60 seconds. A timeout, disconnect, or missing durable receipt fails closed. Keep Intercept open on this or a paired device to forward or drop requests.",
        confirmLabel: "Enable interception",
        tone: "danger",
      });
      if (!approved) { setInterceptionUpdating(false); return; }
    }
    setResearchError(undefined);
    try {
      const resumedTransactionIds = await workbenchBrowser.configureProxy(projectId, activeSession.id, {
        enabled: activeSession.upstreamProxyEnabled,
        url: activeSession.upstreamProxyUrl,
        credentialRef: activeSession.upstreamProxyCredentialRef,
      }, activeSession.captureMode === "bodies", interceptionEnabled);
      const updated = await api.updateSecurityBrowserCapture(activeSession, {
        captureMode: activeSession.captureMode,
        proxyEnabled: activeSession.proxyEnabled,
        trustAcknowledged: activeSession.proxyTrustAcknowledged,
        interceptionEnabled,
        upstreamProxyEnabled: activeSession.upstreamProxyEnabled,
        upstreamProxyUrl: activeSession.upstreamProxyUrl,
        upstreamProxyCredentialRef: activeSession.upstreamProxyCredentialRef,
      });
      setWorkspace((current) => current ? {
        ...current,
        sessions: current.sessions.map((session) => session.id === updated.id ? updated : session),
      } : current);
      if (!interceptionEnabled && resumedTransactionIds?.length) {
        try {
          const research = await api.getSecurityBrowserResearch(projectId);
          const resumed = new Set(resumedTransactionIds);
          await Promise.all(research.intercepts
            .filter((intercept) => intercept.sessionId === activeSession.id && intercept.state === "paused" && resumed.has(intercept.transactionId))
            .map((intercept) => api.decideSecurityBrowserIntercept(intercept, "forward", operatorId)));
        } catch (caught) {
          void logCaughtDiagnostic("interface.security_browser.intercept_resume_reconcile_failed", "A resumed native request could not be reconciled with its durable queue entry.", caught, "workbench_browser");
          setResearchError("Requests resumed in the native browser, but the Intercept queue could not refresh. Reopen the research workbench to reconcile its saved state.");
        }
      }
      setNotice({ kind: "info", message: interceptionEnabled ? "Interception enabled. In-scope requests now pause durably for up to 60 seconds." : "Interception disabled. New requests pass through the capture proxy without pausing." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.interception_update_failed", "Browser interception could not be updated.", caught, "workbench_browser");
      try {
        await workbenchBrowser.configureProxy(projectId, activeSession.id, {
          enabled: activeSession.upstreamProxyEnabled,
          url: activeSession.upstreamProxyUrl,
          credentialRef: activeSession.upstreamProxyCredentialRef,
        }, activeSession.captureMode === "bodies", activeSession.interceptionEnabled);
        await refreshWorkspace();
        setResearchError(`${errorMessage(caught)} The previous interception setting was restored. Retry from Session.`);
      } catch (restoreError) {
        void logCaughtDiagnostic("interface.security_browser.interception_restore_failed", "The previous native interception setting could not be restored.", restoreError, "workbench_browser");
        await refreshWorkspace();
        setResearchError(`${errorMessage(caught)} Native interception may differ from the saved setting: ${errorMessage(restoreError)} Reopen the browser session before making another request.`);
      }
    } finally { setInterceptionUpdating(false); }
  };

  const setProxyEnabled = async (proxyEnabled: boolean): Promise<boolean> => {
    if (!activeSession) return false;
    if (proxyEnabled) {
      let path: string;
      try { path = await workbenchBrowser.revealProxyCa(projectId); }
      catch (caught) {
        void logCaughtDiagnostic("interface.security_browser.proxy_ca_reveal_failed", "The Project capture proxy CA could not be revealed.", caught, "workbench_browser");
        setResearchError(errorMessage(caught)); return false;
      }
      const approved = await confirm({
        title: "Enable Project capture proxy?",
        message: <>Nebula revealed <code>{path}</code>. Trust this Project-local CA in the operating system before enabling HTTPS capture. Its private key remains in protected Nebula application data. Enabling the proxy recreates open tabs in the same identity.</>,
        confirmLabel: "CA is trusted · enable",
      });
      if (!approved) return false;
      setCaTrustAcknowledged(true);
    }
    setResearchError(undefined);
    let saved = false;
    try {
      const updated = await api.updateSecurityBrowserCapture(activeSession, {
        captureMode: activeSession.captureMode,
        proxyEnabled,
        trustAcknowledged: proxyEnabled,
        interceptionEnabled: proxyEnabled && activeSession.proxyEnabled && activeSession.interceptionEnabled,
        upstreamProxyEnabled: activeSession.upstreamProxyEnabled,
        upstreamProxyUrl: activeSession.upstreamProxyUrl,
        upstreamProxyCredentialRef: activeSession.upstreamProxyCredentialRef,
      });
      saved = true;
      for (const tab of tabsRef.current) {
        if (tab.created) await workbenchBrowser.close(tab.id, projectId);
      }
      if (!proxyEnabled && typeof workbenchBrowser.stopProxy === "function") {
        await workbenchBrowser.stopProxy(projectId, activeSession.id);
      }
      setTabs((current) => current.map((tab) => ({ ...tab, created: false, loading: false })));
      setWorkspace((current) => current ? {
        ...current,
        sessions: current.sessions.map((session) => session.id === updated.id ? updated : session),
      } : current);
      setNotice({ kind: "info", message: proxyEnabled ? "Capture proxy enabled. Reopen the tab to begin HTTP/2 and WebSocket capture." : "Capture proxy and interception disabled. Reopen the tab to browse directly." });
      return true;
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.proxy_update_failed", "The browser capture proxy setting could not be updated.", caught, "workbench_browser");
      if (saved) await refreshWorkspace();
      setResearchError(saved
        ? `Capture proxy setting was saved, but the native tab could not switch: ${errorMessage(caught)} Reopen the tab to use the saved mode.`
        : errorMessage(caught));
      return false;
    }
  };

  const rotateProjectCa = async () => {
    const approved = await confirm({
      title: "Rotate the Project browser CA?",
      message: "Rotation invalidates the currently trusted certificate. Nebula will disable the session proxy and require a new explicit OS trust acknowledgement before HTTPS capture resumes.",
      confirmLabel: "Rotate CA",
      tone: "danger",
    });
    if (!approved) return;
    try {
      if (activeSession?.proxyEnabled && !await setProxyEnabled(false)) return;
      const next = await workbenchBrowser.rotateProxyCa(projectId);
      setCaStatus(next);
      setCaTrustAcknowledged(false);
      setNotice({ kind: "info", message: "The Project CA was rotated. Trust the new certificate before enabling HTTPS capture." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.proxy_ca_rotate_failed", "The Project browser CA could not be rotated.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    }
  };

  const revealProjectCa = async () => {
    try {
      const path = await workbenchBrowser.revealProxyCa(projectId);
      setCaTrustAcknowledged(false);
      setNotice({ kind: "info", message: `Project certificate revealed at ${path}. Import only this certificate into the OS trust store.` });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.proxy_ca_reveal_failed", "The Project capture proxy CA could not be revealed.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    }
  };

  const revokeProjectCa = async () => {
    const approved = await confirm({
      title: "Revoke the Project browser CA?",
      message: "This deletes the Project-local certificate and key. Existing HTTPS capture will stop; a later status check will generate a new CA, which still requires explicit OS trust.",
      confirmLabel: "Revoke CA",
      tone: "danger",
    });
    if (!approved) return;
    try {
      if (activeSession?.proxyEnabled && !await setProxyEnabled(false)) return;
      await workbenchBrowser.revokeProxyCa(projectId);
      setCaStatus({ certificatePath: "", fingerprint: "", state: "revoked" });
      setCaTrustAcknowledged(false);
      setNotice({ kind: "info", message: "The Project CA was revoked and HTTPS capture is disabled." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.proxy_ca_revoke_failed", "The Project browser CA could not be revoked.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    }
  };

  const executeApprovedAction = async (action: import("../api/types").SecurityBrowserAction) => {
    if (!desktop) { setResearchError("Approved actions execute only in the desktop browser that owns the live tab."); return; }
    const tab = tabsRef.current.find((item) => item.id === action.tabId);
    if (!tab?.created || tab.url !== action.pageUrl) {
      setResearchError("The approved action's exact live tab and page are not open. Restore that tab or propose the action again.");
      return;
    }
    // Claimed before Core answers: a second click must not start it again and drop the first run's result.
    if (actionExecutionRef.current.has(action.id)) return;
    actionExecutionRef.current.set(action.id, action);
    setStartingActionId(action.id);
    setResearchError(undefined);
    let executing: import("../api/types").SecurityBrowserAction | undefined;
    try {
      executing = await api.startSecurityBrowserAction(action);
      actionExecutionRef.current.set(action.id, executing);
      setWorkspace((current) => current ? {
        ...current,
        actions: current.actions.map((item) => item.id === executing!.id ? executing! : item),
      } : current);
      await workbenchBrowser.executeAction(tab.id, projectId, {
        actionId: executing.id,
        kind: executing.kind,
        locator: executing.locator,
        arguments: executing.arguments,
        pageUrl: executing.pageUrl,
      });
    } catch (caught) {
      actionExecutionRef.current.delete(action.id);
      if (executing) {
        try {
          const failed = await api.finishSecurityBrowserAction(executing, { state: "failed", error: errorMessage(caught) });
          setWorkspace((current) => current ? { ...current, actions: current.actions.map((item) => item.id === failed.id ? failed : item) } : current);
        } catch (receiptError) {
          void logCaughtDiagnostic("interface.security_browser.action_start_recovery_failed", "A failed browser action could not be reconciled.", receiptError, "workbench_browser");
        }
      }
      setResearchError(errorMessage(caught));
    } finally {
      setStartingActionId(undefined);
    }
  };

  const beginReplay = (exchange: SecurityBrowserExchange) => {
    const reusableHeaders = Object.fromEntries(Object.entries(exchange.requestHeaders).filter(([name, value]) =>
      !/authorization|cookie|csrf|xsrf|api[-_]?key|token/i.test(name) && !value.startsWith("<redacted:"),
    ));
    setReplayExchange(exchange);
    setReplayMethod(exchange.method);
    setReplayUrl(exchange.url);
    setReplayHeaders(JSON.stringify(reusableHeaders, null, 2));
    setReplayBody("");
  };

  const saveExchangeToRepeater = async (exchange: SecurityBrowserExchange) => {
    if (!activeSession || !activeIdentity) return;
    setResearchError(undefined);
    try {
      const forbidden = /authorization|proxy-authorization|cookie|set-cookie|csrf|xsrf|api[-_]?key|token/i;
      const headers = Object.entries(exchange.requestHeaders)
        .filter(([name, value]) => !forbidden.test(name) && !String(value).startsWith("<redacted:sha256:"));
      await api.createSecurityBrowserRepeaterTab(projectId, {
        sessionId: activeSession.id,
        identityId: activeIdentity.id,
        name: `${exchange.method} ${new URL(exchange.url).pathname || "/"}`.slice(0, 200),
        method: exchange.method,
        url: exchange.url,
        headers,
        sourceExchangeId: exchange.id,
      });
      setResearchView("repeater");
      setNotice({ kind: "info", message: "The captured request is now a durable Repeater request. Secret headers were excluded; the native identity retains cookies." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.repeater_import_failed", "A captured request could not be saved to Repeater.", caught, "workbench_browser");
      setResearchError(`${errorMessage(caught)} The captured exchange was not changed.`);
    }
  };

  const proposeReplay = async (event: FormEvent) => {
    event.preventDefault();
    if (!activeSession || !activeTab?.created || !activeTab.url || !replayExchange || replayBusy) return;
    setReplayBusy(true);
    setResearchError(undefined);
    try {
      const headers = JSON.parse(replayHeaders) as unknown;
      if (!headers || Array.isArray(headers) || typeof headers !== "object" || !Object.values(headers).every((value) => typeof value === "string")) {
        throw new Error("Replay headers must be a JSON object with string values.");
      }
      const action = await api.proposeSecurityBrowserAction(activeSession.id, {
        tabId: activeTab.id,
        kind: "replay",
        locator: {},
        arguments: { method: replayMethod, url: replayUrl, headers, body: replayBody },
        proposal: `Replay ${replayMethod} ${replayUrl} through identity ${activeIdentity?.name ?? activeSession.identityId}; source exchange ${replayExchange.id}.`,
        proposedBy: operatorId,
        pageUrl: activeTab.url,
      });
      setWorkspace((current) => current ? { ...current, actions: [...current.actions, action] } : current);
      setReplayExchange(undefined);
      setResearchView("actions");
      setNotice({ kind: "info", message: "Replay proposal is ready for exact operator approval. No request has been sent." });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.replay_proposal_failed", "The edited browser request could not be prepared for approval.", caught, "workbench_browser");
      setResearchError(errorMessage(caught));
    } finally {
      setReplayBusy(false);
    }
  };

  const sessionTraffic = workspace?.traffic.filter((exchange) => exchange.sessionId === activeSession?.id) ?? [];
  const sessionAutomationCommands = automationStatus?.commands.filter((command) => command.sessionId === activeSession?.id) ?? [];
  const sessionAutomationRules = automationStatus?.rules.filter((rule) => rule.sessionId === activeSession?.id) ?? [];
  const selectedExchanges = selectedExchangeIds
    .map((id) => sessionTraffic.find((exchange) => exchange.id === id))
    .filter((exchange): exchange is SecurityBrowserExchange => Boolean(exchange));
  const comparison = selectedExchanges.length === 2 ? {
    status: selectedExchanges[0].statusCode === selectedExchanges[1].statusCode ? "same" : `${selectedExchanges[0].statusCode ?? "—"} → ${selectedExchanges[1].statusCode ?? "—"}`,
    changedHeaders: Array.from(new Set([
      ...Object.keys(selectedExchanges[0].responseHeaders),
      ...Object.keys(selectedExchanges[1].responseHeaders),
    ])).filter((name) => selectedExchanges[0].responseHeaders[name] !== selectedExchanges[1].responseHeaders[name]),
    bytes: selectedExchanges[0].responseBytes === selectedExchanges[1].responseBytes ? "same" : `${selectedExchanges[0].responseBytes ?? "—"} → ${selectedExchanges[1].responseBytes ?? "—"}`,
  } : undefined;

  const scopeReady = !!scope && (scope.bypassPermissions || scope.allowAllTargets || scope.allowedCidrs.length > 0 || scope.allowedDomains.length > 0 || scope.allowedUrls.length > 0)
    && (!scope.notBefore || new Date(scope.notBefore).getTime() <= Date.now())
    && (!scope.notAfter || new Date(scope.notAfter).getTime() > Date.now());
  const transportControls = <InterceptionTransport enabled={interceptionActive} available={!!(desktop && capabilities?.interceptionProxy && activeSession?.proxyEnabled)} desktop={desktop} scopeReady={scopeReady} nativeReady={!!activeTab?.created} pending={interceptionUpdating} onToggle={() => void setInterceptionEnabled(!interceptionActive)} onSetup={() => { setResearchView("session"); setResearchOpen(true); }} />;

  const researchPanel = researchOpen ? <SecurityBrowserWorkspacePanel
    compact={compactResearch}
    retiredView={retiredResearchView}
    desktop={desktop}
    onClose={() => setResearchOpen(false)}
    onWidthChange={setResearchPanelWidth}
    transportControls={transportControls}
    toolNavigation={<nav aria-label="Security Browser tools">
      <button type="button" className={researchView === "target" ? "active" : ""} onClick={() => setResearchView("target")}>Target</button>
      <button type="button" className={researchView === "traffic" ? "active" : ""} onClick={() => setResearchView("traffic")}><Network size={14} /> Traffic <span>{sessionTraffic.length}</span></button>
      <button type="button" className={researchView === "intercepts" ? "active" : ""} onClick={() => setResearchView("intercepts")}>Intercept</button>
      <button type="button" className={researchView === "repeater" ? "active" : ""} onClick={() => setResearchView("repeater")}>Repeater</button>
      <button type="button" className={researchView === "analyze" ? "active" : ""} onClick={() => setResearchView("analyze")}>Analyze</button>
      <button type="button" className={researchView === "actions" ? "active" : ""} onClick={() => setResearchView("actions")}><Sparkles size={14} /> Actions <span>{workspace?.actions.filter((action) => action.sessionId === activeSession?.id).length ?? 0}</span></button>
      <button type="button" className={researchView === "identities" ? "active" : ""} onClick={() => setResearchView("identities")}><UserRound size={14} /> Identities <span>{workspace?.identities.length ?? 0}</span></button>
      <button type="button" className={researchView === "session" ? "active" : ""} onClick={() => setResearchView("session")}><History size={14} /> Session</button>
    </nav>}
  >
    {researchError && <div className="browser-notice error" role="alert"><span>{researchError}</span><button type="button" title="Read the saved research state again" onClick={() => { setResearchError(undefined); void refreshWorkspace(); }}>Refresh</button><button className="browser-notice-dismiss" type="button" aria-label="Dismiss research error" title="Dismiss" onClick={() => setResearchError(undefined)}><X size={14} /></button></div>}
    {workspaceError && workspace && <div className="browser-notice error" role="alert"><span>Research state could not be refreshed: {workspaceError}</span><button type="button" onClick={() => void refreshWorkspace()}>Try again</button></div>}
    {workspaceLoading ? <div className="browser-research-empty"><LoaderCircle className="spin" size={18} /> Loading durable browser state…</div> : workspaceError && !workspace ? <div className="browser-research-empty error" role="alert"><strong>Research state is unavailable</strong><span>{workspaceError}</span><button className="button secondary" type="button" onClick={() => void refreshWorkspace()}>Try again</button></div> : (["target", "intercepts", "repeater"] as const).includes(researchView as "target" | "intercepts" | "repeater") || researchView === "analyze" ? <BrowserResearchSuite draftStore={repeaterDraftStore.current} onOpenRepeater={() => setResearchView("repeater")} api={api} desktop={desktop} identity={activeIdentity} operatorId={operatorId} projectId={projectId} session={activeSession} view={(researchView === "analyze" ? "utilities" : researchView) as BrowserResearchToolView} /> : researchView === "traffic" ? <div className="browser-traffic-workbench">
      <div className="browser-research-toolbar"><span>Metadata and redacted headers</span><button type="button" disabled={selectedExchangeIds.length !== 2} onClick={() => setSelectedExchangeIds([])}><GitCompareArrows size={13} /> {selectedExchangeIds.length === 2 ? "Clear comparison" : "Select two to compare"}</button></div>
      {comparison && <div className="browser-exchange-diff"><strong>Authorization response diff</strong><span>Status: {comparison.status}</span><span>Bytes: {comparison.bytes}</span><span>{comparison.changedHeaders.length ? `${comparison.changedHeaders.length} response headers changed: ${comparison.changedHeaders.join(", ")}` : "Response headers are identical."}</span></div>}
      {sessionTraffic.length ? <ol className="browser-traffic-list">{[...sessionTraffic].reverse().map((exchange) => <li key={exchange.id} className={selectedExchangeIds.includes(exchange.id) ? "selected" : ""}>
        <label><input type="checkbox" checked={selectedExchangeIds.includes(exchange.id)} onChange={(event) => setSelectedExchangeIds((current) => event.target.checked ? [...current.filter((id) => id !== exchange.id), exchange.id].slice(-2) : current.filter((id) => id !== exchange.id))} /><span className={`browser-method method-${exchange.method.toLowerCase()}`}>{exchange.method}</span><code>{exchange.blocked ? "BLOCKED" : exchange.statusCode ?? "…"}</code><span title={exchange.url}>{exchange.url}</span><small>{exchange.blocked ? (exchange.error ?? "Rejected by Project scope or proxy rule") : `${exchange.protocol} · ${exchange.durationMs === undefined ? "—" : `${exchange.durationMs} ms`}`}</small></label>
        <details><summary>Request and response</summary><section><strong>Request headers</strong><pre>{JSON.stringify(exchange.requestHeaders, null, 2)}</pre><strong>Response headers</strong><pre>{JSON.stringify(exchange.responseHeaders, null, 2)}</pre><span className="browser-suite-actions"><button className="button secondary" type="button" disabled={!desktop || !activeTab?.created} onClick={() => beginReplay(exchange)}>Edit and replay with {activeIdentity?.name ?? "active identity"}</button><button className="button secondary" type="button" onClick={() => void saveExchangeToRepeater(exchange)}>Send to Repeater</button></span></section></details>
      </li>)}</ol> : <div className="browser-research-empty"><Network size={20} /><strong>No captured traffic</strong><span>Traffic appears here when the native interception proxy is available and capture is enabled.</span></div>}
      {replayExchange && <form className="browser-replay-editor" onSubmit={proposeReplay}><header><strong>Edit request · no request sent yet</strong><button type="button" aria-label="Close request editor" onClick={() => setReplayExchange(undefined)}><X size={14} /></button></header><label>Method<input value={replayMethod} maxLength={16} onChange={(event) => setReplayMethod(event.target.value.toUpperCase())} /></label><label>URL<input value={replayUrl} maxLength={16384} onChange={(event) => setReplayUrl(event.target.value)} /></label><label>Headers JSON<textarea value={replayHeaders} rows={5} onChange={(event) => setReplayHeaders(event.target.value)} /></label><label>Body<textarea value={replayBody} rows={5} maxLength={65536} onChange={(event) => setReplayBody(event.target.value)} /></label><p>Cookies remain inside the selected identity and are attached by the system webview. Reusable secret headers are never copied into this editor.</p><button className="button primary" type="submit" disabled={replayBusy || !replayUrl.trim()}>{replayBusy ? <LoaderCircle className="spin" size={14} /> : <Sparkles size={14} />} Create approval proposal</button></form>}
    </div> : researchView === "actions" ? <div className="browser-action-list">
      {(workspace?.actions.filter((action) => action.sessionId === activeSession?.id).length ?? 0) > 0 ? workspace?.actions.filter((action) => action.sessionId === activeSession?.id).map((action) => <article key={action.id}><header><span className={`browser-action-status ${action.status}`}>{action.status.replace("_", " ")}</span><strong>{action.kind}</strong><code>{action.actionSha256.slice(0, 12)}</code></header><p>{action.proposal}</p><small>{action.pageUrl} · scope r{action.scopePolicyRevision}</small>{action.status === "proposed" && <div><button className="button secondary" type="button" onClick={() => { setResearchError(undefined); void api.decideSecurityBrowserAction(action, "reject", operatorId).then(refreshWorkspace).catch((caught) => { void logCaughtDiagnostic("interface.security_browser.action_reject_failed", "The browser action could not be rejected.", caught, "workbench_browser"); setResearchError(errorMessage(caught)); }); }}>Reject</button><button className="button primary" type="button" onClick={() => { setResearchError(undefined); void api.decideSecurityBrowserAction(action, "approve", operatorId).then(refreshWorkspace).catch((caught) => { void logCaughtDiagnostic("interface.security_browser.action_approve_failed", "The browser action could not be approved.", caught, "workbench_browser"); setResearchError(errorMessage(caught)); }); }}>Approve action</button></div>}{action.status === "approved" && <div><button className="button primary" type="button" disabled={!desktop || actionExecutionRef.current.size > 0} aria-busy={startingActionId === action.id} onClick={() => void executeApprovedAction(action)}>{startingActionId === action.id ? "Starting…" : "Execute once"}</button></div>}</article>) : <div className="browser-research-empty"><Sparkles size={20} /><strong>No browser action proposals</strong><span>AI suggestions are inert until they appear here and you approve them.</span></div>}
    </div> : researchView === "identities" ? <div className="browser-identity-workbench">
      <label>Active identity<select value={activeIdentity?.id ?? ""} disabled={identityBusy} onChange={(event) => void selectIdentity(event.target.value)}>{workspace?.identities.filter((identity) => !identity.revokedAt).map((identity) => <option key={identity.id} value={identity.id}>{identity.name}{identity.isDefault ? " · default" : ""}</option>)}</select></label>
      <p>Each identity has a separate cookie jar, cache, and site storage partition. Switching identities closes the visible native tabs before restoring that identity's durable session.</p>
      <form onSubmit={createIdentity}><label htmlFor="browser-new-identity">New identity</label><div><input id="browser-new-identity" value={identityName} maxLength={120} placeholder="e.g. Admin, Member, Anonymous" onChange={(event) => setIdentityName(event.target.value)} /><button className="button secondary" type="submit" disabled={!identityName.trim() || identityBusy}>{identityBusy ? <LoaderCircle className="spin" size={14} /> : <Plus size={14} />} Create isolated identity</button></div></form>
      <ul>{workspace?.identities.map((identity) => <li key={identity.id}><span style={{ background: identity.color }} /><div><strong>{identity.name}</strong><small>{identity.ephemeral ? "Ephemeral" : "Persistent"} · {workspace.sessions.filter((session) => session.identityId === identity.id).length} sessions</small></div></li>)}</ul>
    </div> : <div className="browser-session-workbench">
      <label>Research session<select value={activeSession?.id ?? ""} onChange={(event) => { const next = workspace?.sessions.find((session) => session.id === event.target.value); if (next) void selectResearchSession(next); }}>{workspace?.sessions.map((session) => <option key={session.id} value={session.id}>{session.name} · {session.status}</option>)}</select></label>
      <p className="browser-session-status" role="status">Capture proxy: {activeSession?.proxyEnabled ? "On" : "Off"} · Interception: {interceptionActive ? "On" : "Off"}</p>
      {activeSession?.interceptionEnabled && !activeSession.proxyEnabled && <p className="browser-session-status">An older saved interception setting is inactive. Changing capture detail clears it.</p>}
      <label>Capture detail<select value={activeSession?.captureMode ?? "headers"} onChange={(event) => void updateCaptureMode(event.target.value as SecurityBrowserSession["captureMode"])}><option value="metadata">Metadata only</option><option value="headers">Redacted headers</option><option value="bodies">Redacted bounded bodies (1 MiB)</option></select></label>
      {desktop && capabilities?.interceptionProxy && <div className="browser-proxy-controls"><button className={activeSession?.proxyEnabled ? "button danger" : "button primary"} type="button" onClick={() => void setProxyEnabled(!activeSession?.proxyEnabled)}>{activeSession?.proxyEnabled ? "Disable capture proxy" : "I trust the CA · enable capture proxy"}</button>{activeSession?.proxyEnabled && <button className={activeSession.interceptionEnabled ? "button danger" : "button secondary"} type="button" onClick={() => void setInterceptionEnabled(!activeSession.interceptionEnabled)}>{activeSession.interceptionEnabled ? "Disable interception" : "Enable interception"}</button>}</div>}
      <dl><div><dt>Durable tabs</dt><dd>{activeSession?.tabs.length ?? 0}</dd></div><div><dt>Device owner</dt><dd>{activeSession?.deviceOwner ?? "Unclaimed"}</dd></div><div><dt>Capture proxy</dt><dd>{capabilities?.interceptionProxy ? activeSession?.proxyEnabled ? "On · native traffic capture" : "Off · browsing directly" : "Native proxy unavailable"}</dd></div><div><dt>HTTP/2 · WebSocket</dt><dd>{capabilities?.http2Capture && capabilities.websocketCapture ? activeSession?.proxyEnabled ? "Capture active" : "Available when capture is on" : "Unavailable in this build"}</dd></div></dl>
      {desktop && capabilities?.interceptionProxy && <>
        <section className="browser-ca-card" aria-labelledby="browser-ca-title">
          <header><strong id="browser-ca-title">Project capture CA</strong><span className={`browser-action-status ${caStatus?.state ?? "pending"}`}>{caStatus?.state ?? "checking"}</span></header>
          <p>CA generation is automatic and Project-local. OS trust is always an explicit operator action; Nebula never installs it silently.</p>
          {caStatus?.fingerprint ? <dl><div><dt>SHA-256 fingerprint</dt><dd><code>{caStatus.fingerprint}</code></dd></div><div><dt>Expires</dt><dd>{caStatus.expiresAt ? new Date(caStatus.expiresAt).toLocaleString() : "Unknown"}</dd></div></dl> : <small>Reading the durable certificate status…</small>}
          {caStatus?.trustInstructions && <small>{caStatus.trustInstructions}</small>}
          <div className="browser-proxy-controls"><button className="button secondary" type="button" onClick={() => void revealProjectCa()}>Reveal certificate</button><button className="button secondary" type="button" disabled={!caStatus || caStatus.state === "revoked"} onClick={() => void rotateProjectCa()}>Rotate</button><button className="button danger-quiet" type="button" disabled={!caStatus || caStatus.state === "revoked"} onClick={() => void revokeProjectCa()}>Revoke</button></div>
          {caTrustAcknowledged && <small role="status">Trust acknowledgement recorded for this Nebula session. The operating-system trust store remains under your control.</small>}
        </section>
      </>}
      <details className="browser-upstream-disclosure">
        <summary>Protected upstream proxy <span>{activeSession?.upstreamProxyEnabled ? activeSession.proxyEnabled ? "On" : "Configured · inactive" : "Off"}<ChevronDown size={14} aria-hidden="true" /></span></summary>
        {!activeSession?.proxyEnabled && <p>Enable capture proxy to configure upstream chaining.</p>}
        <fieldset className="browser-upstream-controls" disabled={!desktop || !activeSession?.proxyEnabled}>
          <legend>Upstream connection</legend>
          <label><input type="checkbox" checked={upstreamProxyEnabledDraft} onChange={(event) => setUpstreamProxyEnabledDraft(event.target.checked)} /> Chain in-scope traffic through an upstream proxy</label>
          <label>Proxy URL<input value={upstreamProxyUrlDraft} onChange={(event) => setUpstreamProxyUrlDraft(event.target.value)} placeholder="http://proxy.example:8080 or socks5://proxy.example:1080" /></label>
          <label>Credential reference<input value={upstreamProxyCredentialRefDraft} onChange={(event) => setUpstreamProxyCredentialRefDraft(event.target.value)} placeholder="vault:… or env:NEBULA_PROXY" autoComplete="off" /></label>
          <small>Use an opaque vault/env reference to a <code>username:password</code> pair. The secret is resolved only inside the native connector.</small>
          <button className="button secondary" type="button" onClick={() => void updateUpstreamProxy()}>Apply upstream settings</button>
        </fieldset>
      </details>
      <section className="browser-automation-card" aria-labelledby="browser-automation-title">
        <header><div><strong id="browser-automation-title">Autonomous web test</strong><small>Run-owned browser and proxy control inside the frozen Project scope.</small></div>{activeAutomationLease && <span className="browser-action-status executing">{activeAutomationLease.status}</span>}</header>
        {activeAutomationLease ? <>
          <dl><div><dt>Run</dt><dd><code>{activeAutomationLease.runId.slice(0, 12)}</code></dd></div><div><dt>Scope revision</dt><dd>{activeAutomationLease.scopePolicyRevision}</dd></div><div><dt>Commands</dt><dd>{activeAutomationLease.commandsUsed} / {activeAutomationLease.maxCommands}</dd></div><div><dt>Requests</dt><dd>{activeAutomationLease.requestsUsed} / {activeAutomationLease.maxRequests}</dd></div></dl>
          <p>Allowed risks: {activeAutomationLease.allowedRiskClasses.join(", ") || "none"}. Native commands remain desktop-only; this panel can monitor from mobile.</p>
          <div className="browser-proxy-controls"><button className="button danger" type="button" onClick={() => { setResearchError(undefined); void api.stopSecurityBrowserAutomation(activeAutomationLease.runId).then((next) => { setAutomationStatus(next); setNotice({ kind: "info", message: "Emergency stop requested. Pending commands and run-owned proxy rules are being revoked." }); }).catch((caught) => { void logCaughtDiagnostic("interface.security_browser.automation_stop_failed", "The autonomous browser run could not be stopped.", caught, "workbench_browser"); setResearchError(errorMessage(caught)); }); }}>Emergency stop</button></div>
          <details><summary>Recent autonomous activity ({sessionAutomationCommands.length} commands · {sessionAutomationRules.filter((rule) => rule.enabled).length} active rules)</summary><ol>{[...sessionAutomationCommands].slice(-8).reverse().map((command) => <li key={command.id}><span className={`browser-action-status ${command.status}`}>{command.status}</span><code>{command.kind}</code><small>{command.error ?? ""}</small></li>)}</ol></details>
        </> : <>
          <p>Start only after opening the intended in-scope page in this desktop identity. The run survives closing this panel, uses credential references only, and cannot expand scope.</p>
          {!desktop ? <p className="browser-automation-mobile-note">Mobile can observe and stop an existing run. Pair a desktop browser to start or execute native commands.</p> : <button className="button primary" type="button" disabled={!activeTab?.created || scopeDecision.state !== "in_scope"} onClick={() => setAutomationFormOpen((value) => !value)}>{automationFormOpen ? "Hide start form" : "Start autonomous web test"}</button>}
          {automationFormOpen && desktop && <form className="browser-automation-form" onSubmit={startAutonomousRun}>
            <label>Target subset<select value={automationTarget} onChange={(event) => setAutomationTarget(event.target.value)} required><option value="">Choose an authorized target</option>{automationTargetOptions.map((target) => <option value={target} key={target}>{target}</option>)}</select></label>
            <label>Investigation runtime<select value={automationRuntimeKey} onChange={(event) => setAutomationRuntimeKey(event.target.value)} required><option value="">Choose an enabled provider or harness</option>{automationRuntimes.map((runtime) => <option key={runtime.key} value={runtime.key}>{aiRuntimeLabel(runtime)}</option>)}</select></label>
            <label>Model<select value={automationModel} onChange={(event) => setAutomationModel(event.target.value)} required disabled={!selectedAutomationRuntime}><option value="">Choose a verified model</option>{selectedAutomationRuntime?.models.map((model) => <option key={model} value={model}>{model}</option>)}</select></label>
            <fieldset><legend>Allowed risk classes</legend>{[["passive", "Passive observation"], ["network_action", "Network actions and replay"], ["credential_use", "Credential use by reference"]].map(([value, label]) => <label key={value}><input type="checkbox" checked={automationRisks.includes(value)} onChange={(event) => setAutomationRisks((current) => event.target.checked ? [...current, value] : current.filter((item) => item !== value))} /><span>{label}</span></label>)}</fieldset>
            {automationRisks.includes("credential_use") && <label>Credential references<input value={automationCredentialRefs} placeholder="vault:reference-1, session:reference-2" onChange={(event) => setAutomationCredentialRefs(event.target.value)} /><small>References only. Never paste a password, cookie, token, or API key.</small></label>}
            <div className="resource-form-grid"><label>Duration (minutes)<input type="number" min={1} max={60} value={automationDuration} onChange={(event) => setAutomationDuration(event.target.value)} /></label><label>Tool-call budget<input type="number" min={1} max={100} value={automationMaxCommands} onChange={(event) => setAutomationMaxCommands(event.target.value)} /></label><label>Request budget<input type="number" min={1} max={1000000} value={automationMaxRequests} onChange={(event) => setAutomationMaxRequests(event.target.value)} /></label></div>
            <p>High-impact actions, persistent changes, destructive changes, and scope changes require a separate durable step-up grant and are not enabled by this form.</p>
            <button className="button primary" type="submit" disabled={automationBusy || !automationRuntimeKey || !automationModel || !automationTarget || !automationRisks.length}>{automationBusy ? <LoaderCircle className="spin" size={14} /> : <Sparkles size={14} />} {automationBusy ? "Starting…" : "Approve and start run"}</button>
          </form>}
        </>}
      </section>
      {desktop && capabilities?.devtools && <button className="button secondary" type="button" disabled={!activeTab?.created} onClick={() => activeTab && void workbenchBrowser.openDevtools(activeTab.id, projectId).catch((caught) => { void logCaughtDiagnostic("interface.security_browser.devtools_open_failed", "Browser DevTools could not be opened.", caught, "workbench_browser"); setError(errorMessage(caught)); })}><Bug size={14} /> Open DevTools</button>}
      {!desktop && activeSession && deviceAddress?.url && <button className="button primary" type="button" onClick={() => { setResearchError(undefined); void api.createSecurityBrowserHandoff(activeSession.id, { requestedByDeviceId: "paired-browser", command: "navigate", tabId: activeTab.id, url: deviceAddress.url }).then(() => { setNotice({ kind: "info", message: "Navigation queued for the desktop browser for five minutes." }); return refreshWorkspace(); }).catch((caught) => { void logCaughtDiagnostic("interface.security_browser.handoff_create_failed", "A browser navigation handoff could not be queued for the desktop.", caught, "workbench_browser"); setResearchError(errorMessage(caught)); }); }}>Send page to desktop</button>}
    </div>}
  </SecurityBrowserWorkspacePanel> : null;

  if (!desktop) return <div ref={browserRootRef} className={`workbench-browser web-browser-fallback${researchOpen ? " research-open" : ""}`} style={researchPanelWidth ? { "--security-browser-panel-width": `${researchPanelWidth}px` } as CSSProperties : undefined}>
    {!researchOpen && transportControls}
    <div className="browser-web-research-bar"><button className="button secondary" type="button" aria-expanded={researchOpen} onClick={() => setResearchOpen((value) => !value)}><Network size={14} /> Research workbench</button><span>Durable history and desktop handoff are available on paired devices.</span></div>
    {error && <div className="browser-notice error" role="alert"><span>{error}</span><button type="button" aria-label="Dismiss browser error" onClick={() => setError(undefined)}><X size={14} /></button></div>}
    {notice && <div className="browser-notice" role="status">
      <span className="browser-notice-icon" aria-hidden="true">{notice.kind === "knowledge" ? <BookOpenCheck size={14} /> : <Check size={14} />}</span>
      <span className="browser-notice-message">{notice.message}</span>
      {notice.kind === "knowledge" && <Link to={`/project?view=sources&source=${encodeURIComponent(notice.sourceId)}`}>View source <ExternalLink size={12} /></Link>}
      <button className="browser-notice-dismiss" type="button" aria-label="Dismiss browser notice" title="Dismiss" onClick={() => setNotice(undefined)}><X size={14} /></button>
    </div>}
    <div className="browser-surface">
      <div className="browser-start">
        <Globe2 size={34} />
        <strong>Browse from this device</strong>
        <p>The isolated embedded webview is a desktop-app capability. From the web interface, open a page in a separate tab or add its URL directly to Project Sources.</p>
        <span className={`browser-start-scope ${scopeBadge.state}`}><ShieldCheck size={14} aria-hidden="true" /> {scopeBadge.label} · {scopeBadge.detail}</span>
        <form onSubmit={openWebAddress}>
          <Search size={16} />
          <input aria-label="Web address" autoFocus={active} value={deviceAddress?.address ?? ""} placeholder="Search or enter an address" onChange={(event) => setDeviceAddressDraft({ projectId, address: event.target.value })} />
          <button className="button primary" type="submit">Open</button>
        </form>
        <button className="button secondary" type="button" disabled={addingKnowledge || !deviceAddress?.address.trim()} onClick={() => void addWebAddressToKnowledge()}>{addingKnowledge ? <LoaderCircle className="spin" size={15} /> : <BookPlus size={15} />} Add to Sources</button>
      </div>
    </div>
    {researchPanel}
  </div>;

  return (
    <div ref={browserRootRef} className={`workbench-browser${researchOpen ? " research-open" : ""}`} style={researchPanelWidth ? { "--security-browser-panel-width": `${researchPanelWidth}px` } as CSSProperties : undefined}>
      <div className="browser-tab-strip" role="tablist" aria-label="Browser tabs">
        {tabs.map((tab) => <div className={tab.id === activeId ? "browser-tab active" : "browser-tab"} key={tab.id}><button type="button" role="tab" aria-selected={tab.id === activeId} title={tab.title} onClick={() => setActiveId(tab.id)}>{tab.loading ? <LoaderCircle className="spin" size={13} /> : <Globe2 size={13} />}<span>{tab.title}</span></button><button type="button" aria-label={`Close ${tab.title}`} onClick={() => void closeTab(tab.id)}><X size={13} /></button></div>)}
        <button className="browser-new-tab" type="button" aria-label="New browser tab" disabled={tabs.length >= MAX_TABS} onClick={() => addTab()}><Plus size={15} /></button>
      </div>
      {!researchOpen && transportControls}
      <div className="browser-toolbar" ref={toolbarRef}>
        <button type="button" aria-label="Back" disabled={!activeTab?.created} onClick={() => void runControl("back")}><ArrowLeft size={16} /></button>
        <button type="button" aria-label="Forward" disabled={!activeTab?.created} onClick={() => void runControl("forward")}><ArrowRight size={16} /></button>
        <button type="button" aria-label={activeTab?.loading ? "Stop loading" : "Reload"} disabled={!activeTab?.created} onClick={() => void runControl(activeTab?.loading ? "stop" : "reload")}>{activeTab?.loading ? <X size={15} /> : <RefreshCw size={15} />}</button>
        <form onSubmit={submit}><Search size={15} aria-hidden="true" /><label className="sr-only" htmlFor="browser-address">Address or search</label><input id="browser-address" value={activeTab?.address ?? ""} placeholder="Search or enter an address" autoComplete="off" spellCheck={false} onChange={(event) => { if (activeTab) { addressDraftRef.current.set(activeTab.id, event.target.value); updateTab(activeTab.id, { address: event.target.value }); } }} /><span className={`browser-scope-badge ${scopeBadge.state}`} title={scopeBadge.detail}><ShieldCheck size={13} aria-hidden="true" /><span>{scopeBadge.label}</span></span></form>
        <button type="button" aria-label="Ask Nebula about the live page" title={scopeDecision.state === "in_scope" ? "Capture rendered text, form metadata, and links for a reviewed chat attachment. Input values and cookies are excluded." : `Live-page AI capture is unavailable until this address is confirmed in scope. ${scopeDecision.detail}`} disabled={!activeTab?.created || activeTab.loading || !activeTab.url || capturingContext || scopeDecision.state !== "in_scope"} onClick={() => void askNebulaAboutCurrentPage()}>{capturingContext ? <LoaderCircle className="spin" size={15} /> : <Sparkles size={15} />}</button>
        {onUploadEvidence && <button type="button" aria-label="Preserve live page as Evidence" title="Preserve a scope-checked semantic page capture as immutable Evidence. Form values and cookies are excluded." disabled={!activeTab?.created || activeTab.loading || !activeTab.url || capturingContext || scopeDecision.state !== "in_scope"} onClick={() => void preserveCurrentPageEvidence()}><BookOpenCheck size={15} /></button>}
        <button type="button" aria-label="Add current page to Project Sources" title="Add this public page to Project Sources" disabled={!activeTab?.created || activeTab.loading || !activeTab.url || addingKnowledge} onClick={() => void addCurrentPageToKnowledge()}>{addingKnowledge ? <LoaderCircle className="spin" size={15} /> : <BookPlus size={15} />}</button>
        <button type="button" className={researchOpen ? "active" : ""} aria-label="Security research workbench" aria-expanded={researchOpen} title="Traffic, replay, actions, identities, and durable session" onClick={() => setResearchOpen((value) => !value)}><Network size={15} /></button>
        <button type="button" aria-label="Clear Project browser data" title="Clear Project browser data" onClick={() => void clearData()}><Trash2 size={15} /></button>
      </div>
      {capabilities?.projectStorage === "ephemeral" && <div className="browser-privacy-notice"><ShieldCheck size={14} /> macOS 13 browser data is isolated and cleared when Nebula closes.</div>}
      {nativeScopeError && <div className="browser-notice error" role="alert"><span><strong>Navigation blocked: browser scope unavailable.</strong> The Project policy and native browser session are out of sync. Existing research records remain available. Reload to refresh Project scope and retry. <small>{nativeScopeError}</small></span><button type="button" disabled={!activeTab?.created} onClick={() => void runControl("reload")}>Reload page</button></div>}
      {error && <div className="browser-notice error" role="alert"><span>{error}</span><button type="button" aria-label="Dismiss browser error" onClick={() => setError(undefined)}><X size={14} /></button></div>}
      {activeTab?.created && activeTab.error && <div className="browser-notice error" role="alert"><span>{activeTab.error}</span><button type="button" aria-label="Dismiss navigation error" onClick={() => updateTab(activeTab.id, { error: undefined })}><X size={14} /></button></div>}
      {notice && <div className="browser-notice" role="status">
        <span className="browser-notice-icon" aria-hidden="true">{notice.kind === "knowledge" ? <BookOpenCheck size={14} /> : notice.kind === "download" ? <Download size={14} /> : <Check size={14} />}</span>
        <span className="browser-notice-message">{notice.message}</span>
        {notice.kind === "download" && <button type="button" onClick={onOpenFiles}>Open Files <ExternalLink size={12} /></button>}
        {notice.kind === "knowledge" && <Link to={`/project?view=sources&source=${encodeURIComponent(notice.sourceId)}`}>View source <ExternalLink size={12} /></Link>}
        <button className="browser-notice-dismiss" type="button" aria-label="Dismiss browser notice" title="Dismiss" onClick={() => setNotice(undefined)}><X size={14} /></button>
      </div>}
      {selectionContext && <section className="browser-selection-assistant" aria-labelledby="browser-selection-title">
        <header>
          <div><MessageSquareText size={16} aria-hidden="true" /><span><h3 id="browser-selection-title">Ask Nebula</h3><small>{assistantRuntimeLabel || "Assistant runtime unavailable"}</small></span></div>
          <button type="button" aria-label="Close Ask Nebula" onClick={closeSelectionAsk}><X size={15} /></button>
        </header>
        <blockquote title={selectionPreview}>{selectionPreview}</blockquote>
        <form onSubmit={submitSelectionAsk}>
          <label className="sr-only" htmlFor="browser-selection-question">Question about selected text</label>
          <textarea id="browser-selection-question" value={selectionQuestion} maxLength={4000} rows={2} disabled={selectionAskState === "sending"} placeholder="Ask about this selection…" onChange={(event) => setSelectionQuestion(event.target.value)} onKeyDown={(event) => {
            if ((event.metaKey || event.ctrlKey) && event.key === "Enter") event.currentTarget.form?.requestSubmit();
          }} />
          {selectionAskState === "sending" ? <button className="button secondary square" type="button" aria-label="Stop response" onClick={() => selectionAbortRef.current?.abort()}><Square size={14} /></button> : <button className="button primary square" type="submit" aria-label={selectionAskState === "failed" ? "Retry question" : "Ask question"} disabled={!selectionQuestion.trim()}><Send size={15} /></button>}
        </form>
        {selectionAskState === "sending" && !selectionAnswer && <div className="browser-selection-progress" role="status"><LoaderCircle className="spin" size={14} /> Nebula is reading the selection…</div>}
        {selectionAnswer && <div className="browser-selection-answer" aria-live="polite">{selectionAnswer}</div>}
        {selectionAskError && <div className="browser-selection-error" role="alert"><span>{selectionAskError}</span>{!onAskSelection && <button className="button secondary" type="button" onClick={() => onAskNebula(selectionContext)}>Configure in Assistant</button>}</div>}
        {selectionSessionId && <footer><span>Saved as a durable conversation.</span><button className="button primary" type="button" onClick={() => onContinueConversation?.(selectionSessionId)}>Continue in Assistant</button></footer>}
      </section>}
      <div className={`browser-surface${activeTab?.created ? " is-live" : ""}`} ref={surfaceRef}>
        {!activeTab?.created && <div className="browser-start"><Globe2 size={34} /><strong>Browse from the Workbench</strong><p>Pages run in an isolated {capabilities?.engine ?? "system webview"} profile for the selected research identity. Nebula captures live page context only when you ask.</p><span className={`browser-start-scope ${scopeBadge.state}`}><ShieldCheck size={14} aria-hidden="true" /> {scopeBadge.label} · {scopeBadge.detail}</span><form onSubmit={submit}><Search size={16} /><input aria-label="Start browsing" autoFocus={active} value={activeTab?.address ?? ""} placeholder={!sessionHydrated || !deviceId ? "Loading isolated identity…" : "Search or enter an address"} disabled={!sessionHydrated || !activeIdentity || !deviceId} onChange={(event) => { if (activeTab) { addressDraftRef.current.set(activeTab.id, event.target.value); updateTab(activeTab.id, { address: event.target.value }); } }} /><button className="button primary" type="submit" disabled={!sessionHydrated || !activeIdentity || !deviceId}>Go</button></form>{activeTab?.error && <small role="alert">{activeTab.error}</small>}</div>}
      </div>
      {researchPanel}
    </div>
  );
}
