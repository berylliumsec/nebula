import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { ArrowLeft, Braces, Bug, Check, Download, PanelLeft, Plus, SquareTerminal, Columns2, Eye, FileCheck2, FilePlus2, Folder, FolderSync, GitBranch, GripVertical, ListChecks, ListTodo, MessageSquareText, MoreHorizontal, Paintbrush, PencilLine, Play, RefreshCw, RotateCcw, Search, Settings2, ShieldAlert, Sparkles, TextSearch, X } from "lucide-react";
import { ApiError, type ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { ExecutionLanguage, WorkspaceEntry, WorkspaceSearchMatch } from "../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { newEditorBufferId, useWorkbenchEditor, type WorkbenchEditorBuffer } from "../state/WorkbenchEditorContext";
import { CodeMirrorSurface, languageLabelForPath, type AgentChangeMark, type EditorViewport } from "./CodeMirrorSurface";
import { ModalSurface, useConfirmation } from "./DialogSystem";
import { WorkspaceEntryContextMenu, type WorkspaceEntryMenuState } from "./WorkspaceEntryContextMenu";
import { InlineValidationNotice } from "./InlineValidationNotice";
import { AIWritingDialog } from "./AIWritingDialog";
import type { HarnessProfile, ProviderHealth, WritingTransformResponse } from "../api/types";
import { codeSuggestionRuntimeOptions } from "./aiRuntimes";
import type { CompletionContext, CompletionResult } from "@codemirror/autocomplete";
import { sha256Hex } from "../sha256";
import { StandardEmptyState } from "./SurfacePrimitives";
import { shortcutHint } from "./shortcutLabel";
import { EditorWorkspaceSearch } from "./EditorWorkspaceSearch";
import type { FencedRunCandidate } from "./AssistantMarkdown";
import { EditorSourceControl, sourceControlMarks, useEditorSourceControl } from "./EditorSourceControl";
import { IconAction } from "./IconAction";
import { WorkspaceBreadcrumbs, WorkspaceExplorer, knownBinaryFile, parentPath, useWorkspaceBrowse, useWorkspaceTree } from "./WorkspaceExplorer";
import { WorkspaceConflictDiff } from "./WorkspaceDiff";
import { EditorPreferencesDialog } from "./EditorPreferencesDialog";
import { codeMirrorKey, eventMatchesShortcut, useEditorPreferences } from "../state/editorPreferences";
import type { LanguageServerState } from "../api/languageServer";
import { EditorTasksDialog } from "./EditorTasksDialog";
import { EditorDebuggerPanel } from "./EditorDebuggerPanel";
import { useOptionalChrome } from "../state/ChromeContext";
import { EditorEnvironmentDialog } from "./EditorEnvironmentDialog";
import type { FindingDraftRequest } from "../state/WorkbenchDraftContext";

import { useEditorSidebarWidth } from "./useEditorSidebarWidth";
import { FileGlyphIcon } from "./fileIcons";
import { EditorMarkdownPreview } from "./EditorMarkdownPreview";
import { normalizeLineEndings, withLineEndingsOf } from "./editorLineEndings";

const MAX_EDITOR_BYTES = 1024 * 1024;
/** Long enough that a pause between words is not mistaken for a stop. */
const AUTO_SAVE_DELAY_MS = 1000;
const isMarkdownPath = (path: string) => /\.(md|markdown)$/i.test(path);

type WorkspaceConflictKind = "changed" | "deleted";

interface CodeEditorPanelProps {
  active: boolean;
  api: ApiClient;
  engagementId: string;
  /** Device-local editor tabs and unsaved buffers belong to this conversation. */
  editorSessionKey?: string;
  workspacePath?: string;
  engagementName?: string;
  providers?: ProviderHealth[];
  harnesses?: HarnessProfile[];
  onRun?: (candidate: FencedRunCandidate) => void;
  onOpenTerminal?: () => void;
  onManageFiles?: (path?: string) => void;
  onCreateFindingDraft?: (draft: FindingDraftRequest) => void;
  onUseWithAssistant?: (context: {
    text: string;
    sourceKind: "workspace_file" | "debug_snapshot";
    sourceId: string;
    sourceLabel: string;
    truncated: boolean;
  }) => void;
  initialWorkspaceSearch?: string;
  initialChanges?: boolean;
  /** Workspace-relative file to open once, e.g. from a guide's `?openFile=`. */
  initialOpenPath?: string;
  initialOpenLine?: number;
  initialOpenRequest?: string;
  /** Files and folders a chat changed, marked in the file list by that chat's state. */
  fileMarks?: Record<string, "waiting" | "working" | "failed" | "idle">;
  /** Lines chats added or changed, per workspace path. */
  changeMarks?: Record<string, AgentChangeMark[]>;
  /** The saved file open in the primary pane, for panels beside the editor. */
  onActiveFileChange?: (path: string | undefined) => void;
}

function validWorkspacePath(path: string): boolean {
  return Boolean(path)
    && path.length <= 4096
    && !path.startsWith("/")
    && !path.includes("\\")
    && path.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

async function decodeWorkspaceFile(blob: Blob): Promise<{ byteOrderMark: boolean; content: string; sha256: string }> {
  if (blob.size > MAX_EDITOR_BYTES) throw new Error("This file is larger than the editor's 1 MiB text limit.");
  const bytes = await blob.arrayBuffer();
  const payload = new Uint8Array(bytes);
  // Keep the byte order mark out of the editable text but remember it, so a
  // save re-emits exactly the prefix the file had instead of silently dropping it.
  const decoded = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(payload);
  const byteOrderMark = decoded.startsWith("\uFEFF");
  const content = byteOrderMark ? decoded.slice(1) : decoded;
  if (content.includes("\0")) throw new Error("This file appears to be binary and cannot be edited as text.");
  return {
    byteOrderMark,
    content,
    sha256: sha256Hex(payload),
  };
}

function nextUntitledPath(directory: string, entries: WorkspaceEntry[], buffers: WorkbenchEditorBuffer[]): string {
  const names = new Set(entries.map((entry) => entry.name));
  for (const candidate of buffers) {
    const parts = candidate.filePath.split("/");
    const parent = parts.slice(0, -1).join("/");
    if (parent === directory) names.add(parts.at(-1) ?? "");
  }
  let name = "untitled.txt";
  let suffix = 2;
  while (names.has(name)) name = `untitled-${suffix++}.txt`;
  return directory ? `${directory}/${name}` : name;
}

type RestoreProblem = { kind: "waiting" } | { kind: "failed"; reason: string };

/** Stands in for a reopened tab's editor until its file has loaded, so nothing typed or saved can replace the file. */
function EditorRestorePane({ filePath, problem, onRetry }: { filePath: string; problem?: RestoreProblem; onRetry(): void }) {
  if (problem?.kind === "failed") return <div className="code-editor-restore">
    <DiagnosticErrorNotice error={`Could not restore ${filePath}: ${problem.reason}`} fallback="The file could not be restored." compact />
    <p>The workspace file is unchanged. Editing starts once it loads.</p>
    <button className="button quiet" type="button" onClick={onRetry}><RefreshCw size={13} /> Retry</button>
  </div>;
  return <p className="code-editor-restore" role="status">{problem ? `Waiting for the project to start. ${filePath} loads when it does.` : `Loading ${filePath}…`}</p>;
}

export function CodeEditorPanel({ active, api, engagementId, editorSessionKey, workspacePath, engagementName, providers = [], harnesses = [], onRun, onOpenTerminal, onManageFiles, onCreateFindingDraft, onUseWithAssistant, initialWorkspaceSearch, initialChanges, initialOpenPath, initialOpenLine, initialOpenRequest, fileMarks, changeMarks, onActiveFileChange }: CodeEditorPanelProps) {

  const sidebarSize = useEditorSidebarWidth();
  const confirm = useConfirmation();
  const chrome = useOptionalChrome();
  const openPalette = chrome?.openPalette;
  const setContextualCommands = chrome?.setContextualCommands;
  const canManageFiles = Boolean(onManageFiles);
  const { buffer, buffers, activateBuffer, closeBuffer, closeSplit, focusPane, persistenceError, persistenceState, primaryBuffer, retryPersistence, secondaryBuffer, setBuffer, splitEditor, updateBuffer: updateBufferById, updateBuffers } = useWorkbenchEditor(editorSessionKey ?? engagementId);
  const { preferences, savePreferences } = useEditorPreferences();
  const id = useId();
  const browse = useWorkspaceBrowse(engagementId);
  const { prefs, navigate, forget } = browse;
  const tree = useWorkspaceTree(api, engagementId, active, browse);
  const { directory } = prefs;
  const entries = tree.folders[directory]?.listing?.entries ?? [];
  const [tabsOpen, setTabsOpen] = useState(false);
  const [sidebarVisible, setSidebarVisible] = useState(true);
  const [opening, setOpening] = useState(false);
  const openRequest = useRef<AbortController | undefined>(undefined);
  const viewport = useRef(new Map<string, EditorViewport>());
  const [unsupportedFile, setUnsupportedFile] = useState<WorkspaceEntry>();
  const [closeTargetId, setCloseTargetId] = useState<string>();
  const closeTarget = buffers.find((candidate) => candidate.id === closeTargetId);
  const [comparison, setComparison] = useState<{ path: string; draft: string; disk: string }>();
  const [comparing, setComparing] = useState(false);
  const comparisonRequest = useRef<AbortController | undefined>(undefined);
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  const savingRef = useRef(false);
  const [saving, setSaving] = useState(false);
  const [failedSave, setFailedSave] = useState<string>();
  const [error, setError] = useState<string>();
  const [validationError, setValidationError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [workspaceConflicts, setWorkspaceConflicts] = useState<Record<string, WorkspaceConflictKind>>({});
  const [syncing, setSyncing] = useState(false);
  const [cursor, setCursor] = useState({ line: 1, column: 1 });
  const [entryMenu, setEntryMenu] = useState<WorkspaceEntryMenuState>();
  const [selection, setSelection] = useState<{ text: string; from: number; to: number }>();
  const [suggestionOpen, setSuggestionOpen] = useState(false);
  const [suggestionRevision, setSuggestionRevision] = useState<string>();
  const [localCompletionEnabled, setLocalCompletionEnabled] = useState(true);
  const [mobileFilesOpen, setMobileFilesOpen] = useState(false);
  const [editorToolsOpen, setEditorToolsOpen] = useState(false);
  const [previewBufferIds, setPreviewBufferIds] = useState<ReadonlySet<string>>(() => new Set());
  const [findRequest, setFindRequest] = useState(0);
  const [gotoLineRequest, setGotoLineRequest] = useState(0);
  const [problemsRequest, setProblemsRequest] = useState(0);
  const [formatRequest, setFormatRequest] = useState(0);
  const [definitionRequest, setDefinitionRequest] = useState(0);
  const [referencesRequest, setReferencesRequest] = useState(0);
  const [renameRequest, setRenameRequest] = useState(0);
  const [tasksOpen, setTasksOpen] = useState(false);
  const [debuggerOpen, setDebuggerOpen] = useState(false);
  const [breakpoints, setBreakpoints] = useState<Record<string, number[]>>({});
  const skipBreakpointPersist = useRef(false);
  const [workspaceSearchMode, setWorkspaceSearchMode] = useState<"files" | "text">();
  useEffect(() => {
    if (active && initialWorkspaceSearch) setWorkspaceSearchMode("text");
  }, [active, initialWorkspaceSearch]);
  const [sidebarMode, setSidebarMode] = useState<"files" | "source-control">("files");
  useEffect(() => { if (initialChanges) setSidebarMode("source-control"); }, [engagementId, initialChanges]);
  const [sourceControlRevision, setSourceControlRevision] = useState(0);
  const sourceControl = useEditorSourceControl(api, engagementId, active, sourceControlRevision);
  const gitMarks = useMemo(() => sourceControlMarks(sourceControl.status), [sourceControl.status]);
  const [preferencesOpen, setPreferencesOpen] = useState(false);
  const [environmentOpen, setEnvironmentOpen] = useState(false);
  // Why a reopened tab has no content yet. Until its file loads the tab is not editable.
  const [restoreProblems, setRestoreProblems] = useState<Record<string, RestoreProblem>>({});
  const [navigation, setNavigation] = useState<{ path: string; line: number; column: number; request: number }>();
  const [preserving, setPreserving] = useState(false);
  const [preservedEvidence, setPreservedEvidence] = useState<Record<string, { evidenceId: string; sha256: string }>>({});
  const [languageServerState, setLanguageServerState] = useState<LanguageServerState>("connecting");
  const restoringIds = useRef(new Set<string>());
  const restoreController = useRef(new AbortController());
  const buffersRef = useRef(buffers);
  const updateBufferRef = useRef(updateBufferById);
  const reconcileRequest = useRef(0);
  buffersRef.current = buffers;
  updateBufferRef.current = updateBufferById;
  const suggestionRuntimes = useMemo(() => codeSuggestionRuntimeOptions(providers, harnesses), [providers, harnesses]);
  const unrestored = Boolean(buffer?.restoreFromCore);
  const dirty = Boolean(buffer && (!buffer.existing || buffer.content !== buffer.savedContent));
  const activeSavedPath = buffer?.existing ? buffer.filePath : undefined;
  useEffect(() => { onActiveFileChange?.(activeSavedPath); }, [activeSavedPath, onActiveFileChange]);
  const conflict = buffer ? workspaceConflicts[buffer.id] : undefined;
  const anyDirty = buffers.some((candidate) => !candidate.existing || candidate.content !== candidate.savedContent);
  const revealFolder = (path: string) => {
    navigate(path);
    setSidebarMode("files");
    setSidebarVisible(true);
    setMobileFilesOpen(true);
  };
  useEffect(() => {
    if (active && activeSavedPath) navigate(parentPath(activeSavedPath), activeSavedPath, true);
  }, [active, activeSavedPath, navigate]);
  useEffect(() => {
    const visual = window.visualViewport;
    if (!active || !visual) return;
    const panel = sidebarSize.panelRef.current;
    const measure = () => {
      const visible = window.innerHeight - visual.height > 140 && visual.scale <= 1.1;
      setKeyboardOpen(visible);
      if (visible && panel) {
        const top = Math.max(0, panel.getBoundingClientRect().top - visual.offsetTop);
        panel.style.setProperty("--editor-visible-height", `${Math.max(0, visual.height - top)}px`);
      } else panel?.style.removeProperty("--editor-visible-height");
    };
    visual.addEventListener("resize", measure);
    visual.addEventListener("scroll", measure);
    measure();
    return () => {
      visual.removeEventListener("resize", measure);
      visual.removeEventListener("scroll", measure);
      panel?.style.removeProperty("--editor-visible-height");
    };
  }, [active, sidebarSize.panelRef]);
  useEffect(() => () => {
    openRequest.current?.abort();
    comparisonRequest.current?.abort();
  }, [engagementId]);

  useEffect(() => {
    if (!active || !setContextualCommands) return;
    const dispatch = (command: string) => () => document.dispatchEvent(new CustomEvent("nebula-editor-command", { detail: command }));
    const python = Boolean(buffer?.filePath.endsWith(".py"));
    setContextualCommands([
      { id: "editor.quickOpen", label: "Editor: Quick Open", description: "Open a file from the current project workspace", keywords: "file go", shortcut: preferences.keybindings.quickOpen, run: dispatch("quickOpen") },
      { id: "editor.manageFiles", label: "Editor: Manage Files", description: "Browse, preview, and upload project workspace files", keywords: "explorer file upload", disabled: !canManageFiles, run: dispatch("manageFiles") },
      { id: "editor.workspaceSearch", label: "Editor: Search Workspace", description: "Search text across bounded project files", keywords: "find grep text", shortcut: preferences.keybindings.workspaceSearch, run: dispatch("workspaceSearch") },
      { id: "editor.find", label: "Editor: Find in File", description: buffer ? `Search ${buffer.filePath}` : "Open a file before searching", keywords: "search current", shortcut: preferences.keybindings.find, disabled: !buffer, run: dispatch("find") },
      { id: "editor.gotoLine", label: "Editor: Go to Line", description: buffer ? "Jump to a line and column in the active file" : "Open a file first", keywords: "line column jump navigate", shortcut: preferences.keybindings.gotoLine, disabled: !buffer, run: dispatch("gotoLine") },
      { id: "editor.problems", label: "Editor: Show Problems", description: python ? "Show Python language-server diagnostics" : "Problems currently requires an open Python file", keywords: "diagnostics errors warnings", shortcut: preferences.keybindings.problems, disabled: !python, run: dispatch("problems") },
      { id: "editor.format", label: "Editor: Format Document", description: python ? "Format the saved Python document with Ruff" : "Formatting currently requires an open Python file", keywords: "ruff python", shortcut: preferences.keybindings.format, disabled: !python, run: dispatch("format") },
      { id: "editor.rename", label: "Editor: Rename Symbol", description: python ? "Preview a workspace-safe Python rename" : "Rename currently requires an open Python file", keywords: "refactor python", shortcut: preferences.keybindings.rename, disabled: !python, run: dispatch("rename") },
      { id: "editor.definition", label: "Editor: Go to Definition", description: python ? "Navigate to the symbol definition in this bounded Python buffer" : "Definition navigation currently requires an open Python file", keywords: "symbol declaration navigate", shortcut: preferences.keybindings.definition, disabled: !python, run: dispatch("definition") },
      { id: "editor.references", label: "Editor: Find References", description: python ? "List references from bounded Python intelligence" : "Reference search currently requires an open Python file", keywords: "symbol usage navigate", shortcut: preferences.keybindings.references, disabled: !python, run: dispatch("references") },
      { id: "editor.tasks", label: "Editor: Project Tasks and Tests", description: onRun ? "Discover project-native tasks and review before execution" : "Reviewed execution is unavailable in this session", keywords: "build test pytest npm make cargo go", shortcut: preferences.keybindings.tasks, disabled: !onRun, run: dispatch("tasks") },
      { id: "editor.debug", label: "Editor: Debug Saved Python", description: !python ? "Debugging requires an open Python file" : dirty || !buffer?.expectedSha256 ? "Open the review, then save exact file bytes before launch" : "Review an isolated, read-only, network-disabled debug launch", keywords: "breakpoint debugpy DAP security", shortcut: preferences.keybindings.debug, disabled: !python, run: dispatch("debug") },
      { id: "editor.split", label: secondaryBuffer ? "Editor: Close Split" : "Editor: Split Editor", description: buffers.length < 2 ? "Open another file before splitting" : "View two open files side by side", keywords: "pane layout", shortcut: preferences.keybindings.splitEditor, disabled: buffers.length < 2, run: dispatch("splitEditor") },
      { id: "editor.settings", label: "Editor: Settings and Keybindings", description: "Configure device-local editor behavior and shortcuts", keywords: "preferences keyboard", run: dispatch("settings") },
      { id: "editor.environment", label: "Editor: Workspace Environment", description: "Inspect the shared project folder and existing Kali runtime", keywords: "remote container terminal workspace linked folder", run: dispatch("environment") },
      { id: "editor.finding", label: "Editor: Draft Candidate Finding", description: !buffer?.existing || dirty ? "Save exact source bytes before creating an evidence-backed candidate" : onCreateFindingDraft ? "Preserve exact source evidence and continue in Findings" : "The Findings handoff is unavailable", keywords: "security vulnerability evidence assessment report", disabled: !buffer?.existing || dirty || !onCreateFindingDraft, run: dispatch("finding") },
    ]);
    return () => setContextualCommands([]);
  }, [active, buffer, buffers.length, canManageFiles, dirty, onCreateFindingDraft, onRun, preferences.keybindings, secondaryBuffer, setContextualCommands]);

  useEffect(() => {
    skipBreakpointPersist.current = true;
    try {
      const saved = localStorage.getItem(`nebula.editor.breakpoints.${engagementId}`);
      setBreakpoints(saved ? JSON.parse(saved) as Record<string, number[]> : {});
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.code_editor.breakpoints_load", "Saved editor breakpoints could not be restored on this device.", caughtError, "code_editor");
      setBreakpoints({});
    }
  }, [engagementId]);

  useEffect(() => {
    if (skipBreakpointPersist.current) {
      skipBreakpointPersist.current = false;
      return;
    }
    try {
      localStorage.setItem(`nebula.editor.breakpoints.${engagementId}`, JSON.stringify(breakpoints));
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.code_editor.breakpoints_persist", "Editor breakpoints could not be saved on this device.", caughtError, "code_editor");
      // Breakpoints remain usable for this page when browser persistence is unavailable.
    }
  }, [breakpoints, engagementId]);

  const toggleBreakpoint = useCallback((path: string, line: number) => {
    setBreakpoints((current) => {
      const selected = new Set(current[path] ?? []);
      if (selected.has(line)) selected.delete(line);
      else selected.add(line);
      return { ...current, [path]: [...selected].sort((left, right) => left - right) };
    });
  }, []);

  const reconcileOpenFiles = useCallback(async (signal?: AbortSignal) => {
    const candidates = buffersRef.current.filter((candidate) => candidate.existing && !candidate.restoreFromCore);
    if (!candidates.length) return;
    const request = ++reconcileRequest.current;
    setSyncing(true);
    let reloaded = 0;
    let conflicted = 0;
    let recovered = 0;
    const failures: string[] = [];
    const nextConflicts: Record<string, WorkspaceConflictKind | undefined> = {};
    try {
      for (const candidate of candidates) {
        if (signal?.aborted) return;
        try {
          const decoded = await decodeWorkspaceFile(await api.downloadWorkspaceFile(engagementId, candidate.filePath, signal));
          const latest = buffersRef.current.find((current) => current.id === candidate.id);
          if (!latest?.existing || latest.expectedSha256 !== candidate.expectedSha256) continue;
          if (decoded.sha256 === latest.expectedSha256) {
            nextConflicts[candidate.id] = undefined;
            continue;
          }
          if (latest.content !== latest.savedContent) {
            nextConflicts[candidate.id] = "changed";
            conflicted += 1;
          } else {
            updateBufferRef.current(candidate.id, {
              byteOrderMark: decoded.byteOrderMark,
              content: decoded.content,
              expectedSha256: decoded.sha256,
              savedContent: decoded.content,
            });
            nextConflicts[candidate.id] = undefined;
            reloaded += 1;
          }
        } catch (caughtError) {
          if (signal?.aborted) return;
          if (caughtError instanceof ApiError && caughtError.status === 404) {
            const latest = buffersRef.current.find((current) => current.id === candidate.id);
            if (!latest?.existing || latest.expectedSha256 !== candidate.expectedSha256) continue;
            if (latest.content !== latest.savedContent) {
              nextConflicts[candidate.id] = "deleted";
              conflicted += 1;
            } else {
              updateBufferRef.current(candidate.id, { existing: false, expectedSha256: undefined });
              nextConflicts[candidate.id] = undefined;
              recovered += 1;
            }
          } else {
            failures.push(candidate.filePath);
            void logCaughtDiagnostic("interface.code_editor.reconcile", `The editor could not reconcile ${candidate.filePath} with the project workspace.`, caughtError, "code_editor");
          }
        }
      }
      setWorkspaceConflicts((current) => {
        const next = { ...current };
        for (const [id, kind] of Object.entries(nextConflicts)) {
          if (kind) next[id] = kind;
          else delete next[id];
        }
        return next;
      });
      if (failures.length) {
        setError(`Could not check ${failures.length} open ${failures.length === 1 ? "file" : "files"} for external changes. Refresh to retry; your editor drafts are unchanged.`);
      } else if (conflicted) {
        setNotice(`${conflicted} open ${conflicted === 1 ? "draft has" : "drafts have"} newer workspace changes. Review each flagged tab before saving.`);
      } else if (reloaded || recovered) {
        const updates = [reloaded && `${reloaded} reloaded`, recovered && `${recovered} retained as a recoverable draft`].filter(Boolean).join("; ");
        setNotice(`Workspace synchronized: ${updates}.`);
      }
    } finally {
      if (reconcileRequest.current === request) setSyncing(false);
    }
  }, [api, engagementId]);

  const wasActive = useRef(false);

  useEffect(() => {
    if (!active) {
      wasActive.current = false;
      return;
    }
    const controller = new AbortController();
    if (!wasActive.current) void reconcileOpenFiles(controller.signal);
    wasActive.current = true;
    return () => controller.abort();
  }, [active, reconcileOpenFiles]);

  useEffect(() => {
    setError(undefined);
    setNotice(undefined);
    setWorkspaceConflicts({});
    setSidebarMode(initialChanges ? "source-control" : "files");
  }, [engagementId]);

  useEffect(() => {
    const controller = new AbortController();
    restoreController.current = controller;
    restoringIds.current.clear();
    setRestoreProblems({});
    return () => controller.abort();
  }, [api, engagementId]);

  useEffect(() => {
    if (!active) return;
    for (const candidate of [primaryBuffer, secondaryBuffer]) {
      if (!candidate?.restoreFromCore || restoringIds.current.has(candidate.id) || restoreProblems[candidate.id]?.kind === "failed") continue;
      const { signal } = restoreController.current;
      restoringIds.current.add(candidate.id);
      const waiting = () => setRestoreProblems((current) => ({ ...current, [candidate.id]: { kind: "waiting" } }));
      void readWhenProjectReady(api.projectRuntime, () => api.downloadWorkspaceFile(engagementId, candidate.filePath, signal), signal, waiting)
        .then(decodeWorkspaceFile)
        .then((decoded) => {
          if (signal.aborted) return;
          updateBufferById(candidate.id, {
            byteOrderMark: decoded.byteOrderMark,
            content: decoded.content,
            expectedSha256: decoded.sha256,
            restoreFromCore: false,
            savedContent: decoded.content,
          });
        })
        .catch((restoreError) => {
          if (signal.aborted) return;
          void logCaughtDiagnostic("interface.code_editor.restore", "A restored editor tab could not reload its workspace file.", restoreError, "code_editor");
          setRestoreProblems((current) => ({ ...current, [candidate.id]: { kind: "failed", reason: restoreError instanceof Error ? restoreError.message : "The file could not be read." } }));
        })
        .finally(() => { if (!signal.aborted) restoringIds.current.delete(candidate.id); });
    }
  }, [active, api, engagementId, primaryBuffer, restoreProblems, secondaryBuffer, updateBufferById]);

  const retryRestore = (id: string) => setRestoreProblems((current) => {
    const { [id]: _failed, ...rest } = current;
    return rest;
  });

  useEffect(() => {
    if (!anyDirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [anyDirty]);

  const openFile = async (entry: WorkspaceEntry, skipDirtyCheck = false, line?: number, column = 1) => {
    openRequest.current?.abort();
    setOpening(false);
    setError(undefined);
    const open = buffers.find((candidate) => candidate.existing && candidate.filePath === entry.path);
    if (!skipDirtyCheck && open) {
      activateBuffer(open.id);
      navigate(parentPath(entry.path), entry.path, true);
      if (line) setNavigation({ path: entry.path, line, column, request: Date.now() });
      setMobileFilesOpen(false);
      setSidebarMode("files");
      return;
    }
    const openInFiles = () => {
      navigate(parentPath(entry.path), entry.path, false, line ? { line, column } : undefined);
      if (onManageFiles) onManageFiles(entry.path);
      else setUnsupportedFile(entry);
    };
    if (!skipDirtyCheck && (entry.size > MAX_EDITOR_BYTES || knownBinaryFile(entry.path))) { openInFiles(); return; }
    const controller = new AbortController();
    openRequest.current = controller;
    setOpening(true);
    setNotice(undefined);
    try {
      const blob = await readWhenProjectReady(api.projectRuntime, () => api.downloadWorkspaceFile(engagementId, entry.path, controller.signal), controller.signal);
      if (controller.signal.aborted) return;
      let decoded;
      try { decoded = await decodeWorkspaceFile(blob); }
      catch (error) { if (skipDirtyCheck) throw error; openInFiles(); return; }
      if (controller.signal.aborted) return;
      setBuffer({
        id: open?.id ?? newEditorBufferId("file"),
        byteOrderMark: decoded.byteOrderMark,
        content: decoded.content,
        expectedSha256: decoded.sha256,
        existing: true,
        filePath: entry.path,
        savedContent: decoded.content,
      });
      if (open) setWorkspaceConflicts((current) => {
        const next = { ...current };
        delete next[open.id];
        return next;
      });
      setCursor({ line: 1, column: 1 });
      if (line) setNavigation({ path: entry.path, line, column, request: Date.now() });
      setSidebarMode("files");
      setMobileFilesOpen(false);
    } catch (error) {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.code_editor.open", "The code editor could not open a workspace file.", error, "code_editor");
      setError(error instanceof Error ? error.message : "Could not open this file.");
      if (error instanceof ApiError && error.status === 404) forget(entry.path);
    } finally {
      if (openRequest.current === controller) setOpening(false);
    }
  };

  const openPath = (path: string, line?: number) => openFile({ path, name: path.split("/").at(-1) ?? path, kind: "file", size: -1, modifiedAt: "" }, false, line);
  const showEntryMenu = (entry: WorkspaceEntry, anchor: HTMLButtonElement, point?: { x: number; y: number }) => {
    const rect = anchor.getBoundingClientRect();
    setEntryMenu({ entry, x: point?.x ?? rect.right - 242, y: point?.y ?? rect.bottom + 4 });
  };

  const createFile = () => {
    setBuffer({
      id: newEditorBufferId(),
      content: "",
      existing: false,
      filePath: nextUntitledPath(directory, entries, buffers),
      savedContent: "",
    });
    setError(undefined);
    setNotice("Choose a workspace-relative path, then start typing.");
    setCursor({ line: 1, column: 1 });
    setMobileFilesOpen(false);
  };

  const save = useCallback(async (force = false, target = buffer, closeOnSuccess = false) => {
    // A tab whose file has not loaded holds no text of its own to save.
    if (!target || target.restoreFromCore || savingRef.current || (!force && workspaceConflicts[target.id])) return;
    const path = target.filePath.trim();
    if (!validWorkspacePath(path)) {
      setValidationError("Enter a workspace-relative file path without empty, . or .. segments.");
      return;
    }
    const payload = new Blob([target.byteOrderMark ? `\uFEFF${target.content}` : target.content], { type: "text/plain;charset=utf-8" });
    if (payload.size > MAX_EDITOR_BYTES) {
      setValidationError("Editor files may not exceed 1 MiB when encoded as UTF-8.");
      return;
    }
    savingRef.current = true;
    setSaving(true);
    setFailedSave(undefined);
    setError(undefined);
    setValidationError(undefined);
    setNotice(undefined);
    setWorkspaceConflicts((current) => {
      const next = { ...current };
      delete next[target.id];
      return next;
    });
    try {
      const result = await api.uploadWorkspaceFile(
        engagementId,
        path,
        payload,
        target.existing,
        undefined,
        force ? undefined : target.expectedSha256,
      );
      // The receipt advances the saved baseline while newer typing remains in the live draft.
      updateBufferById(target.id, {
        byteOrderMark: target.byteOrderMark,
        expectedSha256: result.sha256,
        existing: true,
        filePath: result.path,
        savedContent: target.content,
      });
      if (closeOnSuccess) closeBuffer(target.id, (current) => current.existing && current.filePath === result.path && current.content === target.content);
      setWorkspaceConflicts((current) => {
        const next = { ...current };
        delete next[target.id];
        return next;
      });
      setSourceControlRevision((revision) => revision + 1);

      const parent = result.path.includes("/") ? result.path.slice(0, result.path.lastIndexOf("/")) : "";
      void tree.load(parent);
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.code_editor.save", "The code editor could not save a workspace file.", caughtError, "code_editor");
      if (caughtError instanceof ApiError && caughtError.status === 412) {
        setWorkspaceConflicts((current) => ({ ...current, [target.id]: "changed" }));
        setError("This file changed in Terminal or another workspace client after you opened it.");
      } else if (caughtError instanceof ApiError && caughtError.status === 409 && !target.existing) {
        setError("A workspace file already exists at this path. Choose another filename.");
      } else {
        setFailedSave(target.id);
        setError(caughtError instanceof Error ? caughtError.message : "Could not save this file.");
      }
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }, [api, buffer, closeBuffer, engagementId, tree.load, updateBufferById, workspaceConflicts]);

  /**
   * Auto-save never invents a file. A draft that has no workspace path yet, or
   * one whose workspace copy moved underneath it, still waits for the operator:
   * the conflict banner is the decision point, not a silent overwrite.
   */
  const autoSavable = Boolean(buffer?.existing && dirty && !saving && !conflict && validWorkspacePath(buffer.filePath.trim()));

  useEffect(() => {
    if (!active || preferences.autoSave !== "afterDelay" || !autoSavable || !buffer) return;
    const timer = globalThis.setTimeout(() => void save(false, buffer), AUTO_SAVE_DELAY_MS);
    return () => globalThis.clearTimeout(timer);
  }, [active, autoSavable, buffer, preferences.autoSave, save]);

  useEffect(() => {
    if (!active || preferences.autoSave !== "onFocusChange" || !autoSavable || !buffer) return;
    const panel = sidebarSize.panelRef.current;
    const flush = () => void save(false, buffer);
    const leaving = (event: FocusEvent) => {
      // Focus moving inside the editor's own shadow root retargets to the host,
      // so this only fires when focus really left the Coding panel.
      if (panel && event.relatedTarget instanceof Node && panel.contains(event.relatedTarget)) return;
      flush();
    };
    panel?.addEventListener("focusout", leaving);
    globalThis.addEventListener("blur", flush);
    return () => {
      panel?.removeEventListener("focusout", leaving);
      globalThis.removeEventListener("blur", flush);
    };
  }, [active, autoSavable, buffer, preferences.autoSave, save, sidebarSize.panelRef]);

  const reloadConflict = async () => {
    if (!buffer) return;
    const approved = await confirm({
      title: "Reload the workspace file?",
      message: "This discards your unsaved editor changes and loads the version currently in /workspace.",
      confirmLabel: "Reload file",
      tone: "danger",
    });
    if (approved) await openFile({ path: buffer.filePath, name: buffer.filePath.split("/").at(-1) ?? buffer.filePath, kind: "file", size: 0, modifiedAt: new Date().toISOString() }, true);
  };

  const forceOverwrite = async () => {
    const approved = await confirm({
      title: "Overwrite the newer workspace file?",
      message: "This replaces the version changed outside the editor with your current draft.",
      confirmLabel: "Overwrite file",
      tone: "danger",
    });
    if (approved) await save(true);
  };

  const keepDeletedDraft = () => {
    if (!buffer) return;
    const filePath = buffer.filePath.replace(/(\.[^./]+)?$/, (extension) => `-copy${extension}`);
    updateBufferById(buffer.id, { existing: false, expectedSha256: undefined, filePath });
    setWorkspaceConflicts((current) => {
      const next = { ...current };
      delete next[buffer.id];
      return next;
    });
    setError(undefined);
    setNotice("The deleted workspace file is now an unsaved draft with a new name. Review the path before saving.");
  };

  const updateBuffer = (changes: Partial<WorkbenchEditorBuffer>) => {
    if (buffer) updateBufferById(buffer.id, changes);
  };

  const openSuggestion = () => {
    if (!buffer) return;
    setSuggestionRevision(buffer.expectedSha256);
    setSuggestionOpen(true);
  };

  const applySuggestion = (result: WritingTransformResponse) => {
    if (!buffer || suggestionRevision !== buffer.expectedSha256) {
      setError("The file changed while the suggestion was being prepared. Reload it before applying.");
      setSuggestionOpen(false);
      return;
    }
    if (selection) {
      // The suggestion was reviewed against the selected range, so it is
      // spliced there rather than into the first identical text in the file.
      // Editor offsets count every line break as one character.
      const draft = normalizeLineEndings(buffer.content);
      if (draft.slice(selection.from, selection.to) !== selection.text) {
        setError("The selected code changed while the suggestion was being prepared. Select it again before applying.");
        setSuggestionOpen(false);
        return;
      }
      updateBuffer({ content: withLineEndingsOf(buffer.content, `${draft.slice(0, selection.from)}${result.content}${draft.slice(selection.to)}`) });
    } else {
      updateBuffer({ content: withLineEndingsOf(buffer.content, result.content) });
    }
    setNotice("Suggestion applied to the editor draft. Review it, then save explicitly.");
    setSuggestionOpen(false);
  };

  const completionSource = async (context: CompletionContext): Promise<CompletionResult | null> => {
    if (!localCompletionEnabled || !buffer || !context.matchBefore(/[A-Za-z_][A-Za-z0-9_]*/)?.text) return null;
    const items = await api.completeCode(engagementId, buffer.filePath, context.state.doc.toString(), context.pos);
    return { from: context.matchBefore(/[A-Za-z_][A-Za-z0-9_]*/)?.from ?? context.pos, options: items.map((item) => ({ label: item.label, type: item.type, detail: item.detail })) };
  };

  const copyPath = async (entry: WorkspaceEntry) => {
    try {
      await copySelectionText(`/workspace/${entry.path}`);
      setNotice(`Copied /workspace/${entry.path}.`);
    } catch (copyError) {
      void logCaughtDiagnostic("interface.code_editor.copy_path_failed", "A workspace path could not be copied.", copyError, "code_editor");
      setError(copyError instanceof Error ? copyError.message : "Could not copy the file path.");
    }
  };

  const downloadUnsupported = async (entry: WorkspaceEntry) => {
    try {
      const file = await api.downloadWorkspaceFile(engagementId, entry.path);
      const url = URL.createObjectURL(file);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = entry.name;
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1_000);
      setUnsupportedFile(undefined);
    } catch (error) {
      void logCaughtDiagnostic("interface.code_editor.download", "A workspace file could not be downloaded.", error, "code_editor");
      setUnsupportedFile(undefined);
      setError(error instanceof Error ? error.message : "Could not download the file.");
    }
  };

  const copyContents = async (entry: WorkspaceEntry) => {
    try {
      const decoded = await decodeWorkspaceFile(await api.downloadWorkspaceFile(engagementId, entry.path));
      await copySelectionText(decoded.content);
      setNotice(`Copied the contents of ${entry.name}.`);
    } catch (copyError) {
      void logCaughtDiagnostic("interface.code_editor.copy_contents_failed", "Workspace file contents could not be copied.", copyError, "code_editor");
      setError(copyError instanceof Error ? copyError.message : "Could not copy file contents.");
    }
  };

  const renameEntry = async (entry: WorkspaceEntry, newName: string) => {
    const affected = buffers.filter((candidate) => candidate.existing && (candidate.filePath === entry.path || candidate.filePath.startsWith(`${entry.path}/`)));
    if (affected.some((candidate) => candidate.content !== candidate.savedContent) && !await confirm({
      title: "Rename with unsaved changes?",
      message: "Open drafts will keep their unsaved changes and move to the renamed workspace path.",
      confirmLabel: "Rename",
    })) return;
    try {
      const result = await api.renameWorkspaceEntry(engagementId, entry.path, newName);
      updateBuffers((current) => current.map((candidate) => {
        if (!candidate.existing || (candidate.filePath !== entry.path && !candidate.filePath.startsWith(`${entry.path}/`))) return candidate;
        return { ...candidate, filePath: `${result.path}${candidate.filePath.slice(entry.path.length)}` };
      }));
      setNotice(`Renamed ${entry.name} to ${newName}.`);
      setSourceControlRevision((revision) => revision + 1);
      forget(entry.path, result.path);
      await tree.load(parentPath(result.path));
    } catch (renameError) {
      void logCaughtDiagnostic("interface.code_editor.rename_failed", "A workspace entry could not be renamed.", renameError, "code_editor");
      setError(renameError instanceof Error ? renameError.message : "Could not rename the workspace entry.");
    }
  };

  const deleteEntry = async (entry: WorkspaceEntry) => {
    const open = buffers.filter((candidate) => candidate.existing && (candidate.filePath === entry.path || candidate.filePath.startsWith(`${entry.path}/`)));
    const approved = await confirm({
      title: `Delete ${entry.name}?`,
      message: open.some((candidate) => candidate.content !== candidate.savedContent) ? "This deletes the file and discards unsaved editor changes. This cannot be undone." : entry.kind === "directory" ? "Only an empty folder can be deleted. This cannot be undone." : "This deletes the scratch workspace file. This cannot be undone.",
      confirmLabel: "Delete",
      tone: "danger",
    });
    if (!approved) return;
    try {
      await api.deleteWorkspaceEntry(engagementId, entry.path);
      for (const candidate of open) closeBuffer(candidate.id);
      setNotice(`Deleted ${entry.name}.`);
      setSourceControlRevision((revision) => revision + 1);
      forget(entry.path);
      await tree.load(parentPath(entry.path));
    } catch (deleteError) {
      void logCaughtDiagnostic("interface.code_editor.delete_failed", "A workspace entry could not be deleted.", deleteError, "code_editor");
      setError(deleteError instanceof Error ? deleteError.message : "Could not delete the workspace entry.");
    }
  };

  const closeEditorTab = (candidate: WorkbenchEditorBuffer) => {
    if (!candidate.existing || candidate.content !== candidate.savedContent) setCloseTargetId(candidate.id);
    else closeBuffer(candidate.id);
  };

  const openWorkspaceMatch = (match: WorkspaceSearchMatch) => {
    setWorkspaceSearchMode(undefined);
    setSidebarMode("files");
    if (match.kind === "directory") { revealFolder(match.path); return; }
    void openFile({ path: match.path, name: match.path.split("/").at(-1) ?? match.path, kind: "file", size: -1, modifiedAt: "" }, false, match.line, match.column);
  };

  const compareWithDisk = async () => {
    if (!buffer || comparing) return;
    comparisonRequest.current?.abort();
    const controller = new AbortController();
    comparisonRequest.current = controller;
    const { signal } = controller;
    setComparing(true);
    setError(undefined);
    try {
      const disk = await decodeWorkspaceFile(await readWhenProjectReady(api.projectRuntime, () => api.downloadWorkspaceFile(engagementId, buffer.filePath, signal), signal));
      if (signal.aborted) return;
      const draft = buffersRef.current.find((candidate) => candidate.id === buffer.id);
      if (draft?.filePath === buffer.filePath) setComparison({ path: buffer.filePath, disk: disk.content, draft: draft.content });
    } catch (error) {
      if (signal.aborted) return;
      void logCaughtDiagnostic("interface.code_editor.compare", "The workspace file could not be compared.", error, "code_editor");
      setError(error instanceof Error ? error.message : "Could not compare the workspace version.");
      if (error instanceof ApiError && error.status === 404) setWorkspaceConflicts((current) => ({ ...current, [buffer.id]: "deleted" }));
    } finally {
      if (comparisonRequest.current === controller) setComparing(false);
    }
  };

  const openedPathRef = useRef<string | undefined>(undefined);
  const openFileRef = useRef(openFile);
  openFileRef.current = openFile;
  useEffect(() => {
    const request = `${initialOpenPath}:${initialOpenLine ?? ""}:${initialOpenRequest ?? ""}`;
    if (!active || !initialOpenPath || openedPathRef.current === request) return;
    openedPathRef.current = request;
    void openFileRef.current({
      path: initialOpenPath,
      name: initialOpenPath.split("/").at(-1) ?? initialOpenPath,
      kind: "file",
      size: 0,
      modifiedAt: new Date().toISOString(),
    }, false, initialOpenLine);
  }, [active, initialOpenPath, initialOpenLine, initialOpenRequest]);

  const executionLanguage = (path: string): ExecutionLanguage | undefined => {
    const extension = path.split(".").at(-1)?.toLowerCase();
    if (extension === "py") return "python";
    if (["sh", "bash", "zsh"].includes(extension ?? "")) return extension === "sh" ? "sh" : "bash";
    return undefined;
  };

  const runDraft = () => {
    if (!buffer || unrestored || !onRun) return;
    const language = executionLanguage(buffer.filePath);
    if (!language) {
      setError("Reviewed execution currently supports Python and shell files. Use Terminal for this language.");
      return;
    }
    onRun({
      source: buffer.content,
      language,
      declaredLanguage: language,
      origin: {
        kind: "selection",
        sourceKind: buffer.existing ? "workspace_file" : "editor_draft",
        sourceId: sha256Hex(buffer.filePath),
        sourceLabel: buffer.filePath.slice(-500),
        sourceSha256: sha256Hex(buffer.content),
      },
    });
  };

  const preserveBufferEvidence = async (target: WorkbenchEditorBuffer) => {
    const cached = preservedEvidence[target.id];
    if (cached && cached.sha256 === target.expectedSha256) return cached.evidenceId;
    const evidence = await api.promoteWorkspaceFile(engagementId, target.filePath, target.filePath.split("/").at(-1));
    setPreservedEvidence((current) => ({ ...current, [target.id]: { evidenceId: evidence.id, sha256: target.expectedSha256 ?? evidence.sha256 ?? "" } }));
    return evidence.id;
  };

  const preserveAsEvidence = async () => {
    if (!buffer?.existing || dirty || preserving || !buffer.expectedSha256) return;
    const approved = await confirm({
      title: `Preserve ${buffer.filePath.split("/").at(-1)} as Evidence?`,
      message: "Nebula will store the exact saved bytes and SHA-256 as immutable project Evidence. Future edits remain separate.",
      confirmLabel: "Preserve as Evidence",
    });
    if (!approved) return;
    setPreserving(true);
    setError(undefined);
    try {
      const evidenceId = await preserveBufferEvidence(buffer);
      setNotice(`Preserved ${buffer.filePath} as Evidence ${evidenceId}.`);
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.code_editor.preserve", "The editor file could not be preserved as Evidence.", caughtError, "code_editor");
      setError(caughtError instanceof Error ? caughtError.message : "Could not preserve this file as Evidence.");
    } finally {
      setPreserving(false);
    }
  };

  const draftCandidateFinding = async () => {
    if (!buffer?.existing || unrestored || dirty || preserving || !buffer.expectedSha256 || !onCreateFindingDraft) return;
    const cached = preservedEvidence[buffer.id]?.sha256 === buffer.expectedSha256;
    const approved = await confirm({
      title: "Draft an evidence-backed candidate finding?",
      message: cached
        ? "Nebula will reuse the immutable evidence already preserved for these exact source bytes, then open the existing Findings workflow. Nothing is validated or confirmed automatically."
        : "Nebula will preserve these exact saved bytes as immutable Evidence, then open the existing Findings workflow. Nothing is validated or confirmed automatically.",
      confirmLabel: "Continue to Findings",
    });
    if (!approved) return;
    setPreserving(true);
    setError(undefined);
    try {
      const target = buffer;
      const evidenceId = await preserveBufferEvidence(target);
      const filename = target.filePath.split("/").at(-1) ?? target.filePath;
      onCreateFindingDraft({
        engagementId,
        title: `${filename}:${cursor.line} security observation`,
        description: `Source: /workspace/${target.filePath}:${cursor.line}\nSource SHA-256: ${target.expectedSha256}\nEvidence record: ${evidenceId}\n\nDescribe the observed behavior, reachability, impact, and validation status.`,
        evidenceId,
      });
    } catch (caughtError) {
      void logCaughtDiagnostic("interface.code_editor.finding_handoff", "The editor could not prepare an evidence-backed finding draft.", caughtError, "code_editor");
      setError(caughtError instanceof Error ? caughtError.message : "Could not prepare the candidate finding draft.");
    } finally {
      setPreserving(false);
    }
  };

  useEffect(() => {
    if (!active) return;
    const runEditorCommand = (command: string): boolean => {
      if (command === "commandPalette") openPalette?.();
      else if (command === "save" && buffer) void save(false, buffer);
      else if (command === "quickOpen") setWorkspaceSearchMode("files");
      else if (command === "manageFiles" && onManageFiles) onManageFiles();
      else if (command === "workspaceSearch") setWorkspaceSearchMode("text");
      else if (command === "find" && buffer) setFindRequest((request) => request + 1);
      else if (command === "gotoLine" && buffer) setGotoLineRequest((request) => request + 1);
      else if (command === "problems" && buffer?.filePath.endsWith(".py")) setProblemsRequest((request) => request + 1);
      else if (command === "format" && buffer?.filePath.endsWith(".py")) setFormatRequest((request) => request + 1);
      else if (command === "rename" && buffer?.filePath.endsWith(".py")) setRenameRequest((request) => request + 1);
      else if (command === "definition" && buffer?.filePath.endsWith(".py")) setDefinitionRequest((request) => request + 1);
      else if (command === "references" && buffer?.filePath.endsWith(".py")) setReferencesRequest((request) => request + 1);
      else if (command === "tasks" && onRun) setTasksOpen(true);
      else if (command === "debug" && buffer?.filePath.endsWith(".py")) setDebuggerOpen(true);
      else if (command === "closeEditor" && buffer) void closeEditorTab(buffer);
      else if (command === "nextEditor" && buffers.length > 1) {
        const current = buffers.findIndex((candidate) => candidate.id === buffer?.id);
        activateBuffer(buffers[(current + 1) % buffers.length].id);
      } else if (command === "splitEditor" && buffers.length > 1) {
        if (secondaryBuffer) closeSplit();
        else splitEditor();
      } else if (command === "settings") setPreferencesOpen(true);
      else if (command === "environment") setEnvironmentOpen(true);
      else if (command === "finding" && buffer?.existing && !dirty) void draftCandidateFinding();
      else return false;
      return true;
    };
    const shortcut = (event: globalThis.KeyboardEvent) => {
      if (event.defaultPrevented || event.composedPath().some((node) => node instanceof HTMLElement && node.getAttribute("role") === "dialog")) return;
      const command = (Object.entries(preferences.keybindings) as Array<[string, string]>).find(([, binding]) => eventMatchesShortcut(event, binding))?.[0];
      if (command && runEditorCommand(command)) {
        event.preventDefault();
      }
    };
    const paletteCommand = (event: Event) => runEditorCommand((event as CustomEvent<string>).detail);
    document.addEventListener("keydown", shortcut);
    document.addEventListener("nebula-editor-command", paletteCommand);
    return () => {
      document.removeEventListener("keydown", shortcut);
      document.removeEventListener("nebula-editor-command", paletteCommand);
    };
  }, [active, buffer, buffers, closeSplit, onManageFiles, onRun, openPalette, preferences.keybindings, save, secondaryBuffer, splitEditor]);

  const storeViewport = (candidate: WorkbenchEditorBuffer, value: EditorViewport) => {
    viewport.current.set(candidate.id, value);
    // The jump was made. Reopening this tab returns to where the operator left it.
    setNavigation((current) => current?.path === candidate.filePath ? undefined : current);
  };
  const editorPane = (candidate: WorkbenchEditorBuffer, pane: "primary" | "secondary") => <div className={`code-editor-pane${candidate.id === buffer?.id ? " active" : ""}`} key={`${pane}:${candidate.id}`}>
    {secondaryBuffer && <header><button className="code-editor-pane-focus" type="button" aria-label={`Focus ${candidate.filePath} editor`} aria-pressed={candidate.id === buffer?.id} onClick={() => focusPane(candidate.id)}><span>{candidate.filePath}</span></button>{pane === "secondary" && <button className="icon-button subtle" type="button" aria-label="Close split editor" onClick={closeSplit}><X size={14} /></button>}</header>}
    {candidate.restoreFromCore ? <EditorRestorePane filePath={candidate.filePath} problem={restoreProblems[candidate.id]} onRetry={() => retryRestore(candidate.id)} /> : isMarkdownPath(candidate.filePath) && previewBufferIds.has(candidate.id) ? <EditorMarkdownPreview content={candidate.content} filePath={candidate.filePath} /> : <CodeMirrorSurface active={active && sidebarMode === "files" && (!sidebarSize.compact || !mobileFilesOpen)} ariaLabel={secondaryBuffer ? `${pane === "primary" ? "Primary" : "Secondary"} code editor: ${candidate.filePath}` : "Code editor"} filePath={candidate.filePath} fontSize={preferences.fontSize} tabSize={preferences.tabSize} wordWrap={sidebarSize.compact ? preferences.compactWordWrap : preferences.wordWrap} initialViewport={viewport.current.get(candidate.id)} onStoreViewport={(value) => storeViewport(candidate, value)} saveKey={codeMirrorKey(preferences.keybindings.save)} value={candidate.content} changeMarks={changeMarks?.[candidate.filePath]} breakpointLines={breakpoints[candidate.filePath] ?? []} onToggleBreakpoint={(line) => toggleBreakpoint(candidate.filePath, line)} definitionRequest={candidate.id === buffer?.id ? definitionRequest : 0} findRequest={candidate.id === buffer?.id ? findRequest : 0} gotoLineRequest={candidate.id === buffer?.id ? gotoLineRequest : 0} bracketPairColors={preferences.bracketPairColors} indentGuides={preferences.indentGuides} minimap={preferences.minimap && !sidebarSize.compact} stickyScroll={preferences.stickyScroll && !sidebarSize.compact} problemsRequest={candidate.id === buffer?.id ? problemsRequest : 0} formatRequest={candidate.id === buffer?.id ? formatRequest : 0} referencesRequest={candidate.id === buffer?.id ? referencesRequest : 0} renameRequest={candidate.id === buffer?.id ? renameRequest : 0} reveal={navigation?.path === candidate.filePath ? navigation : undefined} onFocus={() => focusPane(candidate.id)} onChange={(content) => updateBufferById(candidate.id, { content })} onSelectionChange={(text, from, to) => { if (candidate.id === buffer?.id) setSelection(text ? { text, from, to } : undefined); }} completionSource={candidate.filePath.endsWith(".py") ? undefined : completionSource} languageServer={candidate.filePath.endsWith(".py") ? { apiBaseUrl: api.baseUrl ?? "/api/v1", engagementId, token: api.getToken?.(), onState: setLanguageServerState } : undefined} onCursorChange={(line, column) => { if (candidate.id === buffer?.id) setCursor({ line, column }); }} onSave={() => void save(false, candidate)} />}
  </div>;

  const showEditor = () => { setSidebarMode("files"); setMobileFilesOpen(false); };
  const showFiles = () => { setSidebarMode("files"); setSidebarVisible(true); setMobileFilesOpen(true); setEditorToolsOpen(false); };
  const showChanges = () => { setSidebarMode("source-control"); setMobileFilesOpen(false); };
  const fileLabel = (candidate: WorkbenchEditorBuffer) => {
    const parts = candidate.filePath.split("/");
    for (let length = 1; length <= parts.length; length++) {
      const label = parts.slice(-length).join("/");
      if (!buffers.some((other) => other.id !== candidate.id && other.filePath.split("/").slice(-length).join("/") === label)) return label || "Untitled";
    }
    return candidate.filePath || "Untitled";
  };
  const activeLabel = buffer?.filePath.split("/").at(-1) || "Untitled";
  const changes = sidebarMode === "source-control";
  const mobileView = changes ? "changes" : mobileFilesOpen || !buffer ? "files" : "editor";
  const refreshFiles = () => { void tree.refresh(); void reconcileOpenFiles(); sourceControl.refresh(); };

  return <div ref={sidebarSize.panelRef} style={sidebarSize.style} data-mobile-view={mobileView} className={`code-editor-panel${buffer ? " has-buffer" : ""}${changes ? " showing-changes" : ""}${sidebarVisible ? "" : " sidebar-hidden"}${keyboardOpen ? " software-keyboard-open" : ""}${sidebarSize.compact ? " editor-compact" : ""}`}>
    <header className="code-workspace-header">
      <div className="code-workspace-title"><Braces size={17} /><strong>Code workspace</strong>{engagementName && <span title={engagementName}>{engagementName}</span>}</div>
      <button className="button quiet code-workspace-search" type="button" aria-label="Search editor files and folders" onClick={() => setWorkspaceSearchMode("files")}><Search size={16} /><span>Go to file or search workspace</span>{shortcutHint(preferences.keybindings.quickOpen) && <kbd>{shortcutHint(preferences.keybindings.quickOpen)}</kbd>}</button>
      <div className="code-workspace-actions">
        {onOpenTerminal && <button className="button quiet" type="button" onClick={onOpenTerminal}><SquareTerminal size={16} /> Terminal</button>}
        <IconAction icon={PanelLeft} label={sidebarVisible ? "Hide file explorer" : "Show file explorer"} aria-pressed={sidebarVisible} onClick={() => { if (changes) showFiles(); else setSidebarVisible((value) => !value); }} />
        <IconAction icon={Columns2} label={secondaryBuffer ? "Close split" : "Split editor"} disabled={buffers.length < 2} onClick={() => secondaryBuffer ? closeSplit() : splitEditor()} />
        {buffer && onRun && <button className="button secondary" type="button" disabled={unrestored || !executionLanguage(buffer.filePath)} onClick={runDraft}><Play size={15} /> Review &amp; run</button>}
      </div>
    </header>
    <aside className="code-editor-sidebar" aria-label="Editor files" hidden={changes}>
      <header className="code-workspace-phone-files"><strong>Files</strong><IconAction icon={Plus} label="New editor draft" onClick={createFile} /></header>
      <div className="code-editor-sidebar-tabs" role="tablist" aria-label="Editor sidebar">
        <button type="button" role="tab" aria-selected={!changes} onClick={showFiles}><Folder size={15} /> Files</button>
        <button type="button" role="tab" aria-selected={changes} aria-label="Changes" onClick={showChanges}><GitBranch size={15} /> Changes {sourceControl.status?.files.length ? <span className="code-workspace-count">{sourceControl.status.files.length}</span> : null}</button>
      </div>
      <button className="button quiet code-phone-search" type="button" onClick={() => setWorkspaceSearchMode("files")}><Search size={16} /> Search files and contents</button>
      <WorkspaceExplorer tree={tree} browse={browse} fileMarks={fileMarks} gitMarks={gitMarks} onFile={(entry) => void openFile(entry)} onNew={createFile} onMenu={showEntryMenu} onRefresh={refreshFiles} onManage={onManageFiles ? () => onManageFiles() : undefined} />
      {(opening || syncing) && <p className="workspace-tree-status" role="status">{opening ? "Opening file…" : "Checking open files…" }</p>}
      {error && (mobileFilesOpen || !buffer) && <DiagnosticErrorNotice error={error} fallback="Could not open the file." compact />}
    </aside>
    <div hidden={changes || !sidebarVisible} className="code-editor-sidebar-resize" role="separator" aria-label="Resize editor sidebar" aria-orientation="vertical" aria-valuemin={200} aria-valuemax={sidebarSize.maxWidth} aria-valuenow={sidebarSize.width} aria-valuetext={`${sidebarSize.width} pixels`} tabIndex={0} title="Drag to resize sidebar. Arrow keys adjust; double-click resets." onPointerDown={sidebarSize.onPointerDown} onPointerMove={sidebarSize.onPointerMove} onPointerUp={sidebarSize.onPointerUp} onPointerCancel={sidebarSize.onPointerUp} onLostPointerCapture={sidebarSize.onLostPointerCapture} onDoubleClick={() => sidebarSize.resize(276)} onKeyDown={event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      sidebarSize.resize(event.key === "Home" ? 200 : event.key === "End" ? sidebarSize.maxWidth : sidebarSize.width + (event.key === "ArrowRight" ? 1 : -1) * (event.shiftKey ? 48 : 16));
    }}><GripVertical size={16} aria-hidden="true" /></div>
    <section className={`code-editor-main${buffer ? "" : " is-empty"}`} hidden={changes}>
      {buffer ? <>
        <div className="code-editor-tab-strip">
          <div className="code-editor-tabs" role="tablist" aria-label="Open editor files">
          {buffers.map((candidate) => {
            const tabDirty = !candidate.existing || candidate.content !== candidate.savedContent;
            const tabConflict = workspaceConflicts[candidate.id];
            const label = fileLabel(candidate);
            return <div className={`${candidate.id === buffer.id ? "active" : ""}${tabDirty ? " dirty" : ""}`.trim() || undefined} role="presentation" key={candidate.id} onAuxClick={(event) => { if (event.button === 1) { event.preventDefault(); void closeEditorTab(candidate); } }}>
              <button type="button" role="tab" aria-selected={candidate.id === buffer.id} title={tabConflict ? `${candidate.filePath} · external ${tabConflict === "deleted" ? "deletion" : "change"} detected` : `${candidate.filePath} · middle-click to close`} onClick={() => activateBuffer(candidate.id)} onKeyDown={(event) => { if (event.key === "Delete") { event.preventDefault(); closeEditorTab(candidate); } }}><FileGlyphIcon path={candidate.filePath} size={13} /><span>{label}</span>{tabConflict ? <ShieldAlert size={12} aria-label="External workspace conflict" /> : tabDirty && <i aria-label="Unsaved changes" />}</button>
            </div>;
          })}
          </div>
          <div className="code-editor-tab-actions">
            <IconAction icon={X} label={`Close ${fileLabel(buffer)}`} onClick={() => closeEditorTab(buffer)} />
            <IconAction icon={FilePlus2} label="New editor file" onClick={createFile} />
            <IconAction icon={MoreHorizontal} label="All open tabs" onClick={() => setTabsOpen(true)} />
          </div>
        </div>
        <header className="code-editor-toolbar">
          <div className="code-phone-editor-title"><IconAction icon={ArrowLeft} label="Show editor files" onClick={showFiles} /><strong title={activeLabel}>{activeLabel}</strong></div>
          <div className="code-editor-file-row">
            {buffer.existing ? <WorkspaceBreadcrumbs path={parentPath(buffer.filePath)} currentFile={activeLabel} label="Active file path" onFolder={revealFolder} /> : <label><span className="sr-only">File path</span><span aria-hidden="true">/workspace/</span><input aria-label="File path" value={buffer.filePath} disabled={saving} spellCheck={false} onChange={(event) => updateBuffer({ filePath: event.target.value })} /></label>}
          </div>
          <div className="code-editor-actions">
            <span className={`code-editor-dirty${dirty || conflict ? " dirty" : ""}`} role="status">{saving ? "Saving…" : unrestored ? "Not loaded" : conflict ? "Disk conflict" : dirty ? "Unsaved draft" : <><Check size={13} /> Saved to workspace</>}</span>
            {isMarkdownPath(buffer.filePath) && <div className="code-editor-markdown-actions" role="group" aria-label="Markdown view">
              <IconAction icon={PencilLine} label="Edit Markdown" aria-pressed={!previewBufferIds.has(buffer.id)} onClick={() => setPreviewBufferIds((current) => { const next = new Set(current); next.delete(buffer.id); return next; })} />
              <IconAction icon={Eye} label="Preview Markdown" aria-pressed={previewBufferIds.has(buffer.id)} onClick={() => setPreviewBufferIds((current) => new Set(current).add(buffer.id))} />
            </div>}
            <IconAction icon={MoreHorizontal} label="More editor actions" aria-expanded={editorToolsOpen} aria-controls={editorToolsOpen ? `${id}-tools` : undefined} onClick={() => setEditorToolsOpen((open) => !open)} className="code-editor-tools-trigger" />
            <button className="button primary code-editor-save" type="button" disabled={saving || Boolean(conflict) || !dirty || !validWorkspacePath(buffer.filePath.trim())} onClick={() => void save()}>{saving ? "Saving…" : failedSave === buffer.id ? "Retry save" : "Save"}</button>
          </div>
          {editorToolsOpen && <div id={`${id}-tools`} className="code-editor-secondary-actions open" role="group" aria-label="Editor actions"
            onKeyDown={(event) => { if (event.key === "Escape") { setEditorToolsOpen(false); sidebarSize.panelRef.current?.querySelector<HTMLButtonElement>(".code-editor-tools-trigger")?.focus(); } }}
            onClick={(event) => { if (event.target instanceof Element && event.target.closest("button")) setEditorToolsOpen(false); }}>
            <button className="button quiet" type="button" onClick={() => setFindRequest((request) => request + 1)}><Search size={16} /> Find in file {shortcutHint(preferences.keybindings.find) && <kbd>{shortcutHint(preferences.keybindings.find)}</kbd>}</button>
            <button className="button quiet" type="button" onClick={() => setGotoLineRequest((request) => request + 1)}><ListChecks size={16} /> Go to line {shortcutHint(preferences.keybindings.gotoLine) && <kbd>{shortcutHint(preferences.keybindings.gotoLine)}</kbd>}</button>
            <button className="button quiet" type="button" onClick={() => setWorkspaceSearchMode("files")}><Search size={16} /> Quick open</button>
            <button className="button quiet" type="button" onClick={() => setWorkspaceSearchMode("text")}><TextSearch size={16} /> Search workspace contents</button>
            <button className="button quiet" type="button" disabled={buffers.length < 2} onClick={secondaryBuffer ? closeSplit : splitEditor}><Columns2 size={16} /> {secondaryBuffer ? "Unsplit" : "Split"}</button>
            <button className="button quiet" type="button" onClick={() => setPreferencesOpen(true)}><Settings2 size={16} /> Editor settings</button>
            <button className="button quiet" type="button" onClick={() => setEnvironmentOpen(true)}><FolderSync size={16} /> Environment</button>
            {onRun && <button className="button quiet" type="button" onClick={() => setTasksOpen(true)}><ListTodo size={16} /> Project tasks and tests</button>}
            {buffer.filePath.endsWith(".py") && <>
              <button className="button quiet" type="button" onClick={() => setDefinitionRequest((request) => request + 1)}>Go to definition</button>
              <button className="button quiet" type="button" onClick={() => setReferencesRequest((request) => request + 1)}>Find references</button>
              <button className="button quiet" type="button" onClick={() => setProblemsRequest((request) => request + 1)}>Problems</button>
              <button className="button quiet" type="button" onClick={() => setFormatRequest((request) => request + 1)}><Paintbrush size={16} /> Format document</button>
              <button className="button quiet" type="button" onClick={() => setRenameRequest((request) => request + 1)}><PencilLine size={16} /> Rename symbol</button>
              <button className="button quiet" type="button" onClick={() => setDebuggerOpen(true)}><Bug size={16} /> Debug saved Python</button>
            </>}
            <button className="button quiet" type="button" disabled={unrestored || !suggestionRuntimes.length} onClick={openSuggestion}><Sparkles size={16} /> Suggest</button>
            {onUseWithAssistant && <button className="button quiet" type="button" disabled={unrestored} onClick={() => onUseWithAssistant({ text: buffer.content, sourceKind: "workspace_file", sourceId: buffer.filePath, sourceLabel: buffer.filePath, truncated: false })}><MessageSquareText size={16} /> Ask Nebula</button>}
            {onCreateFindingDraft && <button className="button quiet" type="button" disabled={!buffer.existing || unrestored || dirty || preserving} onClick={() => void draftCandidateFinding()}><Bug size={16} /> Candidate finding</button>}
            <button className="button quiet" type="button" disabled={!buffer.existing || unrestored || dirty || preserving} onClick={() => void preserveAsEvidence()}><FileCheck2 size={16} /> Preserve as Evidence</button>
            <label className="code-editor-completion-toggle"><input type="checkbox" checked={localCompletionEnabled} onChange={(event) => setLocalCompletionEnabled(event.target.checked)} /> Local completions</label>
          </div>}
        </header>
        {error && <DiagnosticErrorNotice error={error} fallback="The editor operation failed." compact />}{validationError && <InlineValidationNotice message={validationError} />}{notice && <p className="workspace-notice" role="status">{notice}</p>}
        {conflict && <div className="code-editor-conflict" role="alert"><ShieldAlert size={17} /><span><strong>{conflict === "deleted" ? "Workspace file was deleted" : "Newer workspace version detected"}</strong><small>{conflict === "deleted" ? "Your unsaved draft is still open. Save it under a new name." : "Your draft is still open. Compare the versions before choosing what to keep."}</small></span>
          {conflict === "deleted" ? <button className="button quiet" type="button" onClick={keepDeletedDraft}><FilePlus2 size={15} /> Save as new</button> : <div className="code-conflict-actions">
            <button className="button quiet" type="button" onClick={() => void reloadConflict()}><RotateCcw size={15} /> Reload saved version</button>
            <button className="button quiet" type="button" onClick={() => void forceOverwrite()}>Force overwrite</button>
            <button className="button primary" type="button" disabled={comparing} onClick={() => void compareWithDisk()}>{comparing ? "Comparing…" : "Compare versions"}</button>
          </div>}
        </div>}
        <div className={`code-editor-surfaces${secondaryBuffer ? " split" : ""}`}>{primaryBuffer && editorPane(primaryBuffer, "primary")}{secondaryBuffer && editorPane(secondaryBuffer, "secondary")}</div>
        <footer className="code-workspace-status"><span className="code-workspace-branch">{sourceControl.status?.branch && <><GitBranch size={14} /> {sourceControl.status.branch}</>}</span>
          <span className="code-workspace-recovery">{buffers.length} open · {buffers.filter((candidate) => !candidate.existing || candidate.content !== candidate.savedContent).length} unsaved · {persistenceState === "ready" ? "recovery on" : persistenceState}</span>
          <button type="button" title={["Go to line", shortcutHint(preferences.keybindings.gotoLine)].filter(Boolean).join(" · ")} onClick={() => setGotoLineRequest((request) => request + 1)}>Ln {cursor.line}, Col {cursor.column}</button>
          <button type="button" className="code-workspace-encoding" title="Indentation and encoding" onClick={() => setPreferencesOpen(true)}>UTF-8 · spaces: {preferences.tabSize}</button>
          <button type="button" title="Open editor settings" onClick={() => setPreferencesOpen(true)}>{languageLabelForPath(buffer.filePath)}{buffer.filePath.endsWith(".py") ? ` · ${languageServerState}` : ""}</button>
        </footer>
        <div className="code-phone-editor-actions">
          <button className="button quiet" type="button" onClick={() => setFindRequest((request) => request + 1)}><Search size={16} /> Find</button>
          <button className="button quiet" type="button" onClick={() => setTabsOpen(true)}>Open tabs ({buffers.length})</button>
          {onRun && <button className="button secondary" type="button" disabled={unrestored || !executionLanguage(buffer.filePath)} onClick={runDraft}><Play size={15} /> Review &amp; run</button>}
        </div>
      </> : <><StandardEmptyState icon={<Braces size={25} />} title="Open a file to start editing" explanation="Browse the workspace or search to jump to a file." primaryAction={<><button className="button primary" type="button" onClick={() => void createFile()}><FilePlus2 size={15} /> New file</button>{onRun && <button className="button secondary" type="button" onClick={() => setTasksOpen(true)}><ListTodo size={15} /> Project tasks</button>}</>} />{error && <DiagnosticErrorNotice error={error} fallback="The editor operation failed." compact />}</>}
      {persistenceState === "failed" && <div className="code-editor-persistence-error" role="alert"><ShieldAlert size={15} /><span><strong>Hot-exit recovery is unavailable</strong><small>Save workspace files before closing this browser. {persistenceError}</small></span><button className="button quiet" type="button" onClick={retryPersistence}>Retry</button></div>}
    </section>
    <EditorSourceControl active={active && changes} api={api} engagementId={engagementId} control={sourceControl} onOpenTerminal={onOpenTerminal} onOpenFile={(path, line) => { showEditor(); void openPath(path, line); }} />
    {changes && <div className="code-change-navigation"><button className="button quiet" type="button" onClick={showFiles}><Folder size={15} /> Files</button><button className="button quiet" type="button" onClick={showEditor}><ArrowLeft size={15} /> Back to editor</button></div>}
    <nav className="code-phone-navigation" aria-label="Code workspace views">
      <button className="button quiet" type="button" aria-current={mobileView === "files" ? "page" : undefined} onClick={showFiles}><Folder size={17} /> Files</button>
      <button className="button quiet" type="button" aria-current={mobileView === "editor" ? "page" : undefined} disabled={!buffer} onClick={showEditor}><Braces size={17} /> Editor</button>
      <button className="button quiet" type="button" aria-current={mobileView === "changes" ? "page" : undefined} onClick={showChanges}><GitBranch size={17} /> Changes</button>
    </nav>
    {tabsOpen && <ModalSurface className="code-tab-picker" labelledBy={`${id}-tabs`} onClose={() => setTabsOpen(false)}>
      <header><h2 id={`${id}-tabs`}>Open tabs</h2><IconAction icon={X} label="Close open tabs" onClick={() => setTabsOpen(false)} /></header>
      <div><button type="button" className="button quiet" onClick={() => { createFile(); setTabsOpen(false); }}><Plus size={16} /> New file</button>{buffers.map((candidate) => <div className="code-tab-picker-row" key={candidate.id}>
        <button className="button quiet" type="button" aria-current={candidate.id === buffer?.id ? "true" : undefined} onClick={() => { activateBuffer(candidate.id); setTabsOpen(false); showEditor(); }}><FileGlyphIcon path={candidate.filePath} size={16} /><span><strong>{fileLabel(candidate)}</strong><small>{parentPath(candidate.filePath) || "Workspace"}</small></span>{(!candidate.existing || candidate.content !== candidate.savedContent) && <small>Unsaved</small>}</button>
        <IconAction icon={X} label={`Close ${fileLabel(candidate)}`} onClick={() => { setTabsOpen(false); closeEditorTab(candidate); }} />
      </div>)}</div>
    </ModalSurface>}
    {comparison && <WorkspaceConflictDiff {...comparison} onClose={() => setComparison(undefined)} />}
    {closeTarget && <ModalSurface className="confirmation-dialog" labelledBy={`${id}-close`} onClose={() => setCloseTargetId(undefined)}>
      <header><div><h2 id={`${id}-close`}>Close {closeTarget.filePath.split("/").at(-1)}?</h2><p>This tab has an unsaved draft.</p></div><IconAction icon={X} label="Cancel closing tab" onClick={() => setCloseTargetId(undefined)} /></header>
      <footer><button type="button" className="button quiet" onClick={() => setCloseTargetId(undefined)}>Cancel</button><button type="button" className="button danger" onClick={() => { closeBuffer(closeTarget.id); setCloseTargetId(undefined); }}>Discard and close</button><button type="button" className="button primary" disabled={saving || Boolean(workspaceConflicts[closeTarget.id])} onClick={() => { setCloseTargetId(undefined); void save(false, closeTarget, true); }}>Save and close</button></footer>
    </ModalSurface>}
    {unsupportedFile && <ModalSurface className="confirmation-dialog" labelledBy={`${id}-unsupported`} onClose={() => setUnsupportedFile(undefined)}>
      <header><div><h2 id={`${id}-unsupported`}>{unsupportedFile.name}</h2><p>This file is binary, uses an unsupported encoding, or exceeds the 1 MiB editor limit.</p></div><IconAction icon={X} label="Close file information" onClick={() => setUnsupportedFile(undefined)} /></header>
      <footer><button className="button quiet" type="button" onClick={() => void copyPath(unsupportedFile)}>Copy path</button><button className="button secondary" type="button" onClick={() => void downloadUnsupported(unsupportedFile)}><Download size={15} /> Download</button></footer>
    </ModalSurface>}
    {suggestionOpen && <AIWritingDialog api={api} engagementId={engagementId} providers={providers} harnesses={harnesses} purpose="code_suggestion" title="Suggest a code change" description="Generate an operator-reviewed suggestion for the active file. Nothing is saved until you review, apply, and save." sourceLabel={selection ? "Selected code" : buffer?.filePath ?? "Active file"} sourceText={selection?.text || buffer?.content || ""} initialInstruction="Suggest a focused improvement for this code." onClose={() => setSuggestionOpen(false)} onApply={applySuggestion} />}
    {workspaceSearchMode && <EditorWorkspaceSearch api={api} engagementId={engagementId} initialMode={workspaceSearchMode} initialQuery={initialWorkspaceSearch} recent={prefs.recent} fileShortcut={shortcutHint(preferences.keybindings.quickOpen)} contentShortcut={shortcutHint(preferences.keybindings.workspaceSearch)} onClose={() => setWorkspaceSearchMode(undefined)} onOpen={(match) => void openWorkspaceMatch(match)} />}
    {preferencesOpen && <EditorPreferencesDialog preferences={preferences} onApply={savePreferences} onClose={() => setPreferencesOpen(false)} />}
    {environmentOpen && <EditorEnvironmentDialog api={api} engagementId={engagementId} workspacePath={workspacePath} onOpenTerminal={onOpenTerminal} onClose={() => setEnvironmentOpen(false)} />}
    {tasksOpen && onRun && <EditorTasksDialog api={api} engagementId={engagementId} onClose={() => setTasksOpen(false)} onRun={onRun} />}
    {debuggerOpen && buffer?.filePath.endsWith(".py") && <EditorDebuggerPanel api={api} engagementId={engagementId} path={buffer.filePath} expectedSha256={buffer.expectedSha256} dirty={dirty} breakpoints={breakpoints} cursorLine={cursor.line} onToggleBreakpoint={(line) => toggleBreakpoint(buffer.filePath, line)} onReveal={(line, path) => { if (path === buffer.filePath) setNavigation({ path, line, column: 1, request: Date.now() }); else void openPath(path, line); }} onUseWithAssistant={onUseWithAssistant} onClose={() => setDebuggerOpen(false)} />}
    {entryMenu && <WorkspaceEntryContextMenu menu={entryMenu} onClose={() => setEntryMenu(undefined)} onCopyPath={copyPath} onCopyContents={copyContents} onRename={renameEntry} onDelete={deleteEntry} />}
  </div>;
}
import { copySelectionText } from "./selection/selectionActions";
