import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { FileCode2, Folder, LoaderCircle, Search, X } from "lucide-react";
import type { ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { WorkspaceSearchMatch } from "../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { ModalSurface } from "./DialogSystem";
import { parentPath } from "./WorkspaceExplorer";

interface EditorWorkspaceSearchProps {
  api: ApiClient;
  engagementId: string;
  initialMode: "files" | "text";
  initialQuery?: string;
  recent?: string[];
  fileShortcut?: string;
  contentShortcut?: string;
  onClose(): void;
  onOpen(match: WorkspaceSearchMatch): void;
}

export function EditorWorkspaceSearch({ api, engagementId, initialMode, initialQuery = "", recent = [], fileShortcut, contentShortcut, onClose, onOpen }: EditorWorkspaceSearchProps) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const results = useRef<HTMLDivElement>(null);
  const [mode, setMode] = useState(initialMode);
  const [query, setQuery] = useState(initialQuery);
  const [matches, setMatches] = useState<WorkspaceSearchMatch[]>([]);
  const [selected, setSelected] = useState(0);
  const [scanned, setScanned] = useState(0);
  const [unsearched, setUnsearched] = useState({ count: 0, files: [] as string[] });
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(Boolean(initialQuery.trim()));
  const [error, setError] = useState<string>();
  const [attempt, setAttempt] = useState(0);
  const normalized = query.trim();
  const visible = normalized ? matches : mode === "files" ? recent.map<WorkspaceSearchMatch>((path) => ({ path, kind: "path", preview: "" })) : [];

  useEffect(() => {
    if (!normalized) return;
    const controller = new AbortController();
    const { signal } = controller;
    const timer = globalThis.setTimeout(() => {
      void readWhenProjectReady(api.projectRuntime, () => api.searchWorkspace(engagementId, normalized, mode, "", signal), signal)
        .then((result) => {
          if (signal.aborted) return;
          setMatches(result.matches);
          setScanned(result.scannedFiles);
          setUnsearched({ count: result.unsearchedCount ?? 0, files: result.unsearchedFiles ?? [] });
          setTruncated(result.truncated);
        })
        .catch((error: unknown) => {
          if (signal.aborted) return;
          void logCaughtDiagnostic("interface.code_editor.workspace_search", "Workspace search failed.", error, "code_editor");
          setError(error instanceof Error ? error.message : "Could not search the workspace.");
        })
        .finally(() => { if (!signal.aborted) setLoading(false); });
    }, 140);
    return () => { globalThis.clearTimeout(timer); controller.abort(); };
  }, [api, engagementId, mode, normalized, attempt]);

  const resetResults = (next: string) => {
    setSelected(0);
    setMatches([]);
    setScanned(0);
    setUnsearched({ count: 0, files: [] });
    setTruncated(false);
    setError(undefined);
    setLoading(Boolean(next.trim()));
  };
  const changeMode = (next: "files" | "text") => {
    if (mode !== next) { resetResults(query); setMode(next); }
    input.current?.focus();
  };
  const keyboard = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing || !visible.length) return;
    if (event.key === "Enter") {
      event.preventDefault();
      onOpen(visible[selected] ?? visible[0]);
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const index = (selected + visible.length + (event.key === "ArrowDown" ? 1 : -1)) % visible.length;
    setSelected(index);
    results.current?.children[index]?.scrollIntoView?.({ block: "nearest" });
  };

  return <ModalSurface className="editor-search-dialog" labelledBy={`${id}-title`} onClose={onClose}>
    <header>
      <h2 id={`${id}-title`}>Search workspace</h2>
      <button className="icon-button subtle" type="button" aria-label="Close workspace search" title="Close search" onClick={onClose}><X size={17} /></button>
    </header>
    <div className="editor-search-modes" role="group" aria-label="Search mode">
      <button type="button" aria-pressed={mode === "files"} onClick={() => changeMode("files")}>Files {fileShortcut && <kbd>{fileShortcut}</kbd>}</button>
      <button type="button" aria-pressed={mode === "text"} onClick={() => changeMode("text")}>Contents {contentShortcut && <kbd>{contentShortcut}</kbd>}</button>
    </div>
    <label className="editor-search-input"><Search size={16} aria-hidden="true" /><span className="sr-only">{mode === "files" ? "Find a workspace file" : "Search workspace text"}</span>
      <input ref={input} data-autofocus role="combobox" aria-autocomplete="list" aria-expanded={visible.length > 0} aria-controls={`${id}-results`} aria-activedescendant={visible.length ? `${id}-result-${selected}` : undefined} value={query}
        placeholder={mode === "files" ? "Type part of a file path…" : "Search workspace contents…"} onKeyDown={keyboard}
        onChange={(event) => { const value = event.target.value; if (value.trim() !== normalized) resetResults(value); setQuery(value); }} />
    </label>
    <div className="editor-search-count" role="status">
      {loading ? <><LoaderCircle className="spin" size={13} /> Searching…</> : error ? "Search failed" : normalized ? `${visible.length} ${mode === "files" ? "file " : ""}${visible.length === 1 ? "match" : "matches"}${mode === "text" ? ` · ${scanned} files searched` : ""}` : visible.length ? "Recent files" : ""}
      {unsearched.count > 0 && <span title={unsearched.files.join("\n")}>Too large to search fully: {unsearched.files[0]}{unsearched.count > 1 && ` and ${unsearched.count - 1} more`}</span>}
    </div>
    {error && <><DiagnosticErrorNotice error={error} fallback="Workspace search failed." compact /><button className="button quiet" type="button" onClick={() => { resetResults(query); setAttempt((value) => value + 1); input.current?.focus(); }}>Retry search</button></>}
    <div ref={results} id={`${id}-results`} className="editor-search-results" role="listbox" aria-label="Workspace search results" hidden={!visible.length}>
      {visible.map((match, index) => <button id={`${id}-result-${index}`} role="option" tabIndex={-1} type="button" aria-selected={selected === index} key={`${match.path}:${match.line ?? 0}:${match.column ?? 0}:${index}`} onClick={() => onOpen(match)} onMouseMove={() => setSelected(index)}>
        {match.kind === "directory" ? <Folder size={16} /> : <FileCode2 size={16} />}
        <span><strong>{match.path.split("/").at(-1)}</strong><small>{parentPath(match.path) || "Workspace"}{match.line ? ` · line ${match.line}` : ""}</small></span>
        {match.kind === "content" && <code>{match.preview}</code>}
        {index === selected && <kbd>Enter</kbd>}
      </button>)}
    </div>
    {!loading && !error && !visible.length && <div className="empty-state compact"><Search size={20} /><strong>{normalized ? "No matches" : mode === "files" ? "Open a project file or folder" : "Search across project code"}</strong><p>{normalized ? "Try a shorter term or switch search modes." : "Search is scoped to the current workspace."}</p></div>}
    <footer><span><kbd>↑ ↓</kbd> Move</span><span><kbd>Enter</kbd> Open</span><span><kbd>Esc</kbd> Close</span>{truncated && <small>Result limit reached. Refine your search.</small>}</footer>
  </ModalSurface>;
}
