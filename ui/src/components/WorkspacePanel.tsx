import { IconAction } from "./IconAction";
import { useCallback, useEffect, useRef, useState, type DragEvent as ReactDragEvent } from "react";
import { Activity, AlertTriangle, ArrowLeft, Download, EllipsisVertical, File, FileCheck2, Folder, Link2, MessageSquareText, RefreshCw, Search, SquareTerminal, Trash2, Upload, X } from "lucide-react";
import { ApiError, type ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { WorkspaceEntry, WorkspacePreview, WorkspaceResetStatus, WorkspaceSearchMatch } from "../api/types";
import { ModalSurface, useConfirmation } from "./DialogSystem";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { WorkspaceEntryContextMenu, type WorkspaceEntryMenuState } from "./WorkspaceEntryContextMenu";
import { EditorWorkspaceSearch } from "./EditorWorkspaceSearch";
import { LoadingSurface } from "./SurfacePrimitives";
import { WorkspaceBreadcrumbs, WorkspaceExplorer, generatedEntry, parentPath, useWorkspaceBrowse, useWorkspaceTree, type WorkspacePosition } from "./WorkspaceExplorer";
import { WorkspacePreviewText } from "./WorkspacePreviewText";
import { FileGlyphIcon } from "./fileIcons";

interface WorkspacePanelProps {
  api: ApiClient;
  engagementId: string;
  engagementName: string;
  onUseWithAssistant?: (context: {
    text: string;
    sourceKind: "workspace_file";
    sourceId: string;
    sourceLabel: string;
    truncated: boolean;
  }) => void;
  onOpenTerminal?: () => void;
  onOpenActivity?: () => void;
  onBackToEditor?: () => void;
  onOpenInEditor?: (path: string) => void;
}

function sizeLabel(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MiB`;
}

export function WorkspacePanel({ api, engagementId, engagementName, onUseWithAssistant, onOpenTerminal, onOpenActivity, onBackToEditor, onOpenInEditor }: WorkspacePanelProps) {
  const confirm = useConfirmation();
  const browse = useWorkspaceBrowse(engagementId);
  const { prefs, navigate, forget } = browse;
  const path = prefs.directory;
  const tree = useWorkspaceTree(api, engagementId, true, browse);
  const folder = tree.folders[path];
  const entries = folder?.listing?.entries ?? [];
  const visibleEntries = entries.filter((entry) => prefs.showGenerated || !generatedEntry(entry) || entry.path === prefs.selected);
  const loading = !folder || folder.loading;
  const nextOffset = folder?.listing?.nextOffset;
  const total = folder?.listing?.total ?? 0;
  const selectedPath = prefs.selected;
  const selected = selectedPath ? entries.find((entry) => entry.path === selectedPath) ?? { path: selectedPath, name: selectedPath.split("/").at(-1) ?? selectedPath, kind: "file" as const, size: -1, modifiedAt: "" } : undefined;
  const previewPath = selected?.kind === "file" ? selected.path : undefined;
  const { line: matchLine, column: matchColumn } = prefs.match ?? {};
  const previewKey = `${previewPath}:${matchLine ?? ""}:${matchColumn ?? ""}`;
  const [previewState, setPreviewState] = useState<{ key: string; value?: WorkspacePreview; binary?: boolean; error?: string }>();
  const preview = previewState?.key === previewKey ? previewState?.value : undefined;
  const previewBinary = previewState?.key === previewKey && previewState?.binary;
  const previewError = previewState?.key === previewKey && previewState?.error;
  const previewPending = Boolean(previewPath && previewState?.key !== previewKey);
  const [previewAttempt, retryPreview] = useState(0);
  const [newName, setNewName] = useState<string>();
  const [showDetail, setShowDetail] = useState(Boolean(selectedPath));
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [resetName, setResetName] = useState("");
  const [resetStatus, setResetStatus] = useState<WorkspaceResetStatus>();
  const [resetStatusLoading, setResetStatusLoading] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [uploading, setUploading] = useState<{ name: string; path: string }>();
  const [entryMenu, setEntryMenu] = useState<WorkspaceEntryMenuState>();
  const [searchOpen, setSearchOpen] = useState(false);
  const uploadInputRef = useRef<HTMLInputElement>(null);
  const uploadAbortRef = useRef<AbortController | undefined>(undefined);

  useEffect(() => {
    if (!previewPath) return;
    const controller = new AbortController();
    const { signal } = controller;
    void readWhenProjectReady(api.projectRuntime, () => api.previewWorkspaceFile(engagementId, previewPath, signal, matchLine && matchColumn ? { line: matchLine, column: matchColumn } : undefined), signal).then((value) => {
      if (!signal.aborted) setPreviewState({ key: previewKey, value });
    }).catch((error: unknown) => {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 415) {
        setPreviewState({ key: previewKey, binary: true });
        return;
      }
      void logCaughtDiagnostic("interface.workspace_panel.preview", "A file preview could not be loaded.", error, "workspace_panel");
      setPreviewState({ key: previewKey, error: error instanceof Error ? error.message : "Could not preview the file." });
    });
    return () => controller.abort();
  }, [api, engagementId, matchColumn, matchLine, previewAttempt, previewKey, previewPath]);

  useEffect(() => () => uploadAbortRef.current?.abort(), []);

  const loadResetStatus = useCallback(async (signal?: AbortSignal) => {
    setResetStatusLoading(true);
    try {
      setResetStatus(await readWhenProjectReady(api.projectRuntime, () => api.workspaceResetStatus(engagementId, signal), signal));
    } catch (statusError) {
      if (signal?.aborted) return; // diagnostic-expected: the panel closed while its project started.
      void logCaughtDiagnostic("interface.workspace_panel.reset_status_failed", "Workspace reset readiness could not be checked.", statusError, "workspace_panel");
      if (!signal?.aborted) setError(statusError instanceof Error ? statusError.message : "Could not check whether the workspace can be reset.");
    } finally {
      if (!signal?.aborted) setResetStatusLoading(false);
    }
  }, [api, engagementId]);

  useEffect(() => {
    const controller = new AbortController();
    void loadResetStatus(controller.signal);
    return () => controller.abort();
  }, [loadResetStatus]);

  useEffect(() => {
    if (!resetStatus || resetStatus.canReset || resetStatus.reasonCode === "linked_workspace") return;
    const controller = new AbortController();
    const timer = window.setInterval(() => void loadResetStatus(controller.signal), 2_000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [loadResetStatus, resetStatus?.canReset]);

  const uploadFile = async (file: File, createOnly = false) => {
    if (uploading || !file.name) return;
    const destination = path ? `${path}/${file.name}` : file.name;
    const controller = new AbortController();
    uploadAbortRef.current = controller;
    setUploading({ name: file.name, path: destination });
    setError(undefined);
    setNotice(undefined);
    try {
      let result;
      try {
        result = await api.uploadWorkspaceFile(engagementId, destination, file, false, controller.signal);
      } catch (uploadError) {
        void logCaughtDiagnostic("interface.workspace_panel.caught_failure_02", "A handled interface operation failed.", uploadError, "workspace_panel");
        if (createOnly || !(uploadError instanceof ApiError) || uploadError.status !== 409 || controller.signal.aborted) throw uploadError;
        const approved = await confirm({
          title: `Replace ${file.name}?`,
          message: <span>A file already exists at <code>/workspace/{destination}</code>. Replace it atomically with the selected file?</span>,
          confirmLabel: "Replace file",
          tone: "danger",
        });
        if (!approved) {
          setNotice(`${file.name} was not uploaded.`);
          return;
        }
        result = await api.uploadWorkspaceFile(engagementId, destination, file, true, controller.signal);
      }
      setNotice(`${result.overwritten ? "Replaced" : "Uploaded"} ${result.path} · ${sizeLabel(result.size)} · SHA-256 ${result.sha256}.`);
      await tree.load(path);
      if (createOnly) { navigate(path, result.path, true); setShowDetail(true); }
      if (result.path === previewPath) { setPreviewState(undefined); retryPreview((attempt) => attempt + 1); }
    } catch (uploadError) {
      void logCaughtDiagnostic("interface.workspace_panel.caught_failure_03", "A handled interface operation failed.", uploadError, "workspace_panel");
      if (controller.signal.aborted || (uploadError instanceof DOMException && uploadError.name === "AbortError")) {
        setNotice(`Upload of ${file.name} was cancelled.`);
      } else {
        setError(uploadError instanceof Error ? uploadError.message : "Could not upload the file.");
      }
    } finally {
      if (uploadAbortRef.current === controller) uploadAbortRef.current = undefined;
      setUploading(undefined);
      if (uploadInputRef.current) uploadInputRef.current.value = "";
    }
  };

  const dropFile = (event: ReactDragEvent<HTMLElement>) => {
    event.preventDefault();
    setDragActive(false);
    const file = event.dataTransfer.files.item(0);
    if (file) void uploadFile(file);
  };

  const openFolder = (directory: string) => {
    navigate(directory);
    setError(undefined);
    setNotice(undefined);
    setShowDetail(false);
  };
  const openEntry = (entry: WorkspaceEntry, position?: WorkspacePosition) => {
    if (entry.kind === "directory") { openFolder(entry.path); return; }
    navigate(parentPath(entry.path), entry.path, entry.kind === "file", position);
    setError(undefined);
    setNotice(undefined);
    setShowDetail(true);
  };
  const openSearchMatch = (match: WorkspaceSearchMatch) => {
    setSearchOpen(false);
    if (match.kind === "directory") { openFolder(match.path); return; }
    openEntry({ path: match.path, name: match.path.split("/").at(-1) ?? match.path, kind: "file", size: -1, modifiedAt: "" }, match.line ? { line: match.line, column: match.column ?? 1 } : undefined);
  };

  const download = async () => {
    if (!selected || selected.kind !== "file") return;
    try {
      const blob = await api.downloadWorkspaceFile(engagementId, selected.path);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = selected.name;
      anchor.click();
      // Revoking synchronously can abort the download before the browser
      // starts it (Firefox); defer like the other download paths.
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (downloadError) {
      void logCaughtDiagnostic("interface.workspace_panel.caught_failure_05", "A handled interface operation failed.", downloadError, "workspace_panel");
      setError(downloadError instanceof Error ? downloadError.message : "Could not download the file.");
    }
  };

  const promote = async () => {
    if (!selected || selected.kind !== "file") return;
    const approved = await confirm({
      title: "Preserve exact file as evidence?",
      message: <span>Nebula will copy <code>{selected.path}</code> into immutable artifact storage and record operator-attributed evidence.</span>,
      confirmLabel: "Preserve as Evidence",
    });
    if (!approved) return;
    try {
      const evidence = await api.promoteWorkspaceFile(engagementId, selected.path, selected.name);
      setNotice(`Promoted as evidence ${evidence.id.slice(0, 8)} with SHA-256 ${evidence.sha256}.`);
    } catch (promoteError) {
      void logCaughtDiagnostic("interface.workspace_panel.caught_failure_06", "A handled interface operation failed.", promoteError, "workspace_panel");
      setError(promoteError instanceof Error ? promoteError.message : "Could not promote the file.");
    }
  };

  const reset = async () => {
    if (resetName !== engagementName) return;
    try {
      const latest = await api.workspaceResetStatus(engagementId);
      setResetStatus(latest);
      if (!latest.canReset) return;
    } catch (statusError) {
      void logCaughtDiagnostic("interface.workspace_panel.reset_preflight_failed", "Workspace reset readiness could not be confirmed.", statusError, "workspace_panel");
      setError(statusError instanceof Error ? statusError.message : "Could not confirm that the workspace is ready to reset.");
      return;
    }
    const approved = await confirm({
      title: "Reset the project workspace?",
      message: <span>This removes scratch files without following symlinks. Promoted artifacts and evidence remain. You entered <strong>{engagementName}</strong>.</span>,
      confirmLabel: "Reset workspace",
      tone: "danger",
    });
    if (!approved) return;
    try {
      const result = await api.resetWorkspace(engagementId, resetName);
      setResetName("");
      browse.update((state) => ({ ...state, directory: "", selected: undefined, expanded: [], recent: [] }));
      setPreviewState(undefined);
      setShowDetail(false);
      setNotice(`Removed ${result.removedEntries} workspace entr${result.removedEntries === 1 ? "y" : "ies"}. Promoted evidence was retained.`);
      await tree.load("");
      await loadResetStatus();
    } catch (resetError) {
      void logCaughtDiagnostic("interface.workspace_panel.caught_failure_07", "A handled interface operation failed.", resetError, "workspace_panel");
      setError(resetError instanceof Error ? resetError.message : "Could not reset the workspace.");
    }
  };

  const copyPath = async (entry: WorkspaceEntry) => {
    try {
      await copySelectionText(`/workspace/${entry.path}`);
      setNotice(`Copied /workspace/${entry.path}.`);
    } catch (copyError) {
      void logCaughtDiagnostic("interface.workspace_panel.copy_path_failed", "A workspace path could not be copied.", copyError, "workspace_panel");
      setError(copyError instanceof Error ? copyError.message : "Could not copy the file path.");
    }
  };

  const copyContents = async (entry: WorkspaceEntry) => {
    try {
      const blob = await api.downloadWorkspaceFile(engagementId, entry.path);
      if (blob.size > 1024 * 1024) throw new Error("Copy to clipboard is limited to 1 MiB. Download larger files instead.");
      const bytes = new Uint8Array(await blob.arrayBuffer());
      const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      if (text.includes("\0")) throw new Error("Binary file contents cannot be copied as text.");
      await copySelectionText(text);
      setNotice(`Copied the contents of ${entry.name}.`);
    } catch (copyError) {
      void logCaughtDiagnostic("interface.workspace_panel.copy_contents_failed", "Workspace file contents could not be copied.", copyError, "workspace_panel");
      setError(copyError instanceof Error ? copyError.message : "Could not copy file contents.");
    }
  };

  const renameEntry = async (entry: WorkspaceEntry, newName: string) => {
    try {
      const result = await api.renameWorkspaceEntry(engagementId, entry.path, newName);
      forget(entry.path, result.path);
      setNotice(`Renamed ${entry.name} to ${newName}.`);
      await tree.load(parentPath(entry.path));
    } catch (renameError) {
      void logCaughtDiagnostic("interface.workspace_panel.rename_failed", "A workspace entry could not be renamed.", renameError, "workspace_panel");
      setError(renameError instanceof Error ? renameError.message : "Could not rename the workspace entry.");
    }
  };

  const deleteEntry = async (entry: WorkspaceEntry) => {
    const approved = await confirm({
      title: `Delete ${entry.name}?`,
      message: entry.kind === "directory" ? "Only an empty folder can be deleted. This cannot be undone." : "This removes the scratch workspace entry. Promoted evidence remains unchanged.",
      confirmLabel: "Delete",
      tone: "danger",
    });
    if (!approved) return;
    try {
      await api.deleteWorkspaceEntry(engagementId, entry.path);
      forget(entry.path);
      if (selected?.path === entry.path) setShowDetail(false);
      setNotice(`Deleted ${entry.name}.`);
      await tree.load(parentPath(entry.path));
    } catch (deleteError) {
      void logCaughtDiagnostic("interface.workspace_panel.delete_failed", "A workspace entry could not be deleted.", deleteError, "workspace_panel");
      setError(deleteError instanceof Error ? deleteError.message : "Could not delete the workspace entry.");
    }
  };

  return (
    <div className="workspace-browser" data-detail={showDetail && Boolean(selected)}>
      <header className="workspace-browser-toolbar">
        <h2><Folder size={18} /> Manage files</h2>
        <div>
          <button className="button quiet workspace-manager-search" type="button" aria-label="Search files and folders" onClick={() => setSearchOpen(true)}><Search size={16} /><span>Search workspace</span></button>
          {onBackToEditor && <button className="button quiet workspace-manager-editor" type="button" aria-label="Back to editor" title="Back to editor" onClick={onBackToEditor}><ArrowLeft size={16} /><span>Back to editor</span></button>}
          <input ref={uploadInputRef} className="sr-only" type="file" aria-label="Choose workspace file" onChange={(event) => { const file = event.target.files?.[0]; if (file) void uploadFile(file); }} />
          {uploading ? <button className="button quiet" type="button" onClick={() => uploadAbortRef.current?.abort()}><X size={15} /> Cancel upload</button> : <button className="button primary" type="button" onClick={() => uploadInputRef.current?.click()}><Upload size={15} /> Upload file</button>}
        </div>
      </header>
      {error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}
      {notice && <p className="workspace-notice" role="status">{notice}</p>}
      <div className="workspace-browser-layout">
        <aside className="workspace-manager-tree" aria-label="File explorer"><WorkspaceExplorer browse={browse} tree={tree} onFile={openEntry} onDirectory={openFolder} onNew={() => setNewName("")} /></aside>
        <div className="workspace-manager-location">
          <IconAction icon={ArrowLeft} label="Go to parent folder" disabled={!path} onClick={() => openFolder(parentPath(path))} />
          <WorkspaceBreadcrumbs path={path} label="Workspace path" onFolder={openFolder} />
          <button type="button" className="button quiet workspace-manager-filter" aria-pressed={prefs.showGenerated} onClick={() => browse.update((state) => ({ ...state, showGenerated: !state.showGenerated }))}>{prefs.showGenerated ? "Generated files shown" : `Generated files hidden${entries.length > visibleEntries.length ? ` (${entries.length - visibleEntries.length})` : ""}`}</button>
          <IconAction icon={RefreshCw} label="Refresh folder" disabled={loading} onClick={() => { void tree.load(path); if (previewPath) retryPreview((attempt) => attempt + 1); }} />
        </div>
        <section className={`workspace-entry-list workspace-drop-zone${dragActive ? " dragging" : ""}`} aria-label="Workspace entries" aria-busy={loading || Boolean(uploading)}
          onDragEnter={(event) => { event.preventDefault(); setDragActive(true); }}
          onDragOver={(event) => { event.preventDefault(); event.dataTransfer.dropEffect = "copy"; }}
          onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragActive(false); }}
          onDrop={dropFile}>
          <header className="workspace-table-head"><span>Name</span><span>Size</span><span>Modified</span><span /></header>
          {uploading && <p className="workspace-tree-status" role="status">Uploading {uploading.name}…</p>}
          {dragActive && <div className="workspace-drop-prompt" role="status"><Upload size={22} /><strong>Upload to /workspace/{path}</strong><span>Drop to copy the file into this folder</span></div>}
          {visibleEntries.map((entry) => <div className="workspace-entry-row" key={entry.path}>
            <button type="button" title={entry.path} aria-pressed={selected?.path === entry.path} disabled={entry.kind === "other"} onContextMenu={(event) => { event.preventDefault(); setEntryMenu({ entry, x: event.clientX, y: event.clientY }); }} onClick={() => openEntry(entry)}>
              <span className="workspace-entry-name">{entry.kind === "directory" ? <Folder size={16} /> : entry.kind === "symlink" ? <Link2 size={16} /> : <FileGlyphIcon path={entry.path} size={16} />}<strong>{entry.name}</strong></span>
              <span className="workspace-entry-size">{entry.kind === "file" ? sizeLabel(entry.size) : "—"}</span>
              <time dateTime={entry.modifiedAt}>{entry.modifiedAt ? new Date(entry.modifiedAt).toLocaleString() : "—"}</time>
            </button>
            <IconAction icon={EllipsisVertical} label={`Actions for ${entry.name}`} title="File actions" aria-haspopup="menu" aria-expanded={entryMenu?.entry.path === entry.path} onClick={(event) => { const rect = event.currentTarget.getBoundingClientRect(); setEntryMenu({ entry, x: rect.right - 242, y: rect.bottom + 4 }); }} />
          </div>)}
          {loading && !entries.length && <LoadingSurface label="Loading files" />}
          {folder?.error && <div className="workspace-tree-status"><span role="alert">{folder.error}</span><button className="button quiet" type="button" onClick={() => void tree.load(path)}>Retry folder</button></div>}
          {!visibleEntries.length && !loading && !folder?.error && nextOffset === undefined && <div className="empty-state compact"><Folder size={21} /><strong>{entries.length ? "Generated files hidden" : "Folder is empty"}</strong>{!entries.length && <div><button className="button quiet" type="button" onClick={() => setNewName("")}>New file</button><button className="button quiet" type="button" onClick={() => uploadInputRef.current?.click()}>Upload</button></div>}</div>}
          {nextOffset !== undefined && <button className="button quiet" type="button" disabled={loading} onClick={() => void tree.load(path, nextOffset)}>Load more</button>}
        </section>
        <section className={`workspace-file-preview${selected ? "" : " is-empty"}`} aria-label="File details">
          <button className="button quiet workspace-manager-detail-back" type="button" onClick={() => setShowDetail(false)}><ArrowLeft size={16} /> Back to files</button>
          {selected?.kind === "symlink" ? <div className="empty-state"><Link2 size={22} /><strong>Inert symbolic link</strong><button className="button quiet" type="button" onClick={() => void copyPath(selected)}>Copy path</button></div> : selected?.kind === "file" ? <>
            <header><div><h3><File size={17} /> {selected.name}</h3><p title={selected.path}>{previewBinary ? "Binary or non-UTF-8 file" : "File"}{selected.size >= 0 && ` · ${sizeLabel(selected.size)}`}</p>
              {generatedEntry(selected) && <span className="workspace-generated-tag">Generated</span>}</div>
              <div className="workspace-preview-actions">
                {onOpenInEditor && !previewBinary && selected.size <= 1024 * 1024 && !previewPending && !previewError && <button className="button secondary" type="button" onClick={() => onOpenInEditor(selected.path)}>Open in Code</button>}
                <button className="button quiet" type="button" onClick={() => void download()}><Download size={16} /> Download</button>
                <button className="button quiet" type="button" onClick={() => void copyPath(selected)}>Copy path</button>
                {preview && onUseWithAssistant && <button className="button quiet" type="button" onClick={() => onUseWithAssistant({ text: preview.text, sourceKind: "workspace_file", sourceId: selected.path, sourceLabel: selected.name, truncated: preview.truncated })}><MessageSquareText size={15} /> Use with Assistant</button>}
                <button className="button quiet" type="button" onClick={() => void promote()}><FileCheck2 size={15} /> Preserve as Evidence</button>
              </div></header>
            {preview ? <WorkspacePreviewText key={previewKey} preview={preview} path={selected.path} name={selected.name} line={matchLine} /> : previewPending ? <LoadingSurface label="Loading preview" /> : previewError ? <div className="workspace-tree-status"><span role="alert">{previewError}</span><button className="button quiet" type="button" onClick={() => { setPreviewState(undefined); retryPreview((attempt) => attempt + 1); }}>Retry preview</button></div> : <div className="workspace-binary-state"><strong>Preview unavailable</strong><p>{/\.pyc$/i.test(selected.name) ? "Compiled Python bytecode" : "This file is unavailable as UTF-8 text."}</p></div>}
          </> : <div className="empty-state"><Folder size={23} /><strong>Select a workspace file</strong></div>}
        </section>
        <footer className="workspace-manager-status"><span>{total} {total === 1 ? "item" : "items"}{selected ? " · 1 selected" : ""}</span><span>{path || "Workspace"}</span></footer>
      </div>
      {resetStatus?.reasonCode === "linked_workspace" ? <p className="workspace-reset-summary">Linked folder · bulk reset is unavailable.</p> : <details className="workspace-reset-disclosure" key={engagementId}>
        <summary>Reset scratch workspace…</summary>
        <section className="workspace-reset panel">
        <div><Trash2 size={18} /><span><strong>Reset scratch workspace</strong><small>Promoted artifacts survive reset.</small></span></div>
        <label>Type <strong>{engagementName}</strong><input value={resetName} onChange={(event) => setResetName(event.target.value)} /></label>
        {resetStatus && !resetStatus.canReset && <div className="callout workspace-reset-blocker" role="status"><AlertTriangle size={18} /><div><strong>Workspace is in use</strong><p>{resetStatus.detail}</p></div>{resetStatus.activeTerminalCount > 0 && <button className="button secondary" type="button" onClick={onOpenTerminal}><SquareTerminal size={14} /> Open Terminal</button>}{resetStatus.activeExecutionCount > 0 && <button className="button secondary" type="button" onClick={onOpenActivity}><Activity size={14} /> View Activity</button>}</div>}
        <button className="button danger" type="button" disabled={resetName !== engagementName || resetStatusLoading || resetStatus?.canReset !== true} onClick={() => void reset()}>{resetStatusLoading ? "Checking…" : "Reset workspace"}</button>
        </section>
      </details>}
      {newName !== undefined && <ModalSurface as="form" className="confirmation-dialog" labelledBy="workspace-new-file" onClose={() => setNewName(undefined)} onSubmit={(event) => {
        event.preventDefault();
        const name = newName.trim();
        if (!name || name === "." || name === ".." || /[\\/]/.test(name)) return;
        setNewName(undefined);
        void uploadFile(new globalThis.File([""], name, { type: "text/plain" }), true);
      }}>
        <header><h2 id="workspace-new-file">New file</h2></header>
        <label>Filename<input data-autofocus value={newName} required maxLength={255} onChange={(event) => setNewName(event.target.value)} /></label>
        <footer><button className="button quiet" type="button" onClick={() => setNewName(undefined)}>Cancel</button><button className="button primary" type="submit" disabled={!newName.trim() || [".", ".."].includes(newName.trim()) || /[\\/]/.test(newName)}>Create file</button></footer>
      </ModalSurface>}
      {searchOpen && <EditorWorkspaceSearch api={api} engagementId={engagementId} initialMode="files" recent={prefs.recent} onClose={() => setSearchOpen(false)} onOpen={openSearchMatch} />}
      {entryMenu && <WorkspaceEntryContextMenu menu={entryMenu} onClose={() => setEntryMenu(undefined)} onCopyPath={copyPath} onCopyContents={copyContents} onRename={renameEntry} onDelete={deleteEntry} />}
    </div>
  );
}
import { copySelectionText } from "./selection/selectionActions";
