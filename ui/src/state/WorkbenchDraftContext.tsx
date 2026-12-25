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
import { useLocation, useNavigate } from "react-router-dom";
import type { ResourceKind, ResourceRef } from "../api/types";
import { AskNebulaPopup, type AssistantSnapshot } from "../components/AskNebulaPopup";
import { defaultModelRuntime } from "../api/runtimeDefaults";
import { desktopDeviceId } from "../api/runtime";
import { logCaughtDiagnostic } from "../diagnostics";
import { projectSurface } from "../resourceRoutes";
import { sha256Hex } from "../sha256";
import { useWorkspace } from "./WorkspaceContext";
import {
  createSelectionDraft,
  SelectionActionsProvider,
  type SelectionActionDraft,
  type SelectionSource,
} from "../components/selection";

export interface NebulaDraftRequest {
  text: string;
  sourceKind: string;
  sourceId?: string;
  sourceLabel: string;
  truncated?: boolean;
}

export interface FindingDraftRequest {
  engagementId: string;
  title: string;
  description: string;
  evidenceId: string;
}

interface AskNebulaPopupState {
  id: number;
  draft: SelectionActionDraft;
  snapshot?: AssistantSnapshot;
  visible: boolean;
}

interface WorkbenchDraftContextValue {
  assistantDrafts: SelectionActionDraft[];
  assistantDraftNotice?: string;
  butlerDrafts: SelectionActionDraft[];
  butlerDraftNotice?: string;
  noteDraft?: SelectionActionDraft;
  executionDraft?: SelectionActionDraft;
  findingDraft?: FindingDraftRequest;
  activeHandoffIds: string[];
  registerAssistantSnapshot(snapshot: AssistantSnapshot): void;
  requestChatContext(request: NebulaDraftRequest, view?: "chat" | "browser"): void;
  requestNebulaDraft(request: NebulaDraftRequest, view?: "chat" | "browser"): void;
  requestNoteDraft(request: NebulaDraftRequest): void;
  requestFindingDraft(request: FindingDraftRequest): void;
  removeAssistantDraft(index: number): void;
  clearAssistantDrafts(): void;
  /** Puts excerpts of a message that was not sent back in their project's pack. */
  restoreAssistantDrafts(unsent: SelectionActionDraft[]): void;
  /** Takes excerpts out of the pack that Core did save with a message. */
  consumeAssistantDrafts(sent: SelectionActionDraft[]): void;
  clearAssistantDraftNotice(): void;
  removeButlerDraft(index: number): void;
  /** Sets or clears the operator's note on an excerpt in Butler's pack. */
  noteButlerDraft(index: number, note: string | undefined): void;
  clearButlerDrafts(): void;
  consumeButlerDrafts(sent: SelectionActionDraft[]): void;
  clearButlerDraftNotice(): void;
  clearNoteDraft(): void;
  clearExecutionDraft(): void;
  clearFindingDraft(): void;
}

const WorkbenchDraftContext = createContext<WorkbenchDraftContextValue | undefined>(undefined);

export const ASSISTANT_CONTEXT_CHARACTER_LIMIT = 20_000;
export const ASSISTANT_CONTEXT_ITEM_LIMIT = 20;

const handoffResourceKinds: Partial<Record<string, ResourceKind>> = {
  project: "project",
  application_model: "project",
  conversation: "conversation",
  workbench: "conversation",
  note: "note",
  source: "source",
  knowledge: "source",
  workspace_file: "workspace_file",
  asset: "asset",
  evidence: "evidence",
  finding: "finding",
  report: "report",
  terminal: "terminal_session",
  terminal_command: "terminal_command",
  browser_session: "browser_session",
  browser_tab: "browser_tab",
  browser_exchange: "browser_exchange",
  mission: "mission",
  execution: "execution",
};

interface AssistantDraftMerge {
  drafts: SelectionActionDraft[];
  notice?: string;
}

type ByProject<T> = Record<string, T | undefined>;
const NO_PROJECT = "";
const EMPTY_PACK: AssistantDraftMerge = { drafts: [] };

