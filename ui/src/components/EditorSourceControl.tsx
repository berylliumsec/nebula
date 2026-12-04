import { useEffect, useState } from "react";
import { AlertTriangle, Braces, GitBranch, LoaderCircle, RefreshCw, SquareTerminal } from "lucide-react";
import type { ApiClient } from "../api/client";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { SourceControlDiff, SourceControlFile, SourceControlFileStatus, SourceControlStatus } from "../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { IconAction } from "./IconAction";
import { WorkspaceGitDiff } from "./WorkspaceDiff";
import { parentPath } from "./WorkspaceExplorer";

const labels: Record<SourceControlFileStatus, string> = {
  unmodified: "unchanged", modified: "modified", added: "added", deleted: "deleted", renamed: "renamed",
  copied: "copied", unmerged: "conflict", untracked: "untracked", ignored: "ignored", unknown: "changed",
};
const markers: Record<SourceControlFileStatus, string> = {
  unmodified: "", modified: "M", added: "A", deleted: "D", renamed: "R", copied: "C", unmerged: "!", untracked: "U", ignored: "", unknown: "?",
};
const primaryStatus = (file: SourceControlFile) => file.worktreeStatus !== "unmodified" ? file.worktreeStatus : file.indexStatus;
export const sourceControlMarks = (status?: SourceControlStatus) => Object.fromEntries((status?.files ?? []).map((file) => [file.path, markers[primaryStatus(file)]]));

