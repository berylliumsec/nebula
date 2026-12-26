import {
  createContext,
  type PropsWithChildren,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ApiClient } from "../api/client";
import { NebulaEventStream, type StreamState } from "../api/events";
import { providerVerificationModel } from "../api/providerCapabilities";
import { providerWithDiscoveredModels, providersWithDiscoveredModels } from "../api/providerRuntime";
import { resolveApiRuntime, type ApiRuntime } from "../api/runtime";
import { browserEntryFetch } from "../api/workbenchBrowserEntry";
import { sameJson } from "../api/visiblePoll";
import { isProjectRuntimeUnavailable } from "../api/projectRuntime";
import { useProjectRuntimeRecovery } from "../hooks/useProjectRuntime";
import { setCoreDiagnosticsHealth } from "../diagnostics";
import { projectIdFromPath, projectSurface } from "../resourceRoutes";
import { readStorage, removeStorage, writeStorage } from "./browserStorage";
import type {
  AgentRunSummary,
  ApprovalDecisionRequest,
  ApprovalSummary,
  AssetSummary,
  AssetCreateRequest,
  EngagementCreateRequest,
  EngagementSummary,
  EvidenceSummary,
  EvidenceUploadRequest,
  FindingCreateRequest,
  FindingSummary,
  FindingUpdateRequest,
  HarnessProfile,
  HealthResponse,
  KnowledgeIngestRequest,
  KnowledgeSource,
  KnowledgeUrlIngestRequest,
  LibraryIngestRequest,
  LibraryItem,
  MissionCreateRequest,
  ObservationSummary,
  ObservationCreateRequest,
  ObservationUpdateRequest,
  OperatorProfile,
  Page,
  OperatorProfileCreateRequest,
  OperatorProfileUpdateRequest,
  ProviderCatalogEntry,
  ProviderCreateRequest,
  ProviderHealth,
  ProviderUpdateRequest,
  RunEvent,
  ReportCreateRequest,
  ReportSummary,
  ReportUpdateRequest,
  RunStopRequest,
  SetupStatus,
} from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { useCoreConnectionMonitor } from "./useCoreConnectionMonitor";
import { forgetNavigation, rememberProject, rememberedNavigation, type NavigationScope } from "./navigationContinuity";

type CoreState = "checking" | "online" | "offline";
export type WorkspaceState = "starting" | "bootstrapping" | "ready" | "degraded" | "failed";
export type ResourceLoadState = "loading" | "ready" | "empty" | "failed";
export type WorkspaceResource = "projects" | "providers" | "harnesses" | "providerCatalog" | "operators" | "setup" | "activity" | "approvals" | "assets" | "findings" | "evidence" | "notes" | "sources" | "library" | "reports";
export interface ResourceStatus {
  state: ResourceLoadState;
  error?: unknown;
}

const workspaceResources: WorkspaceResource[] = ["projects", "providers", "harnesses", "providerCatalog", "operators", "setup", "activity", "approvals", "assets", "findings", "evidence", "notes", "sources", "library", "reports"];
const initialResourceStatus = Object.fromEntries(workspaceResources.map((key) => [key, { state: "loading" }])) as Record<WorkspaceResource, ResourceStatus>;

function missionIdFromUrl(): string {
  if (typeof window === "undefined") return "";
  return new URLSearchParams(window.location.search).get("mission") ?? "";
}

function writeMissionIdToUrl(id: string, mode: "push" | "replace" = "replace") {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  if (id) url.searchParams.set("mission", id);
  else url.searchParams.delete("mission");
  window.history[mode === "push" ? "pushState" : "replaceState"]({}, "", `${url.pathname}${url.search}${url.hash}`);
}

interface WorkspaceContextValue {
  api?: ApiClient;
  continuityScope?: NavigationScope;
  runtime?: ApiRuntime;
  coreState: CoreState;
  workspaceState: WorkspaceState;
  coreError?: string;
  health?: HealthResponse;
  setupStatus?: SetupStatus;
  resourceStatus: Record<WorkspaceResource, ResourceStatus>;
  engagements: EngagementSummary[];
  archivedEngagements: EngagementSummary[];
  deleteArchivedEngagement: (id: string, expectedRevision?: number) => Promise<void>;
  setEngagementArchived: (id: string, archived: boolean, expectedRevision?: number) => Promise<string | undefined>;
  /** Mark a whole project high or normal priority; its chats' waiting work is taken first. */
  setEngagementPriority: (id: string, high: boolean) => Promise<void>;
  renameEngagementAtRevision: (id: string, name: string, expectedRevision: number) => Promise<EngagementSummary>;
  refreshProjectLifecycle: (id: string) => ReturnType<ApiClient["getProjectLifecycle"]>;
  operatorProfiles: OperatorProfile[];
  activeOperator?: OperatorProfile;
  engagement?: EngagementSummary;
  approvals: ApprovalSummary[];
  assets: AssetSummary[];
  findings: FindingSummary[];
  /** The newest Evidence page plus any further pages the operator loaded. */
  evidence: EvidenceSummary[];
  /** True while Core has older Evidence than `evidence` holds. */
  evidenceHasMore?: boolean;
  /** Read the next, older Evidence page into `evidence`. */
  loadMoreEvidence?: () => Promise<void>;
  observations: ObservationSummary[];
  reports: ReportSummary[];
  providers: ProviderHealth[];
  harnesses: HarnessProfile[];
  refreshHarnesses: () => Promise<HarnessProfile[]>;
  applyHarnessToolSharing: (updated: HarnessProfile) => void;
  providerCatalog: ProviderCatalogEntry[];
  knowledgeSources: KnowledgeSource[];
  libraryItems: LibraryItem[];
  previewMode: boolean;
  resolveApproval: (id: string, request: ApprovalDecisionRequest) => Promise<void>;
  refreshProvider: (id: string) => Promise<void>;
  applyProviderToolSharing: (updated: ProviderHealth) => void;
  reverifyProvider: (id: string, model?: string) => Promise<void>;
  addProvider: (request: ProviderCreateRequest) => Promise<void>;
  updateProvider: (id: string, request: ProviderUpdateRequest) => Promise<ProviderHealth>;
  setProviderEnabled: (id: string, enabled: boolean, expectedRevision: number) => Promise<ProviderHealth>;
  setProviderHold: (id: string, held: boolean, reason?: string) => Promise<ProviderHealth>;
  deleteProvider: (id: string, expectedRevision: number) => Promise<void>;
  selectEngagement: (id: string) => void;
  createEngagement: (request: EngagementCreateRequest, options?: { select?: boolean }) => Promise<EngagementSummary>;
  addAsset: (request: AssetCreateRequest) => Promise<AssetSummary>;
  createFinding: (request: FindingCreateRequest) => Promise<FindingSummary>;
  updateFinding: (id: string, request: FindingUpdateRequest) => Promise<FindingSummary>;
  uploadEvidence: (request: EvidenceUploadRequest) => Promise<EvidenceSummary>;
  createObservation: (request: ObservationCreateRequest) => Promise<ObservationSummary>;
  updateObservation: (id: string, request: ObservationUpdateRequest) => Promise<ObservationSummary>;
  deleteObservation: (id: string, expectedRevision: number) => Promise<void>;
  startMission: (request: MissionCreateRequest) => Promise<AgentRunSummary>;
  retryMission: (id: string, allowCloudToolResults?: boolean) => Promise<AgentRunSummary>;
  stopMission: (id: string, request?: RunStopRequest) => Promise<AgentRunSummary>;
  deleteMission: (id: string) => Promise<void>;
  createOperatorProfile: (request: OperatorProfileCreateRequest) => Promise<OperatorProfile>;
  updateOperatorProfile: (id: string, request: OperatorProfileUpdateRequest) => Promise<OperatorProfile>;
  activateOperatorProfile: (id: string, expectedRevision?: number) => Promise<OperatorProfile>;
  deleteOperatorProfile: (id: string, expectedRevision?: number) => Promise<void>;
  createReport: (request: ReportCreateRequest) => Promise<ReportSummary>;
  updateReport: (id: string, request: ReportUpdateRequest) => Promise<ReportSummary>;
  adoptConfirmedReport: (report: ReportSummary) => void;
  deleteReport: (id: string, engagementId: string, expectedRevision: number) => Promise<void>;
  signOffReport: (id: string, expectedRevision: number, operatorId: string, attestation?: string) => Promise<ReportSummary>;
  ingestKnowledgeSource: (request: KnowledgeIngestRequest) => Promise<KnowledgeSource>;
  ingestKnowledgeUrlSource: (request: KnowledgeUrlIngestRequest) => Promise<KnowledgeSource>;
  reindexKnowledgeSource: (id: string) => Promise<KnowledgeSource>;
  removeKnowledgeSource: (id: string) => Promise<void>;
  ingestLibraryItem: (request: LibraryIngestRequest) => Promise<LibraryItem>;
  reindexLibraryItem: (id: string) => Promise<LibraryItem>;
  removeLibraryItem: (id: string) => Promise<void>;
  refreshSetupRuntime: () => Promise<void>;
  reconnect: () => void;
  retryResource: (resource: WorkspaceResource) => Promise<void>;
}