function adoptUnassigned<T>(current: ByProject<T>, projectId: string): ByProject<T> {
  const { [NO_PROJECT]: unassigned, ...rest } = current;
  if (!unassigned) return current;
  return { ...rest, [projectId]: rest[projectId] ?? unassigned };
}

export interface SelectionHandoffMetadata {
  sourceRefs: ResourceRef[];
  sourceHashes: Record<string, string>;
  sourceLabels: Record<string, string>;
}

/** Keeps the canonical conversation selected when a handoff starts inside Assistant. */
export function assistantHandoffSessionId(
  projectId: string,
  pathname: string,
  search: string,
): string | undefined {
  if (pathname !== projectSurface(projectId, "workbench")) return undefined;
  return new URLSearchParams(search).get("session") || undefined;
}

function assistantHandoffPath(projectId: string, sessionId?: string, handoffId?: string, view: "chat" | "browser" = "chat"): string {
  const parameters = new URLSearchParams({ view });
  if (sessionId) parameters.set("session", sessionId);
  if (handoffId) parameters.set("handoff", handoffId);
  return `${projectSurface(projectId, "workbench")}?${parameters}`;
}

/** Builds the durable, reference-only portion of a transient selection handoff. */
export function selectionHandoffMetadata(
  projectId: string,
  draft: SelectionActionDraft,
): SelectionHandoffMetadata {
  const kind = handoffResourceKinds[draft.source.kind];
  const sourceRefs: ResourceRef[] = kind && draft.source.id
    ? [{ projectId, kind, id: draft.source.id }]
    : [];
  const sourceKey = sourceRefs[0] ? `${sourceRefs[0].kind}:${sourceRefs[0].id}` : undefined;
  return {
    sourceRefs,
    sourceHashes: sourceKey ? { [sourceKey]: sha256Hex(draft.text) } : {},
    sourceLabels: sourceKey ? { [sourceKey]: draft.source.label } : {},
  };
}

function sameAssistantDraft(left: SelectionActionDraft, right: SelectionActionDraft): boolean {
  return left.source.kind === right.source.kind
    && left.source.id === right.source.id
    && left.source.label === right.source.label
    && left.text === right.text;
}

/** Keeps the browser pack inside Core's exact 20-item / 20,000-character contract. */
export function mergeAssistantDraft(
  current: SelectionActionDraft[],
  next: SelectionActionDraft,
): AssistantDraftMerge {
  if (current.some((item) => sameAssistantDraft(item, next))) {
    return { drafts: current, notice: `${next.source.label} is already in the context pack.` };
  }
  if (current.length >= ASSISTANT_CONTEXT_ITEM_LIMIT) {
    return { drafts: current, notice: `A context pack can contain up to ${ASSISTANT_CONTEXT_ITEM_LIMIT} selections.` };
  }
  const used = current.reduce((total, item) => total + item.text.length, 0);
  let remaining = ASSISTANT_CONTEXT_CHARACTER_LIMIT - used;
  if (remaining <= 0) {
    return { drafts: current, notice: "The 20,000-character context pack is full. Remove a selection before adding another." };
  }
  if (next.text.length <= remaining) return { drafts: [...current, next] };
  if (
    remaining > 0
    && next.text.charCodeAt(remaining - 1) >= 0xd800
    && next.text.charCodeAt(remaining - 1) <= 0xdbff
    && next.text.charCodeAt(remaining) >= 0xdc00
    && next.text.charCodeAt(remaining) <= 0xdfff
  ) remaining -= 1;
  if (remaining <= 0) {
    return { drafts: current, notice: "The 20,000-character context pack is full. Remove a selection before adding another." };
  }
  return {
    drafts: [...current, {
      ...next,
      text: next.text.slice(0, remaining),
      truncated: true,
    }],
    notice: `${next.source.label} was bounded to the remaining ${remaining.toLocaleString()} context characters.`,
  };
}

function toSelectionDraft(request: NebulaDraftRequest): SelectionActionDraft | undefined {
  const draft = createSelectionDraft({
    text: request.text,
    source: {
      kind: request.sourceKind,
      id: request.sourceId,
      label: request.sourceLabel,
    },
  });
  return draft && request.truncated ? { ...draft, truncated: true } : draft;
}