export function useEditorSourceControl(api: ApiClient, engagementId: string, active: boolean, refreshKey: number) {
  const [status, setStatus] = useState<SourceControlStatus>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>();
  const [attempt, retry] = useState(0);
  useEffect(() => {
    if (!active || !api.sourceControlStatus) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError(undefined);
    void readWhenProjectReady(api.projectRuntime, () => api.sourceControlStatus(engagementId, signal), signal).then((value) => {
      if (!signal.aborted) setStatus(value);
    }).catch((error: unknown) => {
      if (signal.aborted) return;
      void logCaughtDiagnostic("interface.code_editor.source_control_status", "Source-control status could not be loaded.", error, "code_editor");
      setError(error instanceof Error ? error.message : "Source control is unavailable.");
    }).finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [active, api, engagementId, refreshKey, attempt]);
  return { status, loading, error, refresh: () => retry((value) => value + 1) };
}

interface EditorSourceControlProps {
  active: boolean;
  api: ApiClient;
  engagementId: string;
  control: ReturnType<typeof useEditorSourceControl>;
  onOpenFile(path: string, line?: number): void;
  onOpenTerminal?(): void;
}

export function EditorSourceControl({ active, api, engagementId, control, onOpenFile, onOpenTerminal }: EditorSourceControlProps) {
  const { status, loading, error, refresh } = control;
  const [selection, setSelection] = useState<{ path: string; staged: boolean }>();
  const [diff, setDiff] = useState<SourceControlDiff>();
  const [diffError, setDiffError] = useState<string>();
  const [diffLoading, setDiffLoading] = useState(false);
  const [attempt, retry] = useState(0);
  const file = status?.files.find((file) => file.path === selection?.path) ?? status?.files[0];
  const path = file?.path;
  const working = Boolean(file && !["unmodified", "untracked", "ignored"].includes(file.worktreeStatus));
  const hasStaged = Boolean(file && !["unmodified", "untracked", "ignored"].includes(file.indexStatus));
  const staged = hasStaged && (!working || (selection?.path === path && selection?.staged === true));
  const openable = Boolean(file && file.worktreeStatus !== "deleted");
  useEffect(() => {
    if (!active || !path || (!working && !hasStaged)) return;
    const controller = new AbortController();
    const { signal } = controller;
    setDiffLoading(true);
    setDiffError(undefined);
    void readWhenProjectReady(api.projectRuntime, () => api.sourceControlDiff(engagementId, path, staged, signal), signal).then((value) => {
      if (!signal.aborted) setDiff(value);
    }).catch((error: unknown) => {
      if (signal.aborted) return;
      void logCaughtDiagnostic("interface.code_editor.source_control_diff", "A source-control diff could not be loaded.", error, "code_editor");
      setDiffError(error instanceof Error ? error.message : "The diff could not be loaded.");
    }).finally(() => { if (!signal.aborted) setDiffLoading(false); });
    return () => controller.abort();
  }, [active, api, engagementId, path, staged, working, hasStaged, status, attempt]);

  return <section className="code-change-view" aria-label="Workspace changes" hidden={!active}>
    <aside className="code-change-list" aria-label="Changed files">
      <header><GitBranch size={16} /><strong>{status?.branch ?? "Working tree"}</strong><IconAction icon={RefreshCw} label="Refresh source control" disabled={loading} onClick={refresh} /></header>
      {loading && !status && <div className="code-source-control-state" role="status"><LoaderCircle className="spin" size={18} /> Reading Git status…</div>}
      {error && <div><DiagnosticErrorNotice error={error} fallback="Source control is unavailable." compact /><button className="button quiet" type="button" onClick={refresh}>Retry</button></div>}
      {status?.state !== "ready" && status && <div className="code-source-control-state"><AlertTriangle size={18} /><p>{status.detail}</p></div>}
      {status?.state === "ready" && <>
        <p className="code-change-count">{status.files.length ? `${status.truncated ? "First " : ""}${status.files.length} changed ${status.files.length === 1 ? "file" : "files"}` : "Working tree clean."}</p>
        {status.files.map((entry) => <button key={entry.path} className="code-source-file" type="button" aria-pressed={path === entry.path} title={entry.path} onClick={() => setSelection({ path: entry.path, staged: false })}><Braces size={15} /><span><strong>{entry.path.split("/").at(-1)}</strong><small>{parentPath(entry.path) || "Workspace"}</small></span><span className={`source-status ${primaryStatus(entry)}`}>{labels[primaryStatus(entry)]}</span></button>)}
      </>}
      {onOpenTerminal && <footer><button className="button quiet" type="button" onClick={onOpenTerminal}><SquareTerminal size={15} /> Open Terminal</button></footer>}
    </aside>
    <div className="code-change-detail">
      {path ? <>
        <header><div><h2>{path.split("/").at(-1)}</h2><span>{parentPath(path) || "Workspace"}</span></div>{openable && <button type="button" className="button quiet" onClick={() => onOpenFile(path)}>Open in editor</button>}</header>
        {(working || hasStaged) && <div className="code-change-modes" role="group" aria-label="Git diff source">{working && <button className="button quiet" type="button" aria-pressed={!staged} onClick={() => setSelection({ path, staged: false })}>Working diff</button>}{hasStaged && <button className="button quiet" type="button" aria-pressed={staged} onClick={() => setSelection({ path, staged: true })}>Staged diff</button>}</div>}
        {!working && !hasStaged ? <p>Open this file to review its untracked content.</p> : diffLoading ? <p role="status">Loading diff…</p> : diffError ? <><DiagnosticErrorNotice error={diffError} fallback="Could not load the diff." compact /><button type="button" className="button quiet" onClick={() => retry((value) => value + 1)}>Retry diff</button></> : diff?.path === path && diff.staged === staged && <>
          {diff.truncated && <p role="status">Diff truncated at 512 KiB.</p>}
          <WorkspaceGitDiff key={`${path}:${staged}:${diff.head ?? ""}`} text={diff.text} onOpenLine={openable ? (line) => onOpenFile(path, line) : undefined} />
        </>}
      </> : <div className="empty-state compact"><GitBranch size={21} /><strong>{status?.state === "ready" ? "Working tree clean" : "Workspace changes"}</strong></div>}
    </div>
  </section>;
}
