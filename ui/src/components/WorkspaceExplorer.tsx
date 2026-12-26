import { useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent, type ReactNode } from "react";
import { ChevronDown, ChevronRight, MoreHorizontal, Folder, FolderOpen, Link2, SlidersHorizontal, Plus, RefreshCw } from "lucide-react";
import type { ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { WorkspaceEntry, WorkspaceListing } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { FileGlyphIcon } from "./fileIcons";
import { IconAction } from "./IconAction";

export const parentPath = (path: string) => path.slice(0, Math.max(0, path.lastIndexOf("/")));
const basename = (path: string) => path.split("/").at(-1) ?? path;
const ancestors = (path: string) => path.split("/").filter(Boolean).map((_, i, parts) => parts.slice(0, i + 1).join("/"));
const generatedDirectories = new Set(["__pycache__", "node_modules", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".next", ".venv"]);
export const generatedEntry = (entry: WorkspaceEntry) => entry.kind === "directory" ? generatedDirectories.has(entry.name) : /\.py[co]$/i.test(entry.name);
export const knownBinaryFile = (path: string) => /\.(?:py[co]|png|jpe?g|gif|webp|ico|pdf|zip|gz|xz|tar|7z|exe|dll|dylib|so|woff2?|ttf|mp[34]|sqlite3?)$/i.test(path);

interface BrowsePreferences {
  directory: string;
  selected?: string;
  expanded: string[];
  recent: string[];
  showGenerated: boolean;
  /** Where in the selected file a search match is, until another entry is chosen. */
  match?: WorkspacePosition;
}

export interface WorkspacePosition { line: number; column: number }

const emptyPreferences: BrowsePreferences = { directory: "", expanded: [], recent: [], showGenerated: false };
const preferenceCache = new Map<string, { raw: string; prefs: BrowsePreferences; memoryOnly?: boolean }>();
const browseEvent = "nebula-workspace-browse";
function browsePreferences(key: string): BrowsePreferences {
  const cached = preferenceCache.get(key);
  if (cached?.memoryOnly) return cached.prefs;
  try {
    const raw = localStorage.getItem(key);
    if (raw) {
      if (cached?.raw === raw) return cached.prefs;
      const saved = JSON.parse(raw) as Partial<BrowsePreferences>;
      const next = {
        directory: typeof saved.directory === "string" ? saved.directory : "",
        selected: typeof saved.selected === "string" ? saved.selected : undefined,
        expanded: Array.isArray(saved.expanded) ? saved.expanded.filter((v) => typeof v === "string") : [],
        recent: Array.isArray(saved.recent) ? saved.recent.filter((v) => typeof v === "string") : [],
        showGenerated: saved.showGenerated === true,
        match: Number.isInteger(saved.match?.line) && Number.isInteger(saved.match?.column) ? saved.match : undefined,
      };
      preferenceCache.set(key, { raw, prefs: next });
      return next;
    }
  } catch {
    // diagnostic-expected: invalid or unavailable device preferences fall back to cached or default browsing state.
    if (cached) return cached.prefs;
    // Device preferences are optional. Browsing remains available in memory.
  }
  return emptyPreferences;
}

export function useWorkspaceBrowse(engagementId: string) {
  const key = `nebula.workspace.browse.${engagementId}`;
  const snapshot = useCallback(() => browsePreferences(key), [key]);
  const subscribe = useCallback((notify: () => void) => {
    const storageChanged = (event: StorageEvent) => { if (!event.key || event.key === key) notify(); };
    window.addEventListener(browseEvent, notify);
    window.addEventListener("storage", storageChanged);
    return () => {
      window.removeEventListener(browseEvent, notify);
      window.removeEventListener("storage", storageChanged);
    };
  }, [key]);
  const prefs = useSyncExternalStore(subscribe, snapshot, () => emptyPreferences);
  const update = useCallback((apply: (state: BrowsePreferences) => BrowsePreferences) => {
    const state = snapshot();
    const next = apply(state);
    if (next === state) return;
    const raw = JSON.stringify(next);
    preferenceCache.set(key, { raw, prefs: next });
    try { localStorage.setItem(key, raw); } catch {
      // diagnostic-expected: browsing preferences remain available in memory when device storage is blocked.
      preferenceCache.set(key, { raw, prefs: next, memoryOnly: true });
    }
    window.dispatchEvent(new Event(browseEvent));
  }, [key, snapshot]);
  const navigate = useCallback((directory: string, selected?: string, remember = false, match?: WorkspacePosition) => {
    update((state) => {
      const expanded = [...new Set([...state.expanded, ...ancestors(directory)])];
      if (state.directory === directory && state.selected === selected && state.match?.line === match?.line && state.match?.column === match?.column && expanded.length === state.expanded.length && (!remember || !selected || state.recent[0] === selected)) return state;
      return {
        ...state, directory, selected, expanded, match,
        recent: remember && selected ? [selected, ...state.recent.filter((path) => path !== selected)].slice(0, 8) : state.recent,
      };
    });
  }, [update]);
  const forget = useCallback((path: string, replacement?: string) => {
    const rewrite = (value: string) => value === path || value.startsWith(`${path}/`) ? replacement === undefined ? undefined : replacement + value.slice(path.length) : value;
    update((state) => ({
      ...state,
      directory: rewrite(state.directory) ?? parentPath(path),
      selected: state.selected === undefined ? undefined : rewrite(state.selected),
      expanded: state.expanded.flatMap((value) => rewrite(value) ?? []),
      recent: state.recent.flatMap((value) => rewrite(value) ?? []),
    }));
  }, [update]);
  return { prefs, navigate, forget, update };
}

/** Core's largest listing page. */
const TREE_PAGE_SIZE = 1000;

interface FolderState {
  listing?: WorkspaceListing;
  loading: boolean;
  error?: string;
}

export type WorkspaceBrowse = ReturnType<typeof useWorkspaceBrowse>;
export function useWorkspaceTree(api: ApiClient, engagementId: string, active: boolean, browse: WorkspaceBrowse) {
  const { prefs, update } = browse;
  const [folders, setFolders] = useState<Record<string, FolderState>>({});
  const controllers = useRef(new Map<string, AbortController>());
  const load = useCallback(async (path: string, offset = 0) => {
    controllers.current.get(path)?.abort();
    const controller = new AbortController();
    const { signal } = controller;
    controllers.current.set(path, controller);
    setFolders((state) => ({ ...state, [path]: { listing: state[path]?.listing, loading: true } }));
    try {
      // A folder lists every entry: Core sorts folders first, so stopping at
      // one page hid the files and later folders of a large directory.
      let next: number | undefined = offset;
      let first = true;
      while (next !== undefined) {
        const pageOffset: number = next;
        const result = await readWhenProjectReady(api.projectRuntime, () => api.listWorkspace(engagementId, path, pageOffset, signal, TREE_PAGE_SIZE), signal);
        if (signal.aborted) return;
        const keepPrior = pageOffset > 0 || !first;
        first = false;
        next = result.nextOffset !== undefined && result.nextOffset > pageOffset ? result.nextOffset : undefined;
        const loading = next !== undefined;
        setFolders((state) => {
          const prior = keepPrior ? state[path]?.listing?.entries ?? [] : [];
          const entries = [...new Map([...prior, ...result.entries].map((entry) => [entry.path, entry])).values()];
          return { ...state, [path]: { listing: { ...result, entries }, loading } };
        });
      }
    } catch (error) {
      if (signal.aborted) return;
      void logCaughtDiagnostic("interface.workspace.tree_list", "Could not list the workspace folder.", error, "code_editor");
      setFolders((state) => ({ ...state, [path]: { listing: state[path]?.listing, loading: false, error: error instanceof Error ? error.message : "Could not list files." } }));
    } finally {
      if (controllers.current.get(path) === controller) controllers.current.delete(path);
    }
  }, [api, engagementId]);
  useEffect(() => {
    const pending = controllers.current;
    return () => {
      for (const controller of pending.values()) controller.abort();
      pending.clear();
    };
  }, [load]);
  const expanded = useMemo(() => new Set(prefs.expanded), [prefs.expanded]);
  const visiblePaths = useMemo(() => ["", ...prefs.expanded.filter((path) => ancestors(parentPath(path)).every((parent) => expanded.has(parent)))], [expanded, prefs.expanded]);
  useEffect(() => {
    if (!active) return;
    for (const path of visiblePaths) void load(path);
  // Refresh every retained folder on re-entry. Expansion loads that branch separately.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, load]);
  useEffect(() => {
    if (!active) return;
    for (const path of visiblePaths) if (!folders[path] && !controllers.current.has(path)) void load(path);
  }, [active, folders, load, visiblePaths]);
  const toggle = (path: string) => {
    update((state) => ({ ...state, expanded: expanded.has(path) ? state.expanded.filter((entry) => entry !== path) : [...state.expanded, path] }));
  };
  const refresh = (path?: string) => path !== undefined ? load(path) : Promise.all(visiblePaths.map((folder) => load(folder)));
  return { folders, expanded, load, refresh, toggle };
}

interface WorkspaceExplorerProps {
  browse: WorkspaceBrowse;
  tree: ReturnType<typeof useWorkspaceTree>;
  onFile(entry: WorkspaceEntry): void;
  onDirectory?(path: string): void;
  onMenu?(entry: WorkspaceEntry, anchor: HTMLButtonElement, point?: { x: number; y: number }): void;
  onNew?(): void;
  onRefresh?(): void;
  onManage?(): void;
  fileMarks?: Record<string, string>;
  gitMarks?: Record<string, string>;
}

export function WorkspaceExplorer({ browse, tree, onFile, onDirectory, onMenu, onNew, onRefresh, onManage, fileMarks, gitMarks }: WorkspaceExplorerProps) {
  const { prefs, update, navigate } = browse;
  const { folders, expanded, load, refresh, toggle } = tree;
  const treeRef = useRef<HTMLDivElement>(null);
  const treeId = useId();
  const [focused, setFocused] = useState<string>();
  const actionPath = focused ?? prefs.selected ?? prefs.directory;
  const actionEntry = folders[parentPath(actionPath)]?.listing?.entries.find((entry) => entry.path === actionPath);
  const needsAction = ["", ...expanded].filter((path) =>
    ancestors(parentPath(path)).every((parent) => expanded.has(parent)) && (folders[path]?.error || folders[path]?.listing?.nextOffset !== undefined));
  const hasRootItems = Boolean(folders[""]?.listing?.entries.length);
  const hidden = Object.values(folders).reduce((count, f) => count + (f.listing?.entries.filter((entry) => generatedEntry(entry) && entry.path !== prefs.selected && !prefs.directory.startsWith(entry.path + "/") && prefs.directory !== entry.path).length ?? 0), 0);
  const activateFolder = (path: string) => {
    if (expanded.has(path)) {
      if (prefs.directory === path || prefs.directory.startsWith(path + "/")) navigate(parentPath(path), prefs.selected);
      toggle(path);
    } else navigate(path, prefs.selected);
    onDirectory?.(expanded.has(path) ? parentPath(path) : path);
  };
  const focus = (node: HTMLElement | undefined) => {
    if (node) { setFocused(node.dataset.path); node.focus(); }
  };
  const keys = (event: KeyboardEvent<HTMLButtonElement>, entry: WorkspaceEntry) => {
    const nodes = [...(treeRef.current?.querySelectorAll<HTMLElement>("[role=treeitem]:not([aria-disabled=true])") ?? [])];
    const index = nodes.indexOf(event.currentTarget);
    switch (event.key) {
      case "ArrowDown": focus(nodes[index + 1]); break;
      case "ArrowUp": focus(nodes[index - 1]); break;
      case "Home": focus(nodes[0]); break;
      case "End": focus(nodes.at(-1)); break;
      case "ArrowRight":
        if (entry.kind === "directory") {
          if (expanded.has(entry.path)) focus(nodes[index + 1]?.dataset.path?.startsWith(entry.path + "/") ? nodes[index + 1] : undefined);
          else activateFolder(entry.path);
        }
        break;
      case "ContextMenu":
        onMenu?.(entry, event.currentTarget);
        break;
      case "F10":
        if (!event.shiftKey || !onMenu) return;
        onMenu(entry, event.currentTarget);
        break;
      case "ArrowLeft":
        if (entry.kind === "directory" && expanded.has(entry.path)) activateFolder(entry.path);
        else focus(nodes.find((node) => node.dataset.path === parentPath(entry.path)));
        break;
      default: return;
    }
    event.preventDefault();
    event.stopPropagation();
  };
  const depths = (path: string, level: number): ReactNode => {
    const state = folders[path];
    const entries = state?.listing?.entries ?? [];
    const visible = entries.filter((entry) => prefs.showGenerated || !generatedEntry(entry) || entry.path === prefs.selected || prefs.directory === entry.path || prefs.directory.startsWith(entry.path + "/"));
    const next = state?.listing?.nextOffset;
    return <>
      {visible.map((entry) => {
        const directory = entry.kind === "directory";
        const open = directory && expanded.has(entry.path);
        const selected = prefs.selected === entry.path || (directory && prefs.directory === entry.path && !prefs.selected);
        const unavailable = entry.kind !== "file" && !directory;
        const FolderIcon = open ? FolderOpen : Folder;
        const Chevron = open ? ChevronDown : ChevronRight;
        const groupId = `${treeId}-${encodeURIComponent(entry.path)}`;
        const mark = gitMarks?.[entry.path];
        const agent = fileMarks?.[entry.path];
        return <div key={entry.path} role="none" className="workspace-tree-node">
          <div role="none" className={`workspace-tree-row${selected ? " selected" : ""}`} style={{ "--tree-depth": level - 1 } as React.CSSProperties}>
            <button type="button" role="treeitem" aria-label={entry.name} title={entry.path} aria-selected={selected} aria-expanded={directory ? open : undefined} aria-owns={open ? groupId : undefined} aria-level={level} aria-disabled={unavailable || undefined} data-path={entry.path}
              tabIndex={!unavailable && (focused ? focused === entry.path : level === 1 && visible.find((candidate) => candidate.kind === "file" || candidate.kind === "directory")?.path === entry.path) ? 0 : -1}
              onKeyDown={(event) => keys(event, entry)} onFocus={() => { if (!unavailable) setFocused(entry.path); }}
              onClick={() => { if (directory) activateFolder(entry.path); else if (!unavailable) onFile(entry); }}
              onContextMenu={(event) => { if (onMenu) { event.preventDefault(); onMenu(entry, event.currentTarget, { x: event.clientX, y: event.clientY }); } }}>
              {directory ? <Chevron size={14} aria-hidden="true" /> : <span className="workspace-tree-indent" />}
              {directory ? <FolderIcon size={16} aria-hidden="true" /> : entry.kind === "symlink" ? <Link2 size={16} aria-hidden="true" /> : <FileGlyphIcon path={entry.path} size={16} />}
              <span className="workspace-tree-name">{entry.name}</span>
              {agent && <i className="code-editor-agent-mark" data-state={agent} aria-label="Changed by a chat" title="Changed by a chat" />}
              {mark && <span className="workspace-tree-mark" title="Git change">{mark}</span>}
            </button>
          </div>
          {open && <div id={groupId} role="group">{depths(entry.path, level + 1)}</div>}
        </div>;
      })}
      {state?.loading && !entries.length && <div className="workspace-tree-status" role="status" aria-label="Loading files">Loading files…</div>}
      {state?.error && <p className="workspace-tree-status" role="alert">{state.error}</p>}
      {state?.listing && !state.loading && !visible.length && !state.error && next === undefined && <div className="workspace-tree-status">{entries.length ? "Generated files hidden" : "No files here"}</div>}
    </>;
  };
  return <>
    <header className="workspace-tree-toolbar">
      <button type="button" className="button quiet workspace-tree-root" onClick={() => { navigate(""); onDirectory?.(""); }}>Workspace</button>
      <span>
        {onNew && <IconAction icon={Plus} label="New file" onClick={onNew} />}
        <IconAction icon={SlidersHorizontal} label={prefs.showGenerated ? "Hide generated files" : "Show generated files"} title={prefs.showGenerated ? "Hide generated files" : `Show generated files (${hidden} hidden in loaded folders)`} aria-pressed={prefs.showGenerated} onClick={() => update((state) => ({ ...state, showGenerated: !state.showGenerated }))} />
        {onMenu && <IconAction icon={MoreHorizontal} label={actionEntry ? `Actions for ${actionEntry.name}` : "File actions"} title="File actions" disabled={!actionEntry} onClick={(event) => { if (actionEntry) onMenu(actionEntry, event.currentTarget); }} />}
        <IconAction icon={RefreshCw} label="Refresh files" onClick={onRefresh ?? (() => void refresh())} />
      </span>
    </header>
    {!prefs.showGenerated && hidden > 0 && <span className="workspace-hidden-count">{hidden} generated {hidden === 1 ? "entry" : "entries"} hidden</span>}
    <div className="workspace-tree-scroll">
      <div role={hasRootItems ? "tree" : undefined} ref={treeRef} aria-label={hasRootItems ? "Workspace file tree" : undefined} aria-busy={folders[""]?.loading || undefined}>{depths("", 1)}</div>
      {needsAction.map((path) => {
        const state = folders[path];
        const next = state?.listing?.nextOffset;
        const name = basename(path) || "Workspace";
        return <div key={path} className="workspace-tree-status">
          {state?.error && <button className="button quiet" type="button" title={path} onClick={() => void load(path)}>Retry {name}</button>}
          {next !== undefined && <button className="button quiet" type="button" title={path} disabled={state?.loading} onClick={() => void load(path, next)}>Load more in {name}</button>}
        </div>;
      })}
      {prefs.recent.length > 0 && <section className="workspace-recent" aria-label="Recent files"><strong>Recent</strong>{prefs.recent.map((path) => <button key={path} className="button quiet" type="button" title={path} onClick={() => onFile({ path, name: basename(path), kind: "file", size: -1, modifiedAt: "" })}><FileGlyphIcon path={path} size={15} /><span>{basename(path)}</span></button>)}</section>}
    </div>
    {onManage && <footer className="workspace-tree-footer"><button type="button" className="button quiet" onClick={onManage}><FolderOpen size={16} /> Manage files <ChevronRight size={15} /></button></footer>}
  </>;
}

export function WorkspaceBreadcrumbs({ path, label, onFolder, currentFile }: { path: string; label: string; onFolder(path: string): void; currentFile?: string }) {
  const segments = path.split("/").filter(Boolean);
  const folder = (index: number) => segments.slice(0, index + 1).join("/");
  const crumb = (name: string, index: number) => <span key={folder(index)}><ChevronRight size={12} aria-hidden="true" /><button type="button" title={name} onClick={() => onFolder(folder(index))}>{name}</button></span>;
  return <nav className="workspace-path" aria-label={label}>
    <button type="button" onClick={() => onFolder("")}>Workspace</button>
    {segments.length > 2 && <details><summary aria-label="Show parent folders">…</summary><div>{segments.slice(0, -2).map((name, index) => <button key={folder(index)} type="button" onClick={(event) => { event.currentTarget.closest("details")?.removeAttribute("open"); onFolder(folder(index)); }}>{folder(index) || name}</button>)}</div></details>}
    {segments.slice(-2).map((name, i) => crumb(name, Math.max(0, segments.length - 2) + i))}
    {currentFile && <span aria-current="location"><ChevronRight size={12} aria-hidden="true" /><strong title={currentFile}>{currentFile}</strong></span>}
  </nav>;
}