function sourceForRoute(pathname: string, element: Element | null): SelectionSource {
  const butlerElement = element?.closest<HTMLElement>("[data-selection-recipient='butler']");
  const sourceElement = element?.closest<HTMLElement>("[data-selection-source-kind]");
  if (sourceElement) {
    return {
      kind: sourceElement.dataset.selectionSourceKind || "document",
      id: sourceElement.dataset.selectionSourceId || undefined,
      label: sourceElement.dataset.selectionSourceLabel || "Selected text",
      metadata: butlerElement ? { recipient: "butler" } : undefined,
    };
  }
  if (butlerElement) return { kind: "conversation", label: "Butler conversation", metadata: { recipient: "butler" } };
  if (pathname === "/") return { kind: "workbench", label: "Workbench" };
  const canonicalProject = /^\/projects\/[^/]+(?:\/([^/]+))?/.exec(pathname);
  if (canonicalProject) {
    const surface = canonicalProject[1];
    if (!surface) return { kind: "project", label: "Project selection" };
    if (surface === "workbench") return { kind: "workbench", label: "Workbench selection" };
    const singular = surface === "evidence" ? "evidence" : surface.replace(/s$/, "");
    return { kind: singular, label: `${singular[0]?.toUpperCase() ?? ""}${singular.slice(1)} selection` };
  }
  const kind = pathname.replace(/^\/+|\/+$/g, "").replace(/[^a-z0-9._-]+/g, "-") || "document";
  return { kind, label: `${kind[0]?.toUpperCase() ?? ""}${kind.slice(1)} selection` };
}

