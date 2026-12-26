import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ApiClient } from "../api/client";
import { fileMarks, getFileAttributionIfChanged, getFileHistory, type FileAttribution, type FileChangeEvent } from "../api/fileAttribution";
import { startVisiblePoll } from "../api/visiblePoll";
import type { AgentChangeMark } from "../components/CodeMirrorSurface";
import { LoadingSurface } from "../components/SurfacePrimitives";
import { WorkspacePanel } from "../components/WorkspacePanel";
import { logCaughtDiagnostic } from "../diagnostics";
import { useWorkspace } from "../state/WorkspaceContext";
import styles from "./ButlerCodeSection.module.css";

const CodeEditorPanel = lazy(() => import("../components/CodeEditorPanel").then((module) => ({ default: module.CodeEditorPanel })));

function changeMarksFor(events: FileChangeEvent[]): AgentChangeMark[] {
  // Newest first: a line keeps the most recent chat's mark.
  const marks: AgentChangeMark[] = [];
  for (const event of events) {
    if (event.kind === "deleted") break;
    for (const hunk of event.hunks ?? []) {
      if (!hunk.lines) continue;
      marks.push({ start: hunk.start, lines: hunk.lines, kind: hunk.kind, title: `${hunk.kind === "added" ? "Added" : "Changed"} by ${event.sessionTitle}${event.turnIndex ? ` · turn ${event.turnIndex}` : ""}` });
    }
    // Older diffs no longer line up once the file was replaced.
    if (event.kind === "created") break;
  }
  return marks;
}

/**
 * Code & files inside Butler mode: the project's editor, with the files and
 * lines chats changed marked. Core owns the attribution; the editor keeps its
 * own tabs and drafts.
 */
export function ButlerCodeSection({ api, projectId, openPath }: {
  api: ApiClient;
  projectId: string;
  openPath?: string;
}) {
  const { engagements, providers, harnesses } = useWorkspace();
  const project = engagements.find((item) => item.id === projectId);
  const [files, setFiles] = useState<FileAttribution[]>([]);
  const [activePath, setActivePath] = useState<string>();
  const [filesOpen, setFilesOpen] = useState(false);
  const [managedFile, setManagedFile] = useState<{ path: string; request: string }>();
  useEffect(() => { setManagedFile(undefined); setFilesOpen(false); }, [openPath, projectId]);
  const openManager = useCallback(() => setFilesOpen(true), []);
  const [history, setHistory] = useState<{ projectId: string; path: string; events?: FileChangeEvent[] }>();
  const etag = useRef<string | undefined>(undefined);

  useEffect(() => {
    const controller = new AbortController();
    etag.current = undefined;
    setFiles([]);
    startVisiblePoll({
      intervalMs: 10_000,
      maxIntervalMs: 60_000,
      signal: controller.signal,
      read: async (signal) => {
        try {
          const answer = await getFileAttributionIfChanged(api, projectId, etag.current, signal);
          if (!answer) return "idle";
          etag.current = answer.etag;
          setFiles(answer.files);
          return answer.files.some((file) => file.state === "working") ? "active" : "idle";
        } catch (caught) {
          if (signal.aborted) return "stop";
          void logCaughtDiagnostic("interface.butler_mode.file_attribution_failed", "Butler mode could not read which chats changed files.", caught, "butler_mode");
          return "idle";
        }
      },
    });
    return () => controller.abort();
  }, [api, projectId]);

  const latestForActive = files.find((file) => file.path === activePath);
  useEffect(() => {
    if (!activePath) { setHistory(undefined); return; }
    const controller = new AbortController();
    setHistory((current) => current?.path === activePath && current.projectId === projectId ? current : { projectId, path: activePath });
    void getFileHistory(api, projectId, activePath, controller.signal).then((events) => {
      setHistory({ projectId, path: activePath, events });
    }).catch((caught: unknown) => {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.file_history_failed", "Butler mode could not read a file's change history.", caught, "butler_mode");
    });
    return () => controller.abort();
    // A new change to the open file (its latest change time moves) reads the history again.
  }, [api, projectId, activePath, latestForActive?.changedAt]);

  const marks = useMemo(() => fileMarks(files), [files]);
  const changeMarks = useMemo(() => history?.events && history.projectId === projectId ? { [history.path]: changeMarksFor(history.events) } : undefined, [history, projectId]);
  const onActiveFileChange = useCallback((path: string | undefined) => setActivePath(path), []);

  return <div className={`${styles.section}${filesOpen ? ` ${styles.managingFiles}` : ""}`}>
    <div className={styles.editor} hidden={filesOpen}>
      <Suspense fallback={<LoadingSurface label="Loading code editor" />}>
        <CodeEditorPanel key={projectId} active={!filesOpen} api={api} engagementId={projectId} editorSessionKey={`butler-mode:${projectId}`} workspacePath={project?.workspacePath} engagementName={project?.name} providers={providers} harnesses={harnesses} initialOpenPath={managedFile?.path ?? openPath} initialOpenRequest={managedFile?.request ?? (openPath ? `butler:${openPath}` : undefined)} onManageFiles={openManager} fileMarks={marks} changeMarks={changeMarks} onActiveFileChange={onActiveFileChange} />
      </Suspense>
    </div>
    {filesOpen && <div className={styles.manager}>
      <WorkspacePanel key={projectId} api={api} engagementId={projectId} engagementName={project?.name ?? "Workspace"} onBackToEditor={() => setFilesOpen(false)} onOpenInEditor={(path) => { setManagedFile({ path, request: String(Date.now()) }); setFilesOpen(false); }} />
    </div>}
  </div>;
}
