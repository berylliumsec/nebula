import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft, ChevronRight, File, Folder } from "lucide-react";
import type { ApiClient } from "../api/client";
import type { WorkspaceEntry, WorkspacePreview } from "../api/types";
import { boardElapsed } from "../api/butlerBoard";
import { getFileAttributionIfChanged, getFileHistory, type FileAttribution, type FileChangeEvent } from "../api/fileAttribution";
import { logCaughtDiagnostic } from "../diagnostics";
import styles from "./ButlerPhoneFiles.module.css";

function parentOf(path: string): string {
  const index = path.lastIndexOf("/");
  return index > 0 ? path.slice(0, index) : "";
}

/**
 * Code & files in the iPhone app: the project's folders, then one file to read.
 * Read-only: editing stays in full Nebula. Core owns the files and who changed
 * them; the URL's ``file`` (from a brief) opens that file directly.
 */
export function ButlerPhoneFiles({ api, projectId, projectPicker, openPath, onOpenPath, onOpenBrief, onAskAbout }: {
  api: ApiClient;
  projectId: string;
  projectPicker: React.ReactNode;
  /** The file open now; its folder is listed when it is closed. */
  openPath?: string;
  onOpenPath: (path: string | undefined) => void;
  onOpenBrief: (sessionId: string) => void;
  onAskAbout: (path: string) => void;
}) {
  const [folder, setFolder] = useState(() => openPath ? parentOf(openPath) : "");
  const [listing, setListing] = useState<{ path: string; entries?: WorkspaceEntry[]; nextOffset?: number; error?: string; loadingMore?: boolean }>({ path: folder });
  const [preview, setPreview] = useState<{ path: string; value?: WorkspacePreview; error?: string }>();
  const [history, setHistory] = useState<{ path: string; events?: FileChangeEvent[]; error?: string }>();
  const [changes, setChanges] = useState<FileAttribution[]>([]);
  const clock = useRef(Date.now());
  // Counts folder reads, so a later page joins only the listing it was asked for.
  const listingRead = useRef(0);

  useEffect(() => { setFolder(""); }, [projectId]);
  // A file opened from a brief lists its own folder once it is closed.
  useEffect(() => { if (openPath) setFolder(parentOf(openPath)); }, [openPath]);

  useEffect(() => {
    const controller = new AbortController();
    void getFileAttributionIfChanged(api, projectId, undefined, controller.signal).then((answer) => {
      if (answer) setChanges(answer.files);
    }).catch((caught: unknown) => {
      if (!controller.signal.aborted) void logCaughtDiagnostic("interface.butler_mode.phone_file_attribution_failed", "Butler mode could not read which chats changed files.", caught, "butler_mode");
    });
    return () => controller.abort();
  }, [api, projectId]);

  useEffect(() => {
    listingRead.current += 1;
    if (openPath) return;
    const controller = new AbortController();
    clock.current = Date.now();
    setListing({ path: folder });
    api.listWorkspace(projectId, folder, 0, controller.signal).then((value) => {
      setListing({ path: folder, entries: value.entries, nextOffset: value.nextOffset });
    }).catch((caught: unknown) => {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.phone_files_list_failed", "Butler mode could not list a project folder.", caught, "butler_mode");
      setListing({ path: folder, error: caught instanceof Error ? caught.message : "Core could not list this folder." });
    });
    return () => controller.abort();
  }, [api, projectId, folder, openPath]);

  useEffect(() => {
    if (!openPath) { setPreview(undefined); setHistory(undefined); return; }
    const controller = new AbortController();
    clock.current = Date.now();
    setPreview({ path: openPath });
    setHistory({ path: openPath });
    api.previewWorkspaceFile(projectId, openPath, controller.signal).then((value) => setPreview({ path: openPath, value })).catch((caught: unknown) => {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.phone_file_preview_failed", "Butler mode could not read a project file.", caught, "butler_mode");
      setPreview({ path: openPath, error: caught instanceof Error ? caught.message : "Core could not read this file." });
    });
    getFileHistory(api, projectId, openPath, controller.signal).then((events) => setHistory({ path: openPath, events })).catch((caught: unknown) => {
      if (controller.signal.aborted) return;
      void logCaughtDiagnostic("interface.butler_mode.file_history_failed", "Butler mode could not read a file's change history.", caught, "butler_mode");
      setHistory({ path: openPath, error: caught instanceof Error ? caught.message : "Core could not read this file's history." });
    });
    return () => controller.abort();
  }, [api, projectId, openPath]);

  const loadMore = async () => {
    if (listing.nextOffset === undefined || listing.loadingMore) return;
    const requested = listing.path;
    const read = listingRead.current;
    setListing((current) => ({ ...current, loadingMore: true }));
    try {
      const value = await api.listWorkspace(projectId, requested, listing.nextOffset);
      // The operator may have opened another folder or project meanwhile: keep that one.
      if (read !== listingRead.current) return;
      setListing((current) => ({ path: requested, entries: [...(current.entries ?? []), ...value.entries], nextOffset: value.nextOffset }));
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_mode.phone_files_list_failed", "Butler mode could not list a project folder.", caught, "butler_mode");
      if (read === listingRead.current) setListing((current) => ({ ...current, loadingMore: false, error: caught instanceof Error ? caught.message : "Core could not list this folder." }));
    }
  };

  const changedBy = useMemo(() => new Map(changes.map((change) => [change.path, change])), [changes]);
  // A final newline ends the last line; it does not start another.
  const lines = useMemo(() => preview?.value ? preview.value.text.replace(/\n$/, "").split("\n") : [], [preview?.value]);

  if (openPath) {
    const latest = history?.events?.[0];
    return <section className={styles.files} aria-label={`File ${openPath}`}>
      <header className={styles.head}>
        <button type="button" className={styles.back} aria-label="Back to folder" title="Back to folder" onClick={() => onOpenPath(undefined)}><ArrowLeft size={18} aria-hidden="true" /></button>
        <h2 title={openPath}>{openPath.split("/").pop()}</h2>
      </header>
      <p className={styles.where}><span className={styles.mono}>{parentOf(openPath) || "/"}</span>{preview?.value ? ` · ${lines.length.toLocaleString()} ${lines.length === 1 ? "line" : "lines"}${preview.value.truncated ? " shown" : ""}` : ""}</p>
      <div className={styles.code} role="region" aria-label={`${openPath} contents`} tabIndex={0}>
        {!preview?.value && !preview?.error && <p className={styles.muted} role="status">Reading the file…</p>}
        {preview?.error && <p className={styles.error} role="alert">{preview.error}</p>}
        {preview?.value && <ol className={styles.lines}>{lines.map((line, index) => <li key={index}><span aria-hidden="true">{index + 1}</span><code>{line || " "}</code></li>)}</ol>}
        {preview?.value?.truncated && <p className={styles.muted}>This file is longer than the phone shows. Open it in full Nebula to read the rest.</p>}
      </div>
      <details className={styles.who}>
        <summary>Who changed this file{latest ? <span className={styles.muted}> · {latest.sessionTitle}, {boardElapsed(latest.at, clock.current) ?? "just now"} ago</span> : null}</summary>
        {history?.error && <p className={styles.error} role="alert">{history.error}</p>}
        {history?.events?.length === 0 && <p className={styles.muted}>No chat changed this file in the last 30 days.</p>}
        <ol>{history?.events?.slice(0, 8).map((event, index) => <li key={`${event.sessionId}:${event.turnId ?? index}:${event.at}`}>
          <span>{event.sessionTitle}{event.turnIndex ? ` · turn ${event.turnIndex}` : ""} <span className={styles.muted}>{event.kind === "created" ? "created it" : event.kind === "deleted" ? "deleted it" : "changed it"}</span></span>
          <button type="button" className={styles.link} onClick={() => onOpenBrief(event.sessionId)}>Open brief</button>
        </li>)}</ol>
      </details>
      <footer className={styles.actions}>
        {latest && <button type="button" className={styles.secondary} onClick={() => onOpenBrief(latest.sessionId)}>Open brief</button>}
        <button type="button" className={styles.primary} onClick={() => onAskAbout(openPath)}>Ask Butler</button>
      </footer>
    </section>;
  }

  const crumbs = folder ? folder.split("/") : [];
  return <section className={styles.files} aria-label="Code & files">
    <header className={styles.head}><h2>Code & files</h2></header>
    <div className={styles.picker}>{projectPicker}</div>
    <nav className={styles.crumbs} aria-label="Folder">
      <button type="button" className={styles.crumb} aria-current={!folder ? "page" : undefined} onClick={() => setFolder("")}>workspace</button>
      {crumbs.map((name, index) => <span key={index}>/ <button type="button" className={styles.crumb} aria-current={index === crumbs.length - 1 ? "page" : undefined} onClick={() => setFolder(crumbs.slice(0, index + 1).join("/"))}>{name}</button></span>)}
    </nav>
    {listing.error && <p className={styles.error} role="alert">{listing.error}</p>}
    {!listing.entries && !listing.error && <p className={styles.muted} role="status">Listing files…</p>}
    {listing.entries?.length === 0 && <p className={styles.muted}>This folder is empty.</p>}
    {listing.entries && <ul className={styles.list}>
      {folder && <li><button type="button" className={styles.row} onClick={() => setFolder(parentOf(folder))}><Folder size={16} aria-hidden="true" /><span className={styles.name}>..</span></button></li>}
      {listing.entries.map((entry) => {
        const change = changedBy.get(entry.path);
        const directory = entry.kind === "directory";
        return <li key={entry.path}><button type="button" className={styles.row} onClick={() => directory ? setFolder(entry.path) : onOpenPath(entry.path)}>
          {directory ? <Folder size={16} aria-hidden="true" /> : <File size={16} aria-hidden="true" />}
          <span className={styles.name}><span className={styles.mono}>{entry.name}</span>
            {change && <small className={styles.muted}><i className={styles.dot} data-state={change.state} aria-hidden="true" />{change.sessionTitle} · {boardElapsed(change.changedAt, clock.current) ?? "just now"} ago</small>}
          </span>
          <ChevronRight size={16} aria-hidden="true" />
        </button></li>;
      })}
    </ul>}
    {listing.nextOffset !== undefined && <button type="button" className={styles.link} disabled={listing.loadingMore} onClick={() => void loadMore()}>{listing.loadingMore ? "Loading…" : "Show more files"}</button>}
  </section>;
}