const WorkspaceContext = createContext<WorkspaceContextValue | undefined>(undefined);
interface WorkspaceMissionsValue {
  run?: AgentRunSummary;
  runs: AgentRunSummary[];
  selectMission: (id: string) => void;
  streamState: StreamState;
}
const WorkspaceMissionsContext = createContext<WorkspaceMissionsValue | undefined>(undefined);
const WorkspaceEventsContext = createContext<RunEvent[] | undefined>(undefined);

/** The project the operator last worked in, if browser storage remembers one. */
export function rememberedProjectId(scope?: NavigationScope): string | undefined {
  return rememberedNavigation(scope)?.projectId;
}

export function WorkspaceProvider({ children }: PropsWithChildren) {
  const [runtime, setRuntime] = useState<ApiRuntime>();
  const [api, setApi] = useState<ApiClient>();
  const [continuityScope, setContinuityScope] = useState<NavigationScope>();
  const continuityScopeRef = useRef<NavigationScope | undefined>(undefined);
  const [workspaceState, setWorkspaceState] = useState<WorkspaceState>("starting");
  const coreState: CoreState = workspaceState === "starting" ? "checking" : workspaceState === "failed" ? "offline" : "online";
  const workspaceAvailable = workspaceState === "ready" || workspaceState === "degraded";
  const [coreError, setCoreError] = useState<string>();
  const [health, setHealth] = useState<HealthResponse>();
  const [setupStatus, setSetupStatus] = useState<SetupStatus>();
  const [resourceStatus, setResourceStatus] = useState<Record<WorkspaceResource, ResourceStatus>>(initialResourceStatus);
  // Project collections whose read found the project's worker idle or starting.
  // They stay loading, not failed, and read again when the runtime answers.
  const runtimeWaitingResources = useRef(new Set<WorkspaceResource>());
  const [resourceRuntimeWait, setResourceRuntimeWait] = useState(0);
  const awaitProjectRuntime = useCallback((resource: WorkspaceResource) => {
    runtimeWaitingResources.current.add(resource);
    setResourceStatus((current) => current[resource]?.state === "loading" ? current : { ...current, [resource]: { state: "loading" } });
    setResourceRuntimeWait((value) => value || 1);
  }, []);
  const [engagements, setEngagements] = useState<EngagementSummary[]>([]);
  const [operatorProfiles, setOperatorProfiles] = useState<OperatorProfile[]>([]);
  const [engagement, setEngagement] = useState<EngagementSummary>();
  // The selected project now, for reads that finish after the operator switched projects.
  const selectedProjectIdRef = useRef<string | undefined>(undefined);
  selectedProjectIdRef.current = engagement?.id;
  // A read or write can finish after the operator selected another project. Its
  // records join the project collections only while their own project is shown.
  const showsProject = useCallback((projectId: string) => selectedProjectIdRef.current === projectId, []);
  const [run, setRun] = useState<AgentRunSummary>();
  const [runs, setRuns] = useState<AgentRunSummary[]>([]);
  const [streamState, setStreamState] = useState<StreamState>("closed");
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [approvals, setApprovals] = useState<ApprovalSummary[]>([]);
  const [assets, setAssets] = useState<AssetSummary[]>([]);
  const [findings, setFindings] = useState<FindingSummary[]>([]);
  // Evidence loads one page at a time: a project can hold hundreds of
  // thousands of records, and reading them all held the project's worker.
  const [evidenceState, setEvidenceState] = useState<{ items: EvidenceSummary[]; cursor?: string }>({ items: [] });
  const evidence = evidenceState.items;
  const evidenceStateRef = useRef(evidenceState);
  evidenceStateRef.current = evidenceState;
  const evidenceMoreLoad = useRef<{ projectId: string; load: Promise<void> } | undefined>(undefined);
  const [observations, setObservations] = useState<ObservationSummary[]>([]);
  const [reports, setReports] = useState<ReportSummary[]>([]);
  const [providers, setProviders] = useState<ProviderHealth[]>([]);
  const providersRef = useRef(providers);
  providersRef.current = providers;
  const [harnesses, setHarnesses] = useState<HarnessProfile[]>([]);
  const harnessRefreshGeneration = useRef(0);
  const [providerCatalog, setProviderCatalog] = useState<ProviderCatalogEntry[]>([]);
  const [knowledgeSources, setKnowledgeSources] = useState<KnowledgeSource[]>([]);
  const [libraryItems, setLibraryItems] = useState<LibraryItem[]>([]);
  const [attempt, setAttempt] = useState(0);
  const [streamAttempt, setStreamAttempt] = useState(0);
  const [selectedEngagementId, setSelectedEngagementId] = useState(() => (
    projectIdFromPath(window.location.pathname) ?? ""
  ));
  // Learning the authenticated saved project must not abort its own first
  // resource load. Only an explicit switch starts another project bootstrap.
  const [projectSelection, setProjectSelection] = useState(0);
  const [selectedMissionId, setSelectedMissionId] = useState(() => missionIdFromUrl() || readStorage("nebula.mission") || "");
  const selectedMissionIdRef = useRef(selectedMissionId);
  selectedMissionIdRef.current = selectedMissionId;
  const runtimeResolution = useRef<Promise<ApiRuntime> | undefined>(undefined);
  const bootstrappedAttempt = useRef<number | undefined>(undefined);
  const connectionLost = useRef(false);

  const loseConnection = useCallback((message: string) => {
    connectionLost.current = true;
    setCoreError(message);
    setWorkspaceState("failed");
    setStreamState("closed");
  }, []);

  useEffect(() => {
    if (connectionLost.current) return;
    if (workspaceState !== "ready" && workspaceState !== "degraded") return;
    const degraded = health?.status === "degraded"
      || setupStatus?.core.status !== "ready"
      || Object.values(resourceStatus).some((status) => status.state === "failed");
    setWorkspaceState(degraded ? "degraded" : "ready");
  }, [health, resourceStatus, setupStatus, workspaceState]);

  const reconnect = useCallback(() => {
    // Keep outage polling armed if this attempt fails while Core is still down.
    setWorkspaceState("starting");
    setCoreError(undefined);
    setResourceStatus((current) => Object.fromEntries(Object.entries(current).map(([key, value]) => [key, value.state === "failed" ? { state: "loading" } : value])) as Record<WorkspaceResource, ResourceStatus>);
    runtimeResolution.current = undefined;
    setAttempt((value) => value + 1);
  }, []);

  const observeHealth = useCallback((nextHealth: HealthResponse) => {
    // The same answer every five seconds must not re-render the workspace.
    setHealth((current) => sameJson(current, nextHealth) ? current : nextHealth);
    setCoreDiagnosticsHealth(nextHealth);
    // Successful reachability restores saved state, never execution. A browser
    // online event alone is not proof that this Core is reachable again.
    if (connectionLost.current || (health?.apiReady === false && nextHealth.apiReady !== false)) reconnect();
  }, [reconnect, health?.apiReady]);
  useCoreConnectionMonitor(api,
    workspaceState === "ready" || workspaceState === "degraded" || (workspaceState === "failed" && connectionLost.current),
    observeHealth, loseConnection);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    runtimeWaitingResources.current.clear();
    setResourceRuntimeWait(0);

    void (async () => {
      const switching = bootstrappedAttempt.current === attempt && api !== undefined;
      let nextApi: ApiClient;
      if (!switching) {
        runtimeResolution.current ??= resolveApiRuntime();
        const resolved = await runtimeResolution.current;
        if (!active) return;
        setRuntime(resolved);
        if (resolved.state !== "ready") {
          setCoreError(resolved.message ?? "Nebula Core could not be started.");
          setWorkspaceState("failed");
          return;
        }
        nextApi = new ApiClient({
          baseUrl: resolved.baseUrl, token: resolved.token,
          fetch: resolved.mode === "browser" ? browserEntryFetch(resolved.baseUrl, resolved.token) : undefined,
        });
        setApi(nextApi);
      } else {
        nextApi = api;
      }
      try {
        const loadErrors: string[] = [];
        let nextHealth = health;
        let nextEngagement: EngagementSummary | undefined;
        if (switching) {
          nextEngagement = engagements.find((item) => item.id === selectedEngagementId && item.status !== "archived");
        } else {
          nextHealth = await nextApi.health(controller.signal);
          if (!active) return;
          const previousScope = continuityScopeRef.current;
          const scope = await nextApi.initializeContinuity();
          if (!active) return;
          continuityScopeRef.current = scope;
          setContinuityScope(scope);
          // Clear local request records Core has finished; failures only leave them for the next start.
          if (scope.persistent) void nextApi.reconcilePendingRequests(controller.signal).catch((caught) => {
            if (!controller.signal.aborted) logCaughtDiagnostic("interface.continuity.saved_requests_reconcile_failed", "Saved request records could not be cleared.", caught, "saved-requests-reconcile");
          });
          setCoreDiagnosticsHealth(nextHealth);
          setHealth(nextHealth);
          if (nextHealth.apiReady === false) {
            connectionLost.current = false;
            setCoreError(nextHealth.apiAdmission === "starting" ? "Core is starting."
              : nextHealth.apiAdmission === "stopping" ? "Core is stopping."
              : "Core needs a memory budget before the workspace can start.");
            setWorkspaceState("degraded");
            return;
          }
          setWorkspaceState("bootstrapping");

          const projects = Promise.allSettled([nextApi.listEngagements(controller.signal)]);
          setResourceStatus((current) => ({
            ...current,
            providers: {state: "loading"},
            harnesses: {state: "loading"},
          }));
          // Publish the runtime profiles as soon as their own reads end: a
          // slow catalog read below must not leave every runtime picker empty.
          const runtimeProfiles = Promise.allSettled([
            nextApi.listProviders(controller.signal),
            nextApi.listHarnesses(controller.signal),
          ]).then(([providerResult, harnessResult]) => {
            if (!active) return;
            if (providerResult.status === "fulfilled") {
              const items = providerResult.value.items;
              setProviders((current) => providersWithDiscoveredModels(current, items));
            } else {
              setProviders([]);
              loadErrors.push("model providers");
            }
            setHarnesses(harnessResult.status === "fulfilled" ? harnessResult.value : []);
            if (harnessResult.status === "rejected") loadErrors.push("harnesses");
            setResourceStatus((current) => ({
              ...current,
              providers: providerResult.status === "fulfilled" ? { state: providerResult.value.items.length ? "ready" : "empty" } : { state: "failed", error: providerResult.reason },
              harnesses: harnessResult.status === "fulfilled" ? { state: harnessResult.value.length ? "ready" : "empty" } : { state: "failed", error: harnessResult.reason },
            }));
          });
          const otherCatalogs = Promise.allSettled([
            nextApi.listProviderCatalog(controller.signal),
            nextApi.listOperatorProfiles(controller.signal),
            nextApi.setupStatus(controller.signal),
            nextApi.listLibraryItems(controller.signal),
          ]);
          const [engagementResult] = await projects;
          if (!active) return;

          const engagementItems = engagementResult.status === "fulfilled" ? engagementResult.value.items : [];
          if (engagementResult.status === "rejected") loadErrors.push("projects");
          const storedProjectId = rememberedProjectId(scope) || "";
          const availableEngagements = engagementItems.filter((item) => item.status !== "archived");
          const projectForLocation = () => {
            const urlProjectId = projectIdFromPath(window.location.pathname);
            const rememberedId = urlProjectId || storedProjectId || (previousScope?.key === scope.key ? selectedEngagementId : "");
            return availableEngagements.find((item) => item.id === rememberedId)
              ?? (urlProjectId ? undefined : availableEngagements[0]);
          };
          nextEngagement = projectForLocation();
          const query = new URLSearchParams(window.location.search);
          const openSavedChat = nextEngagement && query.get("view") === "chat" && Boolean(query.get("session"))
            && window.location.pathname === projectSurface(nextEngagement.id, "workbench");
          if (!openSavedChat) {
            await Promise.all([runtimeProfiles, otherCatalogs]);
            if (!active) return;
            nextEngagement = projectForLocation();
          }
          setEngagements(engagementItems);
          if (nextEngagement && nextEngagement.id !== selectedEngagementId) {
            setSelectedEngagementId(nextEngagement.id);
          }
          if (nextEngagement) rememberProject(scope, nextEngagement.id);
          // An unknown or archived project must not replace the remembered one.
          if (engagementResult.status === "fulfilled" && !nextEngagement && !availableEngagements.some((item) => item.id === storedProjectId)) forgetNavigation(scope);
          setResourceStatus((current) => ({
            ...current,
            projects: engagementResult.status === "fulfilled" ? { state: engagementItems.length ? "ready" : "empty" } : { state: "failed", error: engagementResult.reason },
          }));

          // An authenticated saved chat can show its transcript once the URL's
          // project resolves. Runtime profiles continue loading for the composer.
          if (openSavedChat) setEngagement(nextEngagement);

          await runtimeProfiles;
          if (!active) return;

          const [catalogResult, operatorResult, setupResult, libraryResult] = await otherCatalogs;
          if (!active) return;
          if (catalogResult.status === "fulfilled") setProviderCatalog(catalogResult.value);
          else {
            setProviderCatalog([]);
            loadErrors.push("provider catalog");
          }
          if (operatorResult.status === "fulfilled") setOperatorProfiles(operatorResult.value);
          else {
            setOperatorProfiles([]);
            loadErrors.push("operator profiles");
          }
          if (setupResult.status === "fulfilled") {
            setSetupStatus(setupResult.value);
            if (setupResult.value.core.status !== "ready") loadErrors.push("setup");
          } else {
            setSetupStatus(undefined);
            loadErrors.push("setup status");
          }
          if (libraryResult.status === "fulfilled") setLibraryItems(libraryResult.value.items);
          else {
            setLibraryItems([]);
            loadErrors.push("library");
          }
          setResourceStatus((current) => ({
            ...current,
            providerCatalog: catalogResult.status === "fulfilled" ? { state: catalogResult.value.length ? "ready" : "empty" } : { state: "failed", error: catalogResult.reason },
            operators: operatorResult.status === "fulfilled" ? { state: operatorResult.value.length ? "ready" : "empty" } : { state: "failed", error: operatorResult.reason },
            setup: setupResult.status === "fulfilled" ? { state: "ready" } : { state: "failed", error: setupResult.reason },
            library: libraryResult.status === "fulfilled" ? { state: libraryResult.value.items.length ? "ready" : "empty" } : { state: "failed", error: libraryResult.reason },
          }));
        }

        let nextRun: AgentRunSummary | undefined;
        setApprovals([]);
        setAssets([]);
        setFindings([]);
        setEvidenceState({ items: [] });
        setObservations([]);
        setKnowledgeSources([]);
        setReports([]);
        setRuns([]);
        setResourceStatus((current) => ({
          ...current,
          ...Object.fromEntries(["activity", "approvals", "assets", "findings", "evidence", "notes", "sources", "reports"]
            .map((resource) => [resource, { state: "loading" }])),
        } as Record<WorkspaceResource, ResourceStatus>));

        // The project and core catalogs are ready. A large project collection
        // can take many pages to load, so publish the workspace now and keep
        // each collection's own loading, failure, and retry state visible.
        setEngagement(nextEngagement);
        if (!switching) bootstrappedAttempt.current = attempt;
        connectionLost.current = false;
        setWorkspaceState(nextHealth?.status === "degraded" || loadErrors.length > 0 ? "degraded" : "ready");
        setCoreError(loadErrors.length
          ? undefined
          : nextHealth?.status === "degraded" ? "Nebula Core reported limited availability." : undefined);

        if (nextEngagement) {
          const observationLoad = nextApi.listObservations(nextEngagement.id, controller.signal);
          void observationLoad.then((value) => {
            if (!active) return;
            setObservations(value.items);
            setResourceStatus((current) => ({ ...current, notes: { state: value.items.length ? "ready" : "empty" } }));
          }, (error: unknown) => {
            if (!active) return;
            // diagnostic-expected: the client recorded this read; notes read again when the project runtime answers.
            if (isProjectRuntimeUnavailable(error)) { awaitProjectRuntime("notes"); return; }
            setResourceStatus((current) => ({ ...current, notes: { state: "failed", error } }));
          });
          const detailResults = await Promise.allSettled([
            nextApi.listRuns(nextEngagement.id, controller.signal),
            nextApi.listApprovals(nextEngagement.id, controller.signal),
            nextApi.listAssets(nextEngagement.id, controller.signal),
            nextApi.listFindings(nextEngagement.id, controller.signal),
            nextApi.listEvidence(nextEngagement.id, controller.signal),
            observationLoad,
            nextApi.listKnowledgeSources(nextEngagement.id, controller.signal),
            nextApi.listReports(nextEngagement.id, controller.signal),
          ]);
          // A browser outage can arrive while project collections are loading.
          // Keep the observed connection loss until a successful health check
          // starts a fresh bootstrap.
          if (!active || connectionLost.current) return;
          const labels = ["activity", "approvals", "assets", "findings", "evidence", "notes", "sources", "reports"] as const;
          // An idle project's worker is not a failure: those collections load when it answers.
          const waiting = new Set(labels.filter((_label, index) => index !== 5
            && detailResults[index].status === "rejected" && isProjectRuntimeUnavailable((detailResults[index] as PromiseRejectedResult).reason)));
          detailResults.forEach((result, index) => {
            if (result.status === "rejected" && !waiting.has(labels[index]) && !isProjectRuntimeUnavailable(result.reason)) loadErrors.push(labels[index]);
          });
          setResourceStatus((current) => ({
            ...current,
            ...Object.fromEntries(detailResults.flatMap((result, index) => index === 5 || waiting.has(labels[index]) ? [] : [[labels[index], result.status === "fulfilled" ? { state: result.value.items.length ? "ready" : "empty" } : { state: "failed", error: result.reason }]])),
          }));
          waiting.forEach((resource) => awaitProjectRuntime(resource));
          const [runResult, approvalResult, assetResult, findingResult, evidenceResult, , knowledgeResult, reportResult] = detailResults;
          if (runResult.status === "fulfilled") {
            setRuns(runResult.value.items);
            nextRun = runResult.value.items.find((item) => item.id === selectedMissionIdRef.current)
              ?? runResult.value.items[runResult.value.items.length - 1];
            setSelectedMissionId(nextRun?.id ?? "");
            const requestedMissionId = missionIdFromUrl();
            if (nextRun && requestedMissionId !== nextRun.id) writeMissionIdToUrl(nextRun.id);
            if (!nextRun && requestedMissionId) writeMissionIdToUrl("");
          }
          if (approvalResult.status === "fulfilled") setApprovals(approvalResult.value.items);
          if (assetResult.status === "fulfilled") setAssets(assetResult.value.items);
          if (findingResult.status === "fulfilled") setFindings(findingResult.value.items);
          if (evidenceResult.status === "fulfilled") setEvidenceState({ items: evidenceResult.value.items, cursor: evidenceResult.value.nextCursor });
          if (knowledgeResult.status === "fulfilled") setKnowledgeSources(knowledgeResult.value.items);
          if (reportResult.status === "fulfilled") setReports(reportResult.value.items);
        }

        setRun(nextRun);
        const degraded = nextHealth?.status === "degraded" || loadErrors.length > 0;
        setWorkspaceState(degraded ? "degraded" : "ready");
        setCoreError(loadErrors.length
          ? undefined
          : nextHealth?.status === "degraded" ? "Nebula Core reported limited availability." : undefined);
        setEvents([]);

      } catch (error) {
        void logCaughtDiagnostic("interface.workspace_context.caught_failure_04", "A handled interface operation failed.", error, "workspace_context");
        if (active) {
          setCoreError(error instanceof Error ? error.message : "Nebula Core could not be reached.");
          setWorkspaceState("failed");
          setStreamState("closed");
        }
      }
    })();

    return () => {
      active = false;
      controller.abort();
    };
  }, [attempt, projectSelection]);

  // A mission change only replays that mission's events. It does not discard
  // project data or repeat the Core/catalog bootstrap.
  useEffect(() => {
    if (!api || !engagement || !run || run.engagementId !== engagement.id || !workspaceAvailable) {
      setStreamState("unsupported");
      return;
    }
    const controller = new AbortController();
    const projectId = engagement.id;
    const runId = run.id;
    let refreshing = false;
    let refreshPending = false;
    let replaying = true;
    const refreshMissions = async () => {
      refreshPending = true;
      if (refreshing) return;
      refreshing = true;
      try {
        while (!controller.signal.aborted && refreshPending) {
          refreshPending = false;
          const page = await api.listRuns(projectId, controller.signal);
          if (controller.signal.aborted) return;
          setRuns((current) => sameJson(current, page.items) ? current : page.items);
          const selected = page.items.find((item) => item.id === runId);
          setRun((current) => sameJson(current, selected) ? current : selected);
          const activityState = page.items.length ? "ready" : "empty";
          setResourceStatus((current) => current.activity.state === activityState
            ? current : { ...current, activity: { state: activityState } });
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          // diagnostic-expected: the client recorded this read; activity reads again when the project runtime answers.
          if (isProjectRuntimeUnavailable(error)) { awaitProjectRuntime("activity"); return; }
          void logCaughtDiagnostic("interface.workspace.mission_refresh_failed", "Mission state could not be refreshed from Core.", error, "workspace_context");
          setResourceStatus((current) => ({ ...current, activity: { state: "failed", error } }));
        }
      } finally {
        refreshing = false;
      }
    };
    let readingResults = false;
    let resultsPending = false;
    // One read at a time: events that arrive during it, or during a replay, share the next one.
    const refreshResults = async () => {
      resultsPending = true;
      if (readingResults || replaying) return;
      readingResults = true;
      const read = async <T,>(resource: "findings" | "evidence", load: Promise<Page<T>>, apply: (page: Page<T>) => void) => {
        try {
          const page = await load;
          if (controller.signal.aborted) return;
          apply(page);
          const state = page.items.length ? "ready" : "empty";
          setResourceStatus((current) => current[resource].state === state ? current : { ...current, [resource]: { state } });
        } catch (error) {
          if (controller.signal.aborted) return; // diagnostic-expected: another mission or project supersedes this read.
          // diagnostic-expected: the client recorded this read; the collection reads again when the project runtime answers.
          if (isProjectRuntimeUnavailable(error)) { awaitProjectRuntime(resource); return; }
          void logCaughtDiagnostic(`interface.workspace.${resource}_refresh_failed`, `Mission ${resource} could not be refreshed from Core.`, error, "workspace_context");
        }
      };
      while (!controller.signal.aborted && resultsPending && !replaying) {
        resultsPending = false;
        await Promise.all([
          read("findings", api.listFindings(projectId, controller.signal), (page) => setFindings((current) => sameJson(current, page.items) ? current : page.items)),
          // Keep the older pages the operator loaded; a new record only adds to the newest page.
          read("evidence", api.listEvidence(projectId, controller.signal), (page) => setEvidenceState((current) => {
            const next = current.items.length
              ? { items: mergeEvidencePages(page.items, current.items), cursor: current.cursor }
              : { items: page.items, cursor: page.nextCursor };
            return sameJson(current, next) ? current : next;
          })),
        ]);
      }
      readingResults = false;
    };
    const eventStream = new NebulaEventStream({
      apiBaseUrl: api.baseUrl,
      token: api.getToken(),
      cursor: { after: 0, engagementId: projectId, runId },
      onStateChange: (state) => {
        if (state === "connecting" || state === "reconnecting") replaying = true;
        setStreamState(state);
      },
      onReplayComplete: () => {
        replaying = false;
        void refreshMissions();
        if (resultsPending) void refreshResults();
      },
      onEvent: (event) => {
        setEvents((current) => [event, ...current].slice(0, 100));
        if (!replaying && /^(run|task|stage|approval)\.|^harness\.usage$/.test(event.kind)) void refreshMissions();
        // Core retires the open approvals of an ended run without an event each.
        if (/^approval\.(requested|resolved|expired)$|^run\.(completed|failed|cancelled)$/.test(event.kind)) {
          void api.listApprovals(projectId, controller.signal)
            .then((page) => { if (!controller.signal.aborted) setApprovals(page.items); })
            .catch((caughtError) => {
              if (!controller.signal.aborted) void logCaughtDiagnostic("interface.workspace_context.caught_failure_01", "A handled interface operation failed.", caughtError, "workspace_context");
            });
        }
        if (SAVED_RESULT_EVENT.test(event.kind)) void refreshResults();
      },
    });
    eventStream.connect();
    return () => { controller.abort(); eventStream.disconnect(); };
  }, [api, engagement?.id, run?.id, streamAttempt, workspaceAvailable]);

  useEffect(() => {
    if (!selectedMissionId) return;
    const selected = runs.find((item) => item.id === selectedMissionId);
    if (selected && selected.id !== run?.id) {
      setRun(selected);
      setEvents([]);
    }
  }, [selectedMissionId, runs, run?.id]);

  const selectMission = useCallback((id: string) => {
    if (!id || id === selectedMissionId) return;
    writeStorage("nebula.mission", id);
    writeMissionIdToUrl(id, "push");
    setRun(runs.find((item) => item.id === id));
    setEvents([]);
    setSelectedMissionId(id);
  }, [runs, selectedMissionId]);

  useEffect(() => {
    const onPopState = () => {
      const id = missionIdFromUrl();
      if (id && id !== selectedMissionId) setSelectedMissionId(id);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [selectedMissionId]);

  useEffect(() => {
    if (!api || workspaceState === "failed" || !["detecting_runner", "preparing_image"].includes(setupStatus?.terminal.status ?? "")) return;
    let active = true;
    let timer: number | undefined;
    const poll = () => {
      timer = globalThis.setTimeout(() => {
        void api.setupStatus()
          .then((next) => {
            if (!active) return;
            setSetupStatus(next);
            if (["detecting_runner", "preparing_image"].includes(next.terminal.status)) poll();
          })
          .catch((caughtError) => {
            void logCaughtDiagnostic("interface.workspace_context.caught_failure_05", "A handled interface operation failed.", caughtError, "workspace_context");
            if (active) poll();
          });
      }, 1_000);
    };
    poll();
    return () => {
      active = false;
      if (timer !== undefined) globalThis.clearTimeout(timer);
    };
  }, [api, setupStatus?.terminal.status, workspaceState]);

  const refreshSetupRuntime = useCallback(async () => {
    if (!api || workspaceState === "failed") throw new Error("Nebula Core must be available to check Terminal setup.");
    const next = await api.refreshSetupRuntime();
    setSetupStatus(next);
  }, [api, workspaceState]);

  const refreshHarnesses = useCallback(async () => {
    if (!api || coreState !== "online") throw new Error("Core must be available to refresh agent harnesses.");
    const generation = ++harnessRefreshGeneration.current;
    setResourceStatus(current => ({ ...current, harnesses: { state: "loading" } }));
    try {
      const next = await api.listHarnesses();
      if (generation === harnessRefreshGeneration.current) {
        setHarnesses(next);
        setResourceStatus(current => ({ ...current, harnesses: { state: next.length ? "ready" : "empty" } }));
      }
      return next;
    } catch (error) {
      if (generation === harnessRefreshGeneration.current) {
        // Keep the last successful catalog while exposing a retryable failure.
        setResourceStatus(current => ({ ...current, harnesses: { state: "failed", error } }));
        void logCaughtDiagnostic("interface.workspace.harness_catalog_failed", "Agent harnesses could not be refreshed.", error, "workspace_context");
      }
      throw error;
    }
  }, [api, coreState]);

  // Invalidate the previous connection before the new workspace is interactive.
  // A passive cleanup can run after a just-mounted operator retry begins and
  // discard its result, leaving the catalog stuck in loading.
  useLayoutEffect(() => () => { harnessRefreshGeneration.current += 1; }, [api, coreState]);

  const applyHarnessToolSharing = useCallback((updated: HarnessProfile) => {
    setHarnesses(current => current.map(profile => profile.id === updated.id && profile.revision <= updated.revision ? updated : profile));
  }, []);

  const retryResource = useCallback(async (resource: WorkspaceResource) => {
    if (resource === "harnesses") { await refreshHarnesses(); return; }
    if (!api) throw new Error("Nebula Core must be available to retry this resource.");
    setResourceStatus((current) => ({ ...current, [resource]: { state: "loading" } }));
    // A project collection read that finishes after the operator selected another
    // project belongs to the previous project: keep it out of the new one.
    const projectId = engagement?.id;
    const switched = () => projectId !== undefined && !showsProject(projectId);
    try {
      let count = 1;
      if (resource === "projects") { const value = await api.listEngagements(); setEngagements(value.items); count = value.items.length; }
      else if (resource === "providers") { const value = await api.listProviders(); setProviders((current) => providersWithDiscoveredModels(current, value.items)); count = value.items.length; }
      else if (resource === "library") { const value = await api.listLibraryItems(); setLibraryItems(value.items); count = value.items.length; }
      else if (resource === "providerCatalog") { const value = await api.listProviderCatalog(); setProviderCatalog(value); count = value.length; }
      else if (resource === "operators") { const value = await api.listOperatorProfiles(); setOperatorProfiles(value); count = value.length; }
      else if (resource === "setup") setSetupStatus(await api.setupStatus());
      else {
        if (!engagement) throw new Error("Select a Project before retrying this resource.");
        if (resource === "activity") {
          const value = await api.listRuns(engagement.id);
          if (switched()) return;
          setRuns(value.items);
          setRun(value.items.find((item) => item.id === selectedMissionIdRef.current) ?? value.items[value.items.length - 1]);
          count = value.items.length;
          // Reconnect the selected event stream without reloading project data.
          setStreamAttempt((value) => value + 1);
        }
        else if (resource === "approvals") { const value = await api.listApprovals(engagement.id); if (switched()) return; setApprovals(value.items); count = value.items.length; }
        else if (resource === "assets") { const value = await api.listAssets(engagement.id); if (switched()) return; setAssets(value.items); count = value.items.length; }
        else if (resource === "findings") { const value = await api.listFindings(engagement.id); if (switched()) return; setFindings(value.items); count = value.items.length; }
        else if (resource === "evidence") { const value = await api.listEvidence(engagement.id); if (switched()) return; setEvidenceState({ items: value.items, cursor: value.nextCursor }); count = value.items.length; }
        else if (resource === "notes") { const value = await api.listObservations(engagement.id); if (switched()) return; setObservations(value.items); count = value.items.length; }
        else if (resource === "sources") { const value = await api.listKnowledgeSources(engagement.id); if (switched()) return; setKnowledgeSources(value.items); count = value.items.length; }
        else if (resource === "reports") { const value = await api.listReports(engagement.id); if (switched()) return; setReports(value.items); count = value.items.length; }
      }
      setResourceStatus((current) => ({ ...current, [resource]: { state: count ? "ready" : "empty" } }));
    } catch (error) {
      // diagnostic-expected: a read for a project the operator has left has nothing left to report.
      if (switched()) return;
      // diagnostic-expected: the client recorded this read; the collection reads again when the project runtime answers.
      if (isProjectRuntimeUnavailable(error)) { awaitProjectRuntime(resource); return; }
      void logCaughtDiagnostic(`interface.workspace.resource_${resource}_retry_failed`, `The ${resource} resource could not be reloaded.`, error, "workspace_context");
      setResourceStatus((current) => ({ ...current, [resource]: { state: "failed", error } }));
      throw error;
    }
  }, [api, awaitProjectRuntime, engagement, refreshHarnesses, showsProject]);

  useProjectRuntimeRecovery(api, resourceRuntimeWait, () => {
    const resources = [...runtimeWaitingResources.current];
    runtimeWaitingResources.current.clear();
    setResourceRuntimeWait(0);
    for (const resource of resources) {
      void retryResource(resource).catch((error: unknown) => logCaughtDiagnostic(`interface.workspace.resource_${resource}_recovery_failed`, `The ${resource} resource could not be read after the project runtime returned.`, error, "workspace_context"));
    }
  });

  const selectEngagement = useCallback((id: string) => {
    if (!id || id === selectedEngagementId) return;
    rememberProject(continuityScopeRef.current, id);
    setSelectedEngagementId(id);
    setProjectSelection(value => value + 1);
    // The catalog already identifies this project. Show it while its own
    // resources refresh; the previous project's data must not cross over.
    if (bootstrappedAttempt.current === attempt) {
      setEngagement(engagements.find((item) => item.id === id && item.status !== "archived"));
      setRun(undefined);
      setRuns([]);
      setApprovals([]);
      setAssets([]);
      setFindings([]);
      setEvidenceState({ items: [] });
      setObservations([]);
      setKnowledgeSources([]);
      setReports([]);
      setEvents([]);
      setResourceStatus((current) => ({
        ...current,
        ...Object.fromEntries(["activity", "approvals", "assets", "findings", "evidence", "notes", "sources", "reports"]
          .map((resource) => [resource, { state: "loading" }])),
      } as Record<WorkspaceResource, ResourceStatus>));
    } else setWorkspaceState("starting");
    setCoreError(undefined);
  }, [attempt, engagements, selectedEngagementId]);

  const createEngagement = useCallback(async (request: EngagementCreateRequest, options?: { select?: boolean }) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to create an engagement.");
    }
    const created = await api.createEngagement(request);
    setEngagements((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    if (options?.select !== false) {
      rememberProject(continuityScopeRef.current, created.id);
      setSelectedEngagementId(created.id);
      setProjectSelection(value => value + 1);
      setWorkspaceState("starting");
    }
    return created;
  }, [api, coreState]);

  const renameEngagementAtRevision = useCallback(async (id: string, name: string, expectedRevision: number) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to rename a project.");
    const saved = await api.renameEngagementAtRevision(id, name, expectedRevision);
    const refreshed = await api.listEngagements();
    setEngagements(refreshed.items);
    setEngagement((current) => current?.id === id ? saved : current);
    return saved;
  }, [api, coreState]);

  const refreshProjectLifecycle = useCallback(async (id: string) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to refresh a project.");
    const observed = await api.getProjectLifecycle(id);
    const refreshed = (current: EngagementSummary): EngagementSummary => current.id === id
      ? {...current, name: observed.name, status: observed.status, workspacePath: observed.workspacePath}
      : current;
    setEngagements((current) => current.map(refreshed));
    if (id === selectedEngagementId) setEngagement((current) => current ? refreshed(current) : current);
    return observed;
  }, [api, coreState, selectedEngagementId]);

  const deleteArchivedEngagement = useCallback(async (id: string, expectedRevision?: number) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to delete a project.");
    await api.deleteArchivedEngagement(id, expectedRevision);
    const refreshed = await api.listEngagements();
    setEngagements(refreshed.items);
  }, [api, coreState]);

  const setEngagementArchived = useCallback(async (id: string, archived: boolean, expectedRevision?: number) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to update a project.");
    await api.setEngagementArchived(id, archived, expectedRevision);
    const refreshed = await api.listEngagements();
    setEngagements(refreshed.items);
    const available = refreshed.items.filter((item) => item.status !== "archived");
    const nextId = available.find((item) => item.id === selectedProjectIdRef.current)?.id ?? available[0]?.id;
    if (archived && showsProject(id)) {
      if (nextId) rememberProject(continuityScopeRef.current, nextId);
      else forgetNavigation(continuityScopeRef.current);
      setSelectedEngagementId(nextId ?? "");
      setProjectSelection(value => value + 1);
      setEngagement(available.find((item) => item.id === nextId));
    }
    return nextId;
  }, [api, coreState, showsProject]);

  const setEngagementPriority = useCallback(async (id: string, high: boolean) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to update a project.");
    const saved = await api.setEngagementPriority(id, high ? "high" : "normal");
    setEngagements((current) => current.map((item) => item.id === saved.id ? saved : item));
    setEngagement((current) => current?.id === saved.id ? saved : current);
  }, [api, coreState]);

  const resolveApproval = useCallback(
    async (id: string, request: ApprovalDecisionRequest) => {
      // Core still holds the approval; the card stays until a decision reaches it.
      if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to decide an approval.");
      const updated = await api.decideApproval(id, request);
      setApprovals((current) =>
        current
          .map((item) => (item.id === id ? updated : item))
          .filter((item) => item.status === "pending"),
      );
    },
    [api, coreState],
  );

  const refreshProvider = useCallback(
    async (id: string) => {
      if (coreState !== "online" || !api) return;
      try {
        const result = await api.refreshProviderHealth(id);
        // The check can save a new model catalog, and its revision also covers any
        // change made elsewhere. Read that profile rather than put its revision on
        // the settings cached here, which would hide the other change from a save.
        const cached = providersRef.current.find((provider) => provider.id === id);
        const stored = cached && result.providerRevision !== undefined && result.providerRevision > cached.revision
          ? await api.getProvider(id).catch((error) => {
              // The check itself succeeded; the cached settings keep their own revision.
              void logCaughtDiagnostic("interface.workspace_context.provider_profile_read_failed", "A provider's saved settings could not be read after its health check.", error, "workspace_context");
              return undefined;
            })
          : undefined;
        setProviders((current) => current.map((cachedProvider) => cachedProvider.id === id
          ? (() => {
              const provider = stored && stored.revision > cachedProvider.revision
                ? providerWithDiscoveredModels(cachedProvider, stored)
                : cachedProvider;
              if (result.providerRevision !== undefined && result.providerRevision < provider.revision) return provider;
              const selectableModels = result.healthy
                ? provider.modelAllowlist.length
                  ? result.models.filter((model) => provider.modelAllowlist.includes(model))
                  : result.models
                : provider.models;
              return {
                ...provider,
                state: result.healthy ? "healthy" : "offline",
                models: selectableModels,
                // Core returns allowlisted models and unlisted discoveries separately.
                availableModels: result.healthy ? [...new Set([...result.models, ...result.unlistedModels])] : provider.availableModels,
                modelDescriptors: result.healthy
                  ? result.modelDescriptors || result.unlistedModelDescriptors
                    ? [...(result.modelDescriptors ?? []), ...(result.unlistedModelDescriptors ?? [])]
                    : undefined
                  : provider.modelDescriptors,
                modelCount: selectableModels.length,
                lastCheckedAt: new Date().toISOString(),
                message: result.healthy
                  ? selectableModels.length > 0
                    ? `${selectableModels.length} models discovered. ${result.detail ?? "Select a model to use this provider."}`
                    : provider.modelAllowlist.length
                      ? "Provider is healthy but reported no allowed models."
                      : "Provider is healthy but reported no models."
                  : result.detail ?? "Provider health check failed.",
              };
            })()
          : cachedProvider));
      } catch (error) {
        void logCaughtDiagnostic("interface.workspace_context.caught_failure_06", "A handled interface operation failed.", error, "workspace_context");
        setProviders((current) => current.map((provider) => provider.id === id
          ? {
              ...provider,
              state: "degraded",
              lastCheckedAt: new Date().toISOString(),
              message: error instanceof Error ? error.message : "Provider health check failed.",
            }
          : provider));
      }
    },
    [api, coreState],
  );

  const addProvider = useCallback(
    async (request: ProviderCreateRequest) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to add a provider.");
      }
      const created = await api.createProvider(request);
      setProviders((current) => [...current, created]);
      void refreshProvider(created.id);
    },
    [api, coreState, refreshProvider],
  );

  const updateProvider = useCallback(async (id: string, request: ProviderUpdateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to update a provider.");
    }
    const updated = await api.updateProvider(id, request);
    setProviders((current) => current.map((provider) => provider.id === id ? providerWithDiscoveredModels(provider, updated) : provider));
    void refreshProvider(id);
    return updated;
  }, [api, coreState, refreshProvider]);

  /** Fold a targeted privacy change into the cached provider, keeping its health state. */
  const applyProviderToolSharing = useCallback((updated: ProviderHealth) => {
    setProviders((current) => current.map((provider) => provider.id === updated.id
      ? {
          ...provider,
          revision: updated.revision,
          permitsSensitiveData: updated.permitsSensitiveData,
          autoShareToolResults: updated.autoShareToolResults,
        }
      : provider));
  }, []);

  const reverifyProvider = useCallback(async (id: string, requestedModel?: string) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to verify a provider.");
    }
    const current = providers.find((provider) => provider.id === id);
    const model = requestedModel?.trim() || providerVerificationModel(current);
    if (!current || !model) throw new Error("Configure an exact model before verification.");
    const updated = await api.verifyProviderCapabilities(id, model, current.revision);
    setProviders((items) => items.map((provider) => provider.id === id ? providerWithDiscoveredModels(provider, updated) : provider));
  }, [api, coreState, providers]);

  const setProviderEnabled = useCallback(async (id: string, enabled: boolean, expectedRevision: number) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to change a provider.");
    }
    const updated = await api.setProviderEnabled(id, enabled, expectedRevision);
    setProviders((current) => current.map((provider) => provider.id === id ? providerWithDiscoveredModels(provider, updated) : provider));
    return updated;
  }, [api, coreState]);

  const setProviderHold = useCallback(async (id: string, held: boolean, reason?: string) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to change a provider.");
    }
    const updated = await api.setProviderHold(id, held, reason);
    setProviders((current) => current.map((provider) => provider.id === id ? providerWithDiscoveredModels(provider, updated) : provider));
    return updated;
  }, [api, coreState]);

  const deleteProvider = useCallback(async (id: string, expectedRevision: number) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to delete a provider.");
    }
    await api.deleteProvider(id, expectedRevision);
    setProviders((current) => current.filter((provider) => provider.id !== id));
  }, [api, coreState]);

  const addAsset = useCallback(async (request: AssetCreateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to add an asset.");
    }
    const created = await api.createAsset(request);
    if (showsProject(request.engagementId)) setAssets((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    return created;
  }, [api, coreState, showsProject]);

  const createFinding = useCallback(async (request: FindingCreateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to create a finding.");
    }
    const created = await api.createFinding(request);
    if (showsProject(request.engagementId)) setFindings((current) => [created, ...current.filter((finding) => finding.id !== created.id)]);
    return created;
  }, [api, coreState, showsProject]);

  const updateFinding = useCallback(async (id: string, request: FindingUpdateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to update a finding.");
    }
    const updated = await api.updateFinding(id, request);
    setFindings((current) => current.map((finding) => finding.id === id ? updated : finding));
    return updated;
  }, [api, coreState]);

  const loadMoreEvidence = useCallback(async () => {
    const projectId = engagement?.id;
    if (evidenceMoreLoad.current && evidenceMoreLoad.current.projectId === projectId) return evidenceMoreLoad.current.load;
    const cursor = evidenceStateRef.current.cursor;
    if (!api || !projectId || cursor === undefined) return;
    const load = api.listEvidence(projectId, undefined, cursor).then((page) => {
      if (!showsProject(projectId)) return;
      setEvidenceState((current) => current.cursor !== cursor
        ? current
        : { items: mergeEvidencePages(current.items, page.items), cursor: page.nextCursor });
    }).finally(() => { if (evidenceMoreLoad.current?.load === load) evidenceMoreLoad.current = undefined; });
    evidenceMoreLoad.current = { projectId, load };
    return load;
  }, [api, engagement?.id, showsProject]);

  const uploadEvidence = useCallback(async (request: EvidenceUploadRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to add evidence.");
    }
    const created = await api.uploadEvidence(request);
    if (!showsProject(request.engagementId)) return created;
    setEvidenceState((current) => ({ ...current, items: [created, ...current.items.filter((item) => item.id !== created.id)] }));
    if (request.findingId) {
      setFindings((current) => current.map((finding) => {
        if (finding.id !== request.findingId) return finding;
        const evidenceIds = finding.evidenceIds.includes(created.id)
          ? finding.evidenceIds
          : [...finding.evidenceIds, created.id];
        return { ...finding, evidenceIds, evidenceCount: evidenceIds.length };
      }));
    }
    return created;
  }, [api, coreState, showsProject]);

  const createObservation = useCallback(async (request: ObservationCreateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to create a note.");
    }
    const created = await api.createObservation(request);
    if (showsProject(request.engagementId)) setObservations((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    return created;
  }, [api, coreState, showsProject]);

  const updateObservation = useCallback(async (id: string, request: ObservationUpdateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to update a note.");
    }
    const updated = await api.updateObservation(id, request);
    setObservations((current) => current.map((item) => item.id === id ? updated : item));
    return updated;
  }, [api, coreState]);

  const deleteObservation = useCallback(async (id: string, expectedRevision: number) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to delete a note.");
    }
    await api.deleteObservation(id, expectedRevision);
    setObservations((current) => current.filter((item) => item.id !== id));
  }, [api, coreState]);

  const startMission = useCallback(async (request: MissionCreateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to start a mission.");
    }
    const created = await api.createMission(request);
    if (!showsProject(request.engagementId)) return created;
    writeStorage("nebula.mission", created.id);
    writeMissionIdToUrl(created.id);
    setSelectedMissionId(created.id);
    setRuns((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    setRun(created);
    setResourceStatus((current) => current.activity.state === "ready" ? current : { ...current, activity: { state: "ready" } });
    return created;
  }, [api, coreState, showsProject]);

  const stopMission = useCallback(async (id: string, request: RunStopRequest = {}) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to stop a mission.");
    }
    const updated = await api.stopRun(id, request);
    if (!showsProject(updated.engagementId)) return updated;
    setRuns((current) => current.map((item) => item.id === id ? updated : item));
    setRun(updated);
    setStreamAttempt((value) => value + 1);
    return updated;
  }, [api, coreState, showsProject]);

  const retryMission = useCallback(async (id: string, allowCloudToolResults = false) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to retry a mission.");
    }
    const created = await api.retryMission(id, allowCloudToolResults);
    if (!showsProject(created.engagementId)) return created;
    writeStorage("nebula.mission", created.id);
    writeMissionIdToUrl(created.id);
    setSelectedMissionId(created.id);
    setRuns((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    setRun(created);
    setEvents([]);
    setResourceStatus((current) => current.activity.state === "ready" ? current : { ...current, activity: { state: "ready" } });
    return created;
  }, [api, coreState, showsProject]);

  const deleteMission = useCallback(async (id: string) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to delete a mission.");
    }
    await api.deleteRun(id);
    setRuns((current) => current.filter((item) => item.id !== id));
    if (selectedMissionIdRef.current === id) {
      removeStorage("nebula.mission");
      writeMissionIdToUrl("");
      setSelectedMissionId("");
    }
    setRun((current) => current?.id === id ? undefined : current);
    setEvents([]);
    setApprovals((current) => current.filter((approval) => approval.runId !== id));
    setStreamAttempt((value) => value + 1);
  }, [api, coreState]);

  const createOperatorProfile = useCallback(async (request: OperatorProfileCreateRequest) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to create an operator profile.");
    const created = await api.createOperatorProfile(request);
    setOperatorProfiles((current) => [created, ...current.map((item) => created.active ? { ...item, active: false } : item)]);
    return created;
  }, [api, coreState]);

  const updateOperatorProfile = useCallback(async (id: string, request: OperatorProfileUpdateRequest) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to update an operator profile.");
    const updated = await api.updateOperatorProfile(id, request);
    setOperatorProfiles((current) => current.map((item) => item.id === id ? updated : item));
    return updated;
  }, [api, coreState]);

  const activateOperatorProfile = useCallback(async (id: string, expectedRevision?: number) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to activate an operator profile.");
    const active = await api.activateOperatorProfile(id, expectedRevision);
    const refreshed = await api.listOperatorProfiles();
    setOperatorProfiles(refreshed);
    return active;
  }, [api, coreState]);

  const deleteOperatorProfile = useCallback(async (id: string, expectedRevision?: number) => {
    if (coreState !== "online" || !api) throw new Error("Nebula Core must be online to delete an operator profile.");
    await api.deleteOperatorProfile(id, expectedRevision);
    setOperatorProfiles((current) => current.filter((item) => item.id !== id));
  }, [api, coreState]);

  const createReport = useCallback(async (request: ReportCreateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to create a report.");
    }
    const created = await api.createReport(request);
    if (showsProject(request.engagementId)) setReports((current) => [created, ...current.filter((item) => item.id !== created.id)]);
    return created;
  }, [api, coreState, showsProject]);

  const updateReport = useCallback(async (id: string, request: ReportUpdateRequest) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to save a report.");
    }
    const updated = await api.updateReport(id, request);
    setReports((current) => current.map((item) => item.id === id ? updated : item));
    return updated;
  }, [api, coreState]);

  const adoptConfirmedReport = useCallback((report: ReportSummary) => {
    if (!showsProject(report.engagementId)) return;
    setReports((current) => {
      const existing = current.find((item) => item.id === report.id);
      if (!existing) return [report, ...current];
      // A same-revision read changes nothing; keep the list's order and identity.
      if (existing.revision >= report.revision) return current;
      return current.map((item) => item.id === report.id ? report : item);
    });
  }, [showsProject]);

  const deleteReport = useCallback(async (id: string, engagementId: string, expectedRevision: number) => {
    if (coreState !== "online" || !api || engagement?.id !== engagementId) {
      throw new Error("Reconnect and select the report's project before deleting it.");
    }
    await api.deleteReportAtRevision(id, engagementId, expectedRevision);
    const refreshed = await api.listReports(engagementId);
    if (refreshed.items.some((report) => report.id === id)) {
      throw new Error("Core still lists this report. Inspect Reports before retrying.");
    }
    setReports((current) => current.filter((report) => report.id !== id));
  }, [api, coreState, engagement?.id]);

  const signOffReport = useCallback(async (
    id: string,
    expectedRevision: number,
    operatorId: string,
    attestation?: string,
  ) => {
    if (coreState !== "online" || !api) {
      throw new Error("Nebula Core must be online to sign off a report.");
    }
    const signed = await api.signOffReport(id, expectedRevision, operatorId, attestation);
    setReports((current) => current.map((item) => item.id === id ? signed : item));
    return signed;
  }, [api, coreState]);

  const ingestKnowledgeSource = useCallback(
    async (request: KnowledgeIngestRequest) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to add a knowledge source.");
      }
      const created = await api.ingestKnowledgeSource(request);
      if (showsProject(request.engagementId)) setKnowledgeSources((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      return created;
    },
    [api, coreState, showsProject],
  );

  const ingestKnowledgeUrlSource = useCallback(
    async (request: KnowledgeUrlIngestRequest) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to add a knowledge source.");
      }
      const created = await api.ingestKnowledgeUrlSource(request);
      if (showsProject(request.engagementId)) setKnowledgeSources((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      return created;
    },
    [api, coreState, showsProject],
  );

  const reindexKnowledgeSource = useCallback(
    async (id: string) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to reindex a knowledge source.");
      }
      const updated = await api.reindexKnowledgeSource(id);
      setKnowledgeSources((current) => current.map((item) => item.id === id ? updated : item));
      return updated;
    },
    [api, coreState],
  );

  const removeKnowledgeSource = useCallback(
    async (id: string) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to remove a knowledge source.");
      }
      await api.deleteKnowledgeSource(id);
      setKnowledgeSources((current) => current.filter((item) => item.id !== id));
    },
    [api, coreState],
  );

  const ingestLibraryItem = useCallback(
    async (request: LibraryIngestRequest) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to add a Library item.");
      }
      const created = await api.ingestLibraryItem(request);
      setLibraryItems((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      return created;
    },
    [api, coreState],
  );

  const reindexLibraryItem = useCallback(
    async (id: string) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to reindex a Library item.");
      }
      const updated = await api.reindexLibraryItem(id);
      setLibraryItems((current) => current.map((item) => item.id === id ? updated : item));
      return updated;
    },
    [api, coreState],
  );

  const removeLibraryItem = useCallback(
    async (id: string) => {
      if (coreState !== "online" || !api) {
        throw new Error("Nebula Core must be online to remove a Library item.");
      }
      await api.deleteLibraryItem(id);
      setLibraryItems((current) => current.filter((item) => item.id !== id));
    },
    [api, coreState],
  );

  const value = useMemo(
    () => ({
      api,
      continuityScope,
      runtime,
      coreState,
      workspaceState,
      coreError,
      health,
      setupStatus,
      resourceStatus,
      engagements: engagements.filter((item) => item.status !== "archived"),
      archivedEngagements: engagements.filter((item) => item.status === "archived"),
      operatorProfiles,
      activeOperator: operatorProfiles.find((profile) => profile.active),
      engagement,
      approvals,
      assets,
      findings,
      evidence,
      evidenceHasMore: evidenceState.cursor !== undefined,
      loadMoreEvidence,
      observations,
      reports,
      providers,
      harnesses,
      refreshHarnesses,
      applyHarnessToolSharing,
      providerCatalog,
      knowledgeSources,
      libraryItems,
      previewMode: false,
      resolveApproval,
      refreshProvider,
      applyProviderToolSharing,
      reverifyProvider,
      addProvider,
      updateProvider,
      setProviderEnabled,
      setProviderHold,
      deleteProvider,
      selectEngagement,
      createEngagement,
      renameEngagementAtRevision,
      refreshProjectLifecycle,
      setEngagementArchived,
      setEngagementPriority,
      deleteArchivedEngagement,
      addAsset,
      createFinding,
      updateFinding,
      uploadEvidence,
      createObservation,
      updateObservation,
      deleteObservation,
      startMission,
      retryMission,
      stopMission,
      deleteMission,
      createOperatorProfile,
      updateOperatorProfile,
      activateOperatorProfile,
      deleteOperatorProfile,
      createReport,
      updateReport,
      adoptConfirmedReport,
      deleteReport,
      signOffReport,
      ingestKnowledgeSource,
      ingestKnowledgeUrlSource,
      reindexKnowledgeSource,
      removeKnowledgeSource,
      ingestLibraryItem,
      reindexLibraryItem,
      removeLibraryItem,
      refreshSetupRuntime,
      reconnect,
      retryResource,
    }),
    [
      api,
      continuityScope,
      approvals,
      assets,
      coreState,
      workspaceState,
      coreError,
      engagement,
      engagements,
      operatorProfiles,
      findings,
      evidence,
      evidenceState.cursor,
      loadMoreEvidence,
      observations,
      reports,
      health,
      setupStatus,
      resourceStatus,
      providers,
      harnesses,
      refreshHarnesses,
      applyHarnessToolSharing,
      providerCatalog,
      knowledgeSources,
      libraryItems,
      reconnect,
      addProvider,
      updateProvider,
      setProviderEnabled,
      setProviderHold,
      deleteProvider,
      selectEngagement,
      createEngagement,
      renameEngagementAtRevision,
      refreshProjectLifecycle,
      setEngagementArchived,
      setEngagementPriority,
      deleteArchivedEngagement,
      addAsset,
      createFinding,
      updateFinding,
      uploadEvidence,
      createObservation,
      updateObservation,
      deleteObservation,
      startMission,
      retryMission,
      stopMission,
      deleteMission,
      createOperatorProfile,
      updateOperatorProfile,
      activateOperatorProfile,
      deleteOperatorProfile,
      createReport,
      updateReport,
      adoptConfirmedReport,
      deleteReport,
      retryResource,
      signOffReport,
      ingestKnowledgeSource,
      ingestKnowledgeUrlSource,
      reindexKnowledgeSource,
      removeKnowledgeSource,
      ingestLibraryItem,
      reindexLibraryItem,
      removeLibraryItem,
      refreshSetupRuntime,
      refreshProvider,
      applyProviderToolSharing,
      reverifyProvider,
      resolveApproval,
      runtime,
    ],
  );

  const missions = useMemo(() => ({ run, runs, selectMission, streamState }), [run, runs, selectMission, streamState]);
  return <WorkspaceContext.Provider value={value}><WorkspaceMissionsContext.Provider value={missions}><WorkspaceEventsContext.Provider value={events}>{children}</WorkspaceEventsContext.Provider></WorkspaceMissionsContext.Provider></WorkspaceContext.Provider>;
}