export function WorkbenchDraftProvider({ children }: PropsWithChildren) {
  const { api, engagement, providers = [], harnesses = [] } = useWorkspace();
  const assistantSnapshot = useRef<AssistantSnapshot | undefined>(undefined);
  const registerAssistantSnapshot = useCallback((snapshot: AssistantSnapshot) => { assistantSnapshot.current = snapshot; }, []);
  const [popups, setPopups] = useState<AskNebulaPopupState[]>([]);
  const nextPopupId = useRef(0);
  const location = useLocation();
  const locationRef = useRef(location);
  locationRef.current = location;
  const navigate = useNavigate();
  // Drafts belong to the project they were made in: another project's chat,
  // provider, notes or terminal never receives them, and they wait there for
  // the operator's return.
  const projectKey = engagement?.id ?? NO_PROJECT;
  const [assistantContexts, setAssistantContexts] = useState<ByProject<AssistantDraftMerge>>({});
  const assistantContext = assistantContexts[projectKey] ?? EMPTY_PACK;
  const { drafts: assistantDrafts, notice: assistantDraftNotice } = assistantContext;
  const setAssistantContext = useCallback((change: (current: AssistantDraftMerge) => AssistantDraftMerge) => {
    setAssistantContexts((current) => ({ ...current, [projectKey]: change(current[projectKey] ?? EMPTY_PACK) }));
  }, [projectKey]);
  const [butlerContext, setButlerContext] = useState<AssistantDraftMerge & { projectId?: string }>({ drafts: [] });
  const butlerDrafts = butlerContext.projectId === engagement?.id ? butlerContext.drafts : [];
  const butlerDraftNotice = butlerContext.projectId === engagement?.id ? butlerContext.notice : undefined;
  useEffect(() => {
    setButlerContext((current) => current.projectId && current.projectId !== engagement?.id ? { drafts: [] } : current);
  }, [engagement?.id]);
  const [noteDrafts, setNoteDrafts] = useState<ByProject<SelectionActionDraft>>({});
  const noteDraft = noteDrafts[projectKey];
  const setNoteDraft = useCallback((draft: SelectionActionDraft | undefined) => setNoteDrafts((current) => ({ ...current, [projectKey]: draft })), [projectKey]);
  const [executionDrafts, setExecutionDrafts] = useState<ByProject<SelectionActionDraft>>({});
  const executionDraft = executionDrafts[projectKey];
  const setExecutionDraft = useCallback((draft: SelectionActionDraft | undefined) => setExecutionDrafts((current) => ({ ...current, [projectKey]: draft })), [projectKey]);
  useEffect(() => {
    if (projectKey === NO_PROJECT) return;
    // Text selected before any project was open goes to the first one opened.
    setAssistantContexts((current) => adoptUnassigned(current, projectKey));
    setNoteDrafts((current) => adoptUnassigned(current, projectKey));
    setExecutionDrafts((current) => adoptUnassigned(current, projectKey));
  }, [projectKey]);
  const [findingDraft, setFindingDraft] = useState<FindingDraftRequest>();
  const [activeHandoffIds, setActiveHandoffIds] = useState<string[]>([]);
  const assistantHandoffs = useRef(new Map<string, { revision: number; projectId: string }>());
  const discardedAssistantHandoffs = useRef(new Set<string>());
  const assistantGenerations = useRef(new Map<string, number>());
  useLayoutEffect(() => {
    const parameters = new URLSearchParams(location.search);
    if (!discardedAssistantHandoffs.current.has(parameters.get("handoff") ?? "")) return;
    // A streamed turn may finish navigation after a selection was cleared.
    // Reconcile that stale URL without changing its current conversation/view.
    parameters.delete("handoff");
    navigate(`${location.pathname}${parameters.size ? `?${parameters}` : ""}${location.hash}`, { replace: true });
  }, [assistantContext, location.pathname, location.search, location.hash, navigate]);

  const cancelSelectionHandoff = useCallback(async (id: string, revision: number) => {
    if (!api) return;
    try { await api.cancelHandoff(id, revision); }
    catch (error) {
      void logCaughtDiagnostic("interface.handoff.selection_cancel_failed", "The discarded selection was cleared locally, but its handoff could not be cancelled.", error, "handoffs");
    }
  }, [api]);

  const persistSelectionHandoff = useCallback(async (
    draft: SelectionActionDraft,
    actionId: string,
    view: string,
    assistantSessionId?: string,
  ) => {
    if (!api || !engagement) return;
    const metadata = selectionHandoffMetadata(engagement.id, draft);
    const origin = locationRef.current;
    const generation = assistantGenerations.current.get(engagement.id);
    try {
      const envelope = await api.createHandoff({
        projectId: engagement.id,
        sourceRefs: metadata.sourceRefs,
        actionId,
        originDeviceId: await desktopDeviceId(),
        sourceHashes: metadata.sourceHashes,
        sourceLabels: metadata.sourceLabels,
        transient: true,
      });
      if (actionId === "ask_nebula") {
        if (generation !== assistantGenerations.current.get(engagement.id)) {
          await cancelSelectionHandoff(envelope.id, envelope.revision);
          return;
        }
        assistantHandoffs.current.set(envelope.id, { revision: envelope.revision, projectId: engagement.id });
      }
      setActiveHandoffIds((current) => [...new Set([...current, envelope.id])]);
      if (view === "browser") {
        const current = locationRef.current;
        if (current.pathname !== origin.pathname || current.search !== origin.search) return;
        const parameters = new URLSearchParams(current.search);
        parameters.set("handoff", envelope.id);
        navigate(`${current.pathname}?${parameters}`, { replace: true });
        return;
      }
      // The caller already moved the operator to this Workbench view before the
      // handoff was saved; attach its reference only if they are still there.
      const current = locationRef.current;
      if (current.pathname !== projectSurface(engagement.id, "workbench") || new URLSearchParams(current.search).get("view") !== view) return;
      if (view === "chat") {
        navigate(assistantHandoffPath(engagement.id, assistantSessionId, envelope.id, view), { replace: true });
        return;
      }
      const parameters = new URLSearchParams({ view, handoff: envelope.id });
      navigate(`${projectSurface(engagement.id, "workbench")}?${parameters}`, { replace: true });
    } catch (error) {
      void logCaughtDiagnostic(
        "interface.handoff.selection_create_failed",
        "The selection stayed in memory, but its durable handoff reference could not be created.",
        error,
        "handoffs",
      );
    }
  }, [api, engagement, navigate, cancelSelectionHandoff]);

  const requestChatContext = useCallback((request: NebulaDraftRequest, view: "chat" | "browser" = "chat") => {
    const next = toSelectionDraft(request);
    if (!next) return;
    const currentSessionId = engagement
      ? assistantHandoffSessionId(engagement.id, location.pathname, location.search)
        ?? (assistantSnapshot.current?.engagementId === engagement.id ? assistantSnapshot.current.sessionId : undefined)
      : undefined;
    setAssistantContext((current) => mergeAssistantDraft(current.drafts, next));
    if (view !== "browser") navigate(engagement ? assistantHandoffPath(engagement.id, currentSessionId, undefined, view) : `/?view=${view}`);
    void persistSelectionHandoff(next, "ask_nebula", view, currentSessionId);
  }, [engagement, location.pathname, location.search, navigate, persistSelectionHandoff, setAssistantContext]);

  const openPopup = useCallback((draft: SelectionActionDraft) => {
    const current = assistantSnapshot.current;
    const runtime = defaultModelRuntime(providers, harnesses);
    const snapshot = current?.engagementId === engagement?.id ? current : engagement && runtime ? {
      engagementId: engagement.id, backend: runtime.kind, model: runtime.model,
      providerId: runtime.kind === "provider" ? runtime.id : undefined,
      harnessProfileId: runtime.kind === "harness" ? runtime.id : undefined,
    } : undefined;
    setPopups((currentPopups) => [...currentPopups, {
      id: nextPopupId.current++,
      draft,
      snapshot: snapshot ? { ...snapshot } : undefined,
      visible: true,
    }]);
  }, [engagement, providers, harnesses]);
  const requestNebulaDraft = useCallback((request: NebulaDraftRequest) => {
    const draft = toSelectionDraft(request);
    if (draft) openPopup(draft);
  }, [openPopup]);

  const requestNoteDraft = useCallback((request: NebulaDraftRequest) => {
    const next = toSelectionDraft(request);
    if (!next) return;
    setNoteDraft(next);
    navigate(engagement ? `${projectSurface(engagement.id, "workbench")}?view=notes` : "/?view=notes");
    void persistSelectionHandoff(next, "take_note", "notes");
  }, [engagement, navigate, persistSelectionHandoff, setNoteDraft]);

  const requestFindingDraft = useCallback((request: FindingDraftRequest) => {
    setFindingDraft(request);
    navigate(`/projects/${encodeURIComponent(request.engagementId)}/findings`);
    if (!api) return;
    void (async () => {
      try {
        const source: ResourceRef = { projectId: request.engagementId, kind: "evidence", id: request.evidenceId };
        const envelope = await api.createHandoff({
          projectId: request.engagementId,
          sourceRefs: [source],
          actionId: "draft_finding",
          originDeviceId: await desktopDeviceId(),
          sourceLabels: { [`evidence:${request.evidenceId}`]: request.title },
        });
        setActiveHandoffIds((current) => [...new Set([...current, envelope.id])]);
        navigate(`/projects/${encodeURIComponent(request.engagementId)}/findings?handoff=${encodeURIComponent(envelope.id)}`, { replace: true });
      } catch (error) {
        void logCaughtDiagnostic("interface.handoff.finding_create_failed", "The finding draft remained in memory, but its durable source handoff could not be created.", error, "handoffs");
      }
    })();
  }, [api, navigate]);

  const openAssistantSelection = useCallback((draft: SelectionActionDraft) => {
    if (draft.source.metadata?.recipient === "butler") {
      setButlerContext((current) => ({
        ...mergeAssistantDraft(current.projectId === engagement?.id ? current.drafts : [], draft),
        projectId: engagement?.id,
      }));
      return;
    }
    const currentSessionId = engagement
      ? assistantHandoffSessionId(engagement.id, location.pathname, location.search)
        ?? (assistantSnapshot.current?.engagementId === engagement.id ? assistantSnapshot.current.sessionId : undefined)
      : undefined;
    setAssistantContext((current) => mergeAssistantDraft(current.drafts, draft));
    const currentView = new URLSearchParams(location.search).get("view");
    const targetView = currentView === "terminal" ? "terminal" : "chat";
    navigate(engagement
      ? targetView === "terminal"
        ? `${projectSurface(engagement.id, "workbench")}?view=terminal${currentSessionId ? `&session=${encodeURIComponent(currentSessionId)}` : ""}`
        : assistantHandoffPath(engagement.id, currentSessionId)
      : `/?view=${targetView}`);
    void persistSelectionHandoff(draft, "ask_nebula", targetView, currentSessionId);
  }, [engagement, location.pathname, location.search, navigate, persistSelectionHandoff, setAssistantContext]);
  const removeButlerDraft = useCallback((index: number) => {
    setButlerContext((current) => ({ ...current, drafts: current.drafts.filter((_, position) => position !== index), notice: undefined }));
  }, []);
  const noteButlerDraft = useCallback((index: number, note: string | undefined) => {
    setButlerContext((current) => ({ ...current, drafts: current.drafts.map((draft, position) => position === index ? { ...draft, note: note?.trim() || undefined } : draft) }));
  }, []);
  const clearButlerDrafts = useCallback(() => setButlerContext({ drafts: [] }), []);
  const consumeButlerDrafts = useCallback((sent: SelectionActionDraft[]) => {
    setButlerContext((current) => ({
      ...current,
      drafts: current.drafts.filter((draft) => !sent.includes(draft)),
      notice: undefined,
    }));
  }, []);
  const clearButlerDraftNotice = useCallback(() => {
    setButlerContext((current) => ({ ...current, notice: undefined }));
  }, []);
  const openNoteSelection = useCallback((draft: SelectionActionDraft) => {
    setNoteDraft(draft);
    navigate(engagement ? `${projectSurface(engagement.id, "workbench")}?view=notes` : "/?view=notes");
    void persistSelectionHandoff(draft, "take_note", "notes");
  }, [engagement, navigate, persistSelectionHandoff, setNoteDraft]);
  const openRunSelection = useCallback((draft: SelectionActionDraft) => {
    setExecutionDraft(draft);
    navigate(engagement ? `${projectSurface(engagement.id, "workbench")}?view=terminal` : "/?view=terminal");
    void persistSelectionHandoff(draft, "run", "terminal");
  }, [engagement, navigate, persistSelectionHandoff, setExecutionDraft]);
  const removeAssistantDraft = useCallback((index: number) => {
    setAssistantContext((current) => ({
      drafts: current.drafts.filter((_, currentIndex) => currentIndex !== index),
    }));
  }, [setAssistantContext]);
  const clearAssistantDrafts = useCallback(() => {
    setAssistantContext(() => EMPTY_PACK);
    assistantGenerations.current.set(projectKey, (assistantGenerations.current.get(projectKey) ?? 0) + 1);
    const handoffs = new Map([...assistantHandoffs.current].filter(([, handoff]) => handoff.projectId === projectKey));
    for (const id of handoffs.keys()) {
      discardedAssistantHandoffs.current.add(id);
      assistantHandoffs.current.delete(id);
    }
    setActiveHandoffIds(current => current.filter(id => !handoffs.has(id)));
    for (const [id, { revision }] of handoffs) void cancelSelectionHandoff(id, revision);
    const current = locationRef.current;
    const parameters = new URLSearchParams(current.search);
    if (handoffs.has(parameters.get("handoff") ?? "")) {
      parameters.delete("handoff");
      navigate(`${current.pathname}${parameters.size ? `?${parameters}` : ""}`, { replace: true });
    }
  }, [cancelSelectionHandoff, navigate, projectKey, setAssistantContext]);
  const restoreAssistantDrafts = useCallback((unsent: SelectionActionDraft[]) => {
    if (!unsent.length) return;
    setAssistantContext((current) => current.drafts.reduce<AssistantDraftMerge>((pack, draft) => {
      if (pack.drafts.some((item) => sameAssistantDraft(item, draft))) return pack;
      const merged = mergeAssistantDraft(pack.drafts, draft);
      return { drafts: merged.drafts, notice: pack.notice ?? merged.notice };
    }, { drafts: unsent }));
  }, [setAssistantContext]);
  const consumeAssistantDrafts = useCallback((sent: SelectionActionDraft[]) => {
    if (sent.length) setAssistantContext((current) => ({ drafts: current.drafts.filter((draft) => !sent.some((item) => sameAssistantDraft(item, draft))) }));
  }, [setAssistantContext]);
  const clearAssistantDraftNotice = useCallback(() => {
    setAssistantContext((current) => ({ drafts: current.drafts }));
  }, [setAssistantContext]);
  const clearNoteDraft = useCallback(() => setNoteDraft(undefined), [setNoteDraft]);
  const clearExecutionDraft = useCallback(() => setExecutionDraft(undefined), [setExecutionDraft]);
  const clearFindingDraft = useCallback(() => setFindingDraft(undefined), []);
  const resolveSource = useCallback(
    (element: Element | null) => sourceForRoute(location.pathname, element),
    [location.pathname],
  );

  const value = useMemo<WorkbenchDraftContextValue>(() => ({
    assistantDrafts,
    assistantDraftNotice,
    butlerDrafts,
    butlerDraftNotice,
    noteDraft,
    executionDraft,
    findingDraft,
    activeHandoffIds,
    requestNebulaDraft,
    requestChatContext,
    registerAssistantSnapshot,
    requestNoteDraft,
    requestFindingDraft,
    removeAssistantDraft,
    clearAssistantDrafts,
    restoreAssistantDrafts,
    consumeAssistantDrafts,
    clearAssistantDraftNotice,
    removeButlerDraft,
    noteButlerDraft,
    clearButlerDrafts,
    consumeButlerDrafts,
    clearButlerDraftNotice,
    clearNoteDraft,
    clearExecutionDraft,
    clearFindingDraft,
  }), [
    popups,
    assistantDrafts,
    assistantDraftNotice,
    butlerDrafts,
    butlerDraftNotice,
    removeButlerDraft,
    noteButlerDraft,
    clearButlerDrafts,
    consumeButlerDrafts,
    clearButlerDraftNotice,
    clearAssistantDraftNotice,
    clearAssistantDrafts,
    restoreAssistantDrafts,
    consumeAssistantDrafts,
    clearNoteDraft,
    clearExecutionDraft,
    clearFindingDraft,
    executionDraft,
    findingDraft,
    activeHandoffIds,
    noteDraft,
    removeAssistantDraft,
    requestNebulaDraft,
    requestChatContext,
    registerAssistantSnapshot,
    requestNoteDraft,
    requestFindingDraft,
  ]);

  return <WorkbenchDraftContext.Provider value={value}>
    <SelectionActionsProvider
      onAsk={openPopup}
      onAddContext={openAssistantSelection}
      onAddNote={openNoteSelection}
      onRun={openRunSelection}
      resolveSource={resolveSource}
    >
      {children}
      {popups.map((popup, placementIndex) => <AskNebulaPopup key={popup.id} api={api} snapshot={popup.snapshot}
        context={popup.draft} placementIndex={placementIndex}
        onVisibilityChange={(visible) => setPopups((currentPopups) => currentPopups.map((candidate) =>
          candidate.id === popup.id ? { ...candidate, visible } : candidate))}
        onClose={() => setPopups((currentPopups) => currentPopups.filter((candidate) => candidate.id !== popup.id))} />)}
    </SelectionActionsProvider>
  </WorkbenchDraftContext.Provider>;
}

export function useWorkbenchDrafts(): WorkbenchDraftContextValue {
  const value = useContext(WorkbenchDraftContext);
  if (!value) throw new Error("useWorkbenchDrafts must be used inside WorkbenchDraftProvider.");
  return value;
}

/** Butler is also rendered in isolated component tests without the app shell. */
export function useOptionalWorkbenchDrafts(): WorkbenchDraftContextValue | undefined {
  return useContext(WorkbenchDraftContext);
}