/**
 * Core sends no event for a saved finding or evidence record. A tool saves both
 * before it reports its end, and a task or mission ends after its tools.
 */
const SAVED_RESULT_EVENT = /^tool\.(complete|failed)$|^task\.(complete|completed|failed)$|^run\.(completed|failed|cancelled)$/;

/** `first` followed by the records of `rest` it does not already hold. */
function mergeEvidencePages(first: EvidenceSummary[], rest: EvidenceSummary[]): EvidenceSummary[] {
  const seen = new Set(first.map((item) => item.id));
  return [...first, ...rest.filter((item) => !seen.has(item.id))];
}

export function useWorkspace(): WorkspaceContextValue {
  const context = useContext(WorkspaceContext);
  if (!context) throw new Error("useWorkspace must be used inside WorkspaceProvider");
  return context;
}

export function useWorkspaceMissions(): WorkspaceMissionsValue {
  const missions = useContext(WorkspaceMissionsContext);
  if (!missions) throw new Error("useWorkspaceMissions must be used inside WorkspaceProvider");
  return missions;
}

export function useWorkspaceEvents(): RunEvent[] {
  const events = useContext(WorkspaceEventsContext);
  if (!events) throw new Error("useWorkspaceEvents must be used inside WorkspaceProvider");
  return events;
}
