import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import DOMPurify from "dompurify";
import { NotebookFileIndexSettings } from "./NotebookFileIndexSettings";
import ReactMarkdown from "react-markdown";
import { ChevronDown, CircleStop, NotebookPen, PackageCheck, Bookmark, Play, Plus, RefreshCw, RotateCcw, Save, Plug, X } from "lucide-react";
import type { ApiClient } from "../api/client";
import { isProjectRuntimeUnavailable } from "../api/projectRuntime";
import type { NotebookCell, NotebookFile, NotebookListing, NotebookRun, NotebookRunEvent, NotebookStatus } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { CodeMirrorSurface } from "./CodeMirrorSurface";
import { useConfirmation } from "./DialogSystem";
import { applyOutputEvents, noOutputs, readableOutputs, type LiveOutputs } from "./notebookOutputs";
import "./notebook.css";

const cellText = (source: string | string[]) => Array.isArray(source) ? source.join("") : source;
const activeRun = (run?: NotebookRun) => run?.status === "queued" || run?.status === "running";

interface LiveRun { nextSequence: number; output: LiveOutputs }

// Unsaved cell text outlives the open notebook, so switching notebooks or tabs never drops it.
const cellDrafts = new Map<string, { text: string; baseline: string | undefined }>();

function logDiagnostic(code: string, message: string, error: unknown): string {
  logCaughtDiagnostic(code, message, error, "notebook");
  return error instanceof Error ? error.message : String(error);
}

// While its cell runs, printed text keeps its newest line in view unless the reader scrolled up.
function PrintedText({ text, running }: { text: string; running: boolean }) {
  const element = useRef<HTMLPreElement>(null);
  const atEnd = useRef(true);
  useLayoutEffect(() => {
    if (running && atEnd.current && element.current) element.current.scrollTop = element.current.scrollHeight;
  }, [running, text]);
  return <pre ref={element} className="notebook-output-text" onScroll={event => {const {scrollHeight, scrollTop, clientHeight} = event.currentTarget; atEnd.current = scrollHeight - scrollTop - clientHeight < 8;}}>{text}</pre>;
}

function Output({ value, running }: { value: Record<string, unknown>; running: boolean }) {
  const kind = String(value.output_type ?? value.kind ?? "");
  const content = (value.content && typeof value.content === "object" ? value.content : value) as Record<string, unknown>;
  if (kind === "stream") return <PrintedText text={String(content.text ?? "")} running={running} />;
  if (kind === "error") return <pre className="notebook-output-error" role="alert">{Array.isArray(content.traceback) ? content.traceback.join("\n") : `${content.ename ?? "Error"}: ${content.evalue ?? ""}`}</pre>;
  const data = content.data && typeof content.data === "object" ? content.data as Record<string, unknown> : {};
  if (typeof data["image/png"] === "string" && data["image/png"].length < 12_000_000) return <img className="notebook-output-image" src={`data:image/png;base64,${data["image/png"]}`} alt="Notebook cell output" />;
  if (typeof data["image/jpeg"] === "string" && data["image/jpeg"].length < 12_000_000) return <img className="notebook-output-image" src={`data:image/jpeg;base64,${data["image/jpeg"]}`} alt="Notebook cell output" />;
  if (typeof data["text/html"] === "string") {
    const safe = DOMPurify.sanitize(data["text/html"], {USE_PROFILES: {html: true}});
    return <iframe className="notebook-html-output" title="Sanitized notebook HTML output" sandbox="" srcDoc={`<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">${safe}`} />;
  }
  const text = data["text/plain"];
  return text !== undefined ? <pre className="notebook-output-text">{Array.isArray(text) ? text.join("") : String(text)}</pre> : null;
}

function Cell({ api, projectId, path, cell, file, run, live, active, onChanged, onStarted, onError }: {
  api: ApiClient; projectId: string; path: string; cell: NotebookCell; file: NotebookFile;
  run?: NotebookRun; live?: LiveOutputs; active: boolean;
  onChanged: (file: NotebookFile) => void; onStarted: (run: NotebookRun) => void; onError: (message: string) => void;
}) {
  const source = cellText(cell.source);
  const draftKey = JSON.stringify([projectId, path, cell.id]);
  const [kept] = useState(() => cellDrafts.get(draftKey));
  const [draft, setDraft] = useState(kept?.text ?? source);
  const [dirty, setDirty] = useState(kept !== undefined);
  // The text on screen now, for a save that started before it was typed.
  const latest = useRef(draft);
  latest.current = draft;
  // Set as text is typed; `dirty` follows only with the next render.
  const typed = useRef(dirty);
  const [saving, setSaving] = useState(false);
  const [preview, setPreview] = useState(cell.cell_type === "markdown");
  const [baseline, setBaseline] = useState(kept ? kept.baseline : file.cell_revisions[cell.id]);
  const shown = useRef({source, revision: file.cell_revisions[cell.id]});
  const changedElsewhere = dirty && baseline !== file.cell_revisions[cell.id];
  useEffect(() => {
    if (dirty) {
      if (latest.current !== source) return;
      // Core already holds this text, such as a save that finished after the notebook closed.
      cellDrafts.delete(draftKey);
      typed.current = false;
      setDirty(false);
    }
    if (!dirty && typed.current) return;
    // Without a change in Core there is nothing to show, and text typed since the last paint must stay.
    const revision = file.cell_revisions[cell.id];
    if (!dirty && shown.current.source === source && shown.current.revision === revision) return;
    shown.current = {source, revision};
    setDraft(source); setBaseline(revision);
  }, [source, file.cell_revisions, cell.id, dirty, draftKey]);

  const edit = (value: string) => {
    latest.current = value;
    typed.current = value !== source;
    setDraft(value); setDirty(value !== source);
    if (value !== source) cellDrafts.set(draftKey, { text: value, baseline }); else cellDrafts.delete(draftKey);
  };

  const save = async (): Promise<boolean> => {
    if (!dirty) return true;
    if (changedElsewhere) { onError("This cell changed in another tab or by an agent. Review it before replacing your draft."); return false; }
    setSaving(true);
    try {
      const next = await api.saveNotebookCell(projectId, {path, cellId: cell.id, source: draft, cellType: cell.cell_type, expectedSourceHash: baseline});
      const revision = next.cell_revisions[cell.id];
      // Text typed while Core saved stays as an unsaved edit of the saved cell.
      const typedSince = latest.current !== draft;
      if (typedSince) cellDrafts.set(draftKey, { text: latest.current, baseline: revision });
      else if (cellDrafts.get(draftKey)?.text === draft) cellDrafts.delete(draftKey);
      typed.current = typedSince;
      setDirty(typedSince);
      setBaseline(revision);
      onChanged(next);
      return true;
    } catch (error) { onError(logDiagnostic("interface.notebook.cell_save_failed", "Notebook cell could not be saved.", error)); return false; }
    finally { setSaving(false); }
  };
  const execute = async () => {
    if (!await save()) return;
    try { onStarted(await api.runNotebookCell(projectId, path, cell.id)); }
    catch (error) { onError(logDiagnostic("interface.notebook.cell_run_failed", "Notebook cell could not start.", error)); }
  };
  const [interruptSent, setInterruptSent] = useState("");
  const showLive = activeRun(run) && live?.started;
  const received = showLive ? live.outputs : cell.outputs;
  const outputs = useMemo(() => readableOutputs((received ?? []) as Record<string, unknown>[]), [received]);
  return <section className={`notebook-cell ${cell.cell_type}`} aria-label={`${cell.cell_type === "code" ? "Code" : "Markdown"} cell`}>
    <div className="notebook-cell-toolbar">
      <span>{cell.cell_type === "code" ? `In [${cell.execution_count ?? " "}]` : "Markdown"}</span>
      {cell.cell_type === "markdown" && <button type="button" className="button quiet" onClick={() => setPreview(value => !value)}>{preview ? "Edit" : "Preview"}</button>}
      {dirty && <button className="icon-button subtle" type="button" aria-label="Save cell" title="Save cell" disabled={saving || changedElsewhere} onClick={() => void save()}><Save size={16} /></button>}
      {cell.cell_type === "code" && (activeRun(run)
        ? <button className="icon-button subtle" type="button" aria-label="Interrupt cell" title="Interrupt cell" onClick={() => {if (run) void api.interruptNotebookRun(projectId, run.id).then(() => setInterruptSent(run.id), error => onError(logDiagnostic("interface.notebook.interrupt_failed", "Notebook cell could not be interrupted.", error)));}}><CircleStop size={16} /></button>
        : <button className="icon-button subtle" type="button" aria-label="Run cell" title="Run cell" aria-disabled={saving} onClick={() => {if (!saving) void execute();}}><Play size={16} /></button>)}
      {run && <span className={`notebook-run-status ${run.status}`} role="status">{run.status}</span>}
    </div>
    {changedElsewhere && <p className="notebook-cell-conflict" role="alert">Cell changed elsewhere. Your draft is kept here; copy it before reloading.</p>}
    {cell.cell_type === "markdown" && preview
      ? <div className="notebook-markdown"><ReactMarkdown>{draft}</ReactMarkdown></div>
      : <CodeMirrorSurface active={active} ariaLabel={`${cell.cell_type} cell editor`} filePath={`${path}.${cell.cell_type === "code" ? "py" : "md"}`} value={draft} onChange={edit} onCursorChange={() => undefined} onSave={() => void save()} minimap={false} stickyScroll={false} />}
    {outputs.length > 0 && <div className="notebook-outputs" aria-live={showLive ? "off" : "polite"}>{outputs.map((output, index) => <Output key={index} value={output} running={Boolean(showLive)} />)}</div>}
    {showLive && live.omitted > 0 && <p className="notebook-run-note" role="status">{live.omitted === 1 ? "1 output is" : `${live.omitted} outputs are`} not shown: this cell reached the 20 MB notebook limit.</p>}
    {run?.status === "running" && interruptSent === run.id && <p className="notebook-run-note" role="status">Interrupt sent. The cell is still running; if it does not stop, Restart ends it.</p>}
    {run && !activeRun(run) && run.detail && (run.status === "failed"
      ? <p className="notebook-cell-conflict" role="alert">{run.detail}</p>
      : <p className="notebook-run-note" role="status">{run.detail}</p>)}
  </section>;
}

// `after` is the sequence these events directly follow. Events that would leave
// a gap (a read that began before this state was reset) are dropped; the next
// refresh reads them again from the current cursor.
function withRunEvents(live: Record<string, LiveRun>, run: NotebookRun, after: number, events: NotebookRunEvent[]): Record<string, LiveRun> {
  const current = live[run.id] ?? {nextSequence: 0, output: noOutputs};
  const cursor = current.nextSequence;
  const fresh = events.filter(event => event.sequence > cursor);
  if (after > cursor || !fresh.length) return live;
  return {...live, [run.id]: {nextSequence: fresh[fresh.length - 1].sequence, output: applyOutputEvents(current.output, fresh)}};
}

export function NotebookPanel({api, projectId, active, path, onPathChange, pinnedPath, onPin, onProjectSettings}: {
  api: ApiClient; projectId: string; active: boolean; path?: string;
  onPathChange: (path: string) => void; pinnedPath?: string; onPin?: (path: string | null) => Promise<void>;
  onProjectSettings: () => void;
}) {
  const confirm = useConfirmation();
  const [status, setStatus] = useState<NotebookStatus>();
  const [list, setList] = useState<NotebookListing[]>([]);
  const [file, setFile] = useState<NotebookFile>();
  const [runs, setRuns] = useState<NotebookRun[]>([]);
  const [live, setLive] = useState<Record<string, LiveRun>>({});
  const [newPath, setNewPath] = useState("");
  const [packageName, setPackageName] = useState("");
  const [packageLookup, setPackageLookup] = useState<{name: string; version: string; summary: string} | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  // A failed background read; the next one that works clears it.
  const [readError, setReadError] = useState("");
  const [notice, setNotice] = useState("");
  const [listing, setListing] = useState(false);
  const [indexOpen, setIndexOpen] = useState(false);
  const currentProject = useRef(projectId);
  const currentPath = useRef(path);
  const inventoryInFlight = useRef<{projectId: string; promise: Promise<void>} | null>(null);
  const detailsInFlight = useRef<{key: string; promise: Promise<void>} | null>(null);
  currentProject.current = projectId;
  currentPath.current = path;
  const currentLive = useRef(live);
  currentLive.current = live;
  // The file on screen; another project or path starts without one.
  const currentFile = useRef(file);
  currentFile.current = file;
  useEffect(() => { currentFile.current = undefined; }, [projectId, path]);

  const refreshInventory = useCallback((force = false): Promise<void> => {
    if (inventoryInFlight.current?.projectId === projectId) return inventoryInFlight.current.promise;
    setListing(true);
    const promise = api.listNotebooks(projectId, force).then(nextList => {
      if (currentProject.current !== projectId) return;
      setList(nextList);
      if (!currentPath.current && nextList.length) onPathChange(nextList[0].path);
    }).finally(() => {
      if (inventoryInFlight.current?.promise === promise) inventoryInFlight.current = null;
      if (currentProject.current === projectId) setListing(false);
    });
    inventoryInFlight.current = {projectId, promise};
    return promise;
  }, [api, projectId, onPathChange]);

  const refreshDetails = useCallback((): Promise<void> => {
    if (!path) { setFile(undefined); setRuns([]); return Promise.resolve(); }
    const key = `${projectId}:${path}`;
    if (detailsInFlight.current?.key === key) return detailsInFlight.current.promise;
    const promise = (async () => {
      const known = currentFile.current;
      const [nextFile, nextRuns] = await Promise.all([api.readNotebook(projectId, path, known), api.listNotebookRuns(projectId, path)]);
      if (currentProject.current !== projectId || currentPath.current !== path) return;
      if (nextFile !== known) setFile(nextFile);
      setRuns(nextRuns);
      const active = nextRuns.filter(activeRun);
      if (active.length) {
        const reads = await Promise.all(active.map(async run => {
          const after = currentLive.current[run.id]?.nextSequence ?? 0;
          return {run, after, events: (await api.readNotebookRun(projectId, run.id, after)).events};
        }));
        if (currentProject.current === projectId && currentPath.current === path) setLive(previous => reads.reduce((next, read) => withRunEvents(next, read.run, read.after, read.events), previous));
      }
    })().finally(() => {
      if (detailsInFlight.current?.promise === promise) detailsInFlight.current = null;
    });
    detailsInFlight.current = {key, promise};
    return promise;
  }, [api, projectId, path]);

  const refresh = useCallback(async () => {
    const results = await Promise.allSettled([
      api.notebookStatus(projectId).then(nextStatus => {if (currentProject.current === projectId) setStatus(nextStatus);}),
      refreshInventory(true),
      refreshDetails(),
    ]);
    const failure = results.find(result => result.status === "rejected");
    if (failure?.status === "rejected") throw failure.reason;
  }, [api, projectId, refreshInventory, refreshDetails]);

  const [awaitingProject, setAwaitingProject] = useState(false);
  const readFailed = useCallback((code: string, message: string, err: unknown) => {
    // diagnostic-expected: the workbench says that the project is starting, and these reads repeat.
    if (isProjectRuntimeUnavailable(err)) { setAwaitingProject(true); return; }
    setReadError(logDiagnostic(code, message, err));
  }, []);
  useEffect(() => {
    if (!active) return;
    let current = true;
    const read = () => {
      void api.notebookStatus(projectId).then(nextStatus => {if (current) { setStatus(nextStatus); setAwaitingProject(false); }}).catch(err => {
        // diagnostic-expected: readFailed records it, unless the project is only starting.
        if (current) readFailed("interface.notebook.status_failed", "Notebook status could not be loaded.", err);
      });
      void refreshInventory().catch(err => {
        // diagnostic-expected: the workbench says that the project is starting, and this read repeats.
        if (!current || isProjectRuntimeUnavailable(err)) return;
        setError(logDiagnostic("interface.notebook.list_failed", "Notebooks could not be listed.", err));
      });
    };
    read();
    const timer = awaitingProject ? window.setInterval(read, 1400) : undefined;
    return () => {current = false; window.clearInterval(timer);};
  }, [active, api, projectId, refreshInventory, readFailed, awaitingProject]);
  useEffect(() => { setList([]); setStatus(undefined); }, [projectId]);
  useEffect(() => { setFile(undefined); setRuns([]); setLive({}); setReadError(""); }, [projectId, path]);
  useEffect(() => { if (!active) return; void refreshDetails().then(() => setReadError(""), err => readFailed("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)); }, [active, readFailed, refreshDetails]);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => { void refreshDetails().then(() => setReadError(""), err => readFailed("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)); }, runs.some(activeRun) ? 450 : 1400);
    return () => window.clearInterval(timer);
  }, [active, readFailed, refreshDetails, runs]);

  const activeRunIds = runs.filter(activeRun).map(run => run.id).join(",");
  useEffect(() => {
    if (!active || !path || !activeRunIds) return;
    const controllers = runs.filter(activeRun).map(run => {
      const controller = new AbortController();
      const start = live[run.id]?.nextSequence ?? 0;
      let received = start;
      void api.watchNotebookRun(projectId, run.id, start, event => {
        const after = received;
        received = event.sequence;
        setLive(previous => withRunEvents(previous, run, after, [event]));
        if (event.event_type === "notebook.completed") {
          const result = String(event.payload.status);
          const status: NotebookRun["status"] = result === "succeeded" || result === "interrupted" ? result : "failed";
          const detail = typeof event.payload.detail === "string" ? event.payload.detail : "";
          setRuns(current => current.map(item => item.id === run.id ? {...item, status, detail} : item));
          void api.readNotebook(projectId, path).then(setFile).catch(err => setError(logDiagnostic("interface.notebook.result_load_failed", "Notebook results could not be loaded.", err)));
        }
      }, controller.signal).catch(error => {
        // diagnostic-expected: readFailed records it. The periodic read keeps showing the output, so its next success clears this.
        if (!controller.signal.aborted) readFailed("interface.notebook.events_failed", "Live notebook events stopped.", error);
      });
      return controller;
    });
    return () => controllers.forEach(controller => controller.abort());
  }, [active, activeRunIds, api, path, projectId, readFailed]);

  const create = async () => {
    const name = newPath.trim().endsWith(".ipynb") ? newPath.trim() : `${newPath.trim()}.ipynb`;
    if (!newPath.trim()) return;
    setBusy("create"); setError("");
    try { const next = await api.createNotebook(projectId, name); setNewPath(""); setFile(next); currentPath.current = name; onPathChange(name); void refreshInventory(true).catch(err => setError(logDiagnostic("interface.notebook.list_failed", "Notebooks could not be listed.", err))); }
    catch (err) { setError(logDiagnostic("interface.notebook.create_failed", "Notebook could not be created.", err)); }
    finally { setBusy(""); }
  };
  const add = async (type: "code" | "markdown") => {
    if (!file || !path) return;
    setBusy("add"); setError("");
    try { setFile(await api.saveNotebookCell(projectId, {path, source: "", cellType: type, expectedRevision: file.revision})); }
    catch (err) { setError(logDiagnostic("interface.notebook.cell_add_failed", "Notebook cell could not be added.", err)); }
    finally { setBusy(""); }
  };
  const restart = async () => {
    if (!path) return;
    const endCells = runs.some(activeRun);
    if (endCells && !await confirm({
      title: "Restart the kernel?",
      message: "This ends the running cell and skips queued cells. The ended cell may already have had effects. Variables are cleared.",
      confirmLabel: "End cell and restart",
      tone: "danger",
    })) return;
    if (currentProject.current !== projectId || currentPath.current !== path) return;
    setBusy("restart"); setError(""); setNotice("");
    try {
      const result = await api.restartNotebookKernel(projectId, path, endCells);
      setNotice(result.restarted ? "Kernel restarted; variables were cleared." : "No active kernel; one will start when you run a cell.");
    } catch (err) { setError(logDiagnostic("interface.notebook.restart_failed", "Notebook kernel could not be restarted.", err)); }
    finally { setBusy(""); }
    if (endCells) void refreshDetails().catch(err => setError(logDiagnostic("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)));
  };
  const install = async () => {
    if (!path || !packageName.trim()) return;
    setBusy("package"); setError(""); setNotice("");
    try { const result = await api.installNotebookPackage(projectId, path, packageName.trim()); setNotice(`${result.requirement} installed. Restart the kernel if it was already running.`); setPackageName(""); }
    catch (err) { setError(logDiagnostic("interface.notebook.package_install_failed", "Notebook package could not be installed.", err)); }
    finally { setBusy(""); }
  };
  const searchPackage = async () => {
    if (!path || !packageName.trim()) return;
    setBusy("package-search"); setError(""); setPackageLookup(null);
    try { setPackageLookup(await api.searchNotebookPackage(projectId, path, packageName.trim())); }
    catch (err) { setError(logDiagnostic("interface.notebook.package_search_failed", "Notebook package could not be found.", err)); }
    finally { setBusy(""); }
  };
  const latestRun = (id: string) => runs.find(run => run.cell_id === id);

  return <section className="notebook-panel" aria-label="Project notebook" tabIndex={0}>
    <header className="notebook-header"><div><NotebookPen size={18} /><strong>Notebook</strong>{status && <small>{status.executionMode === "host" ? "Host" : "Docker"} Python</small>}</div><button className="icon-button subtle" type="button" aria-label="Refresh notebook" title="Refresh notebook" onClick={() => void refresh().catch(err => setError(logDiagnostic("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)))}><RefreshCw size={16} /></button></header>
    {(error || readError) && <p className="notebook-error" role="alert">{error || readError} <button className="button quiet" type="button" onClick={() => {setError(""); setReadError(""); void refresh().catch(err => setError(logDiagnostic("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)));}}>Retry</button></p>}
    {notice && <p className="notebook-notice" role="status">{notice}<button className="icon-button subtle" type="button" aria-label="Dismiss notice" onClick={() => setNotice("")}><X size={14} /></button></p>}
    <details className="notebook-index-control" onToggle={event => setIndexOpen(event.currentTarget.open)}><summary>File index</summary>{indexOpen && <NotebookFileIndexSettings key={projectId} api={api} projectId={projectId} listing={listing} onChanged={() => {void refreshInventory(true).catch(err => setError(logDiagnostic("interface.notebook.list_failed", "Notebooks could not be listed.", err)));}} />}</details>
    {status?.consentRequired && <div className="notebook-consent"><Plug size={17} /><span>Host execution needs one-time project approval.</span><button className="button secondary" type="button" onClick={onProjectSettings}>Review Host access</button></div>}
    <div className="notebook-filebar"><label>Notebook
      <span className="notebook-picker">
        <select value={path ?? ""} onChange={event => onPathChange(event.target.value)}>
          <option value="">{listing ? "Finding notebooks…" : "Choose a notebook"}</option>
          {path && !list.some(item => item.path === path) && <option value={path}>{path}</option>}
          {list.map(item => <option key={item.path} value={item.path}>{item.path}</option>)}
        </select>
        <ChevronDown size={14} aria-hidden="true" />
      </span>
    </label>{path && onPin && <button className="icon-button subtle" type="button" aria-label={pinnedPath === path ? "Unpin notebook from chat" : "Pin notebook beside chat"} title={pinnedPath === path ? "Unpin from chat" : "Pin beside chat"} onClick={() => void onPin(pinnedPath === path ? null : path).catch(err => setError(logDiagnostic("interface.notebook.pin_failed", "Notebook could not be pinned beside chat.", err)))}><Bookmark size={16} fill={pinnedPath === path ? "currentColor" : "none"} /></button>}</div>
    <form className="notebook-create" onSubmit={event => {event.preventDefault(); void create();}}><input aria-label="New notebook name" placeholder="New notebook name" value={newPath} onChange={event => setNewPath(event.target.value)} /><button className="icon-button subtle" type="submit" disabled={!newPath.trim() || busy === "create"} aria-label="Create notebook" title="Create notebook"><Plus size={17} /></button></form>
    {file && path && file.path === path ? <div className="notebook-body"><div className="notebook-actions"><button className="button quiet" type="button" disabled={Boolean(busy)} onClick={() => void add("code")}><Plus size={15} /> Code</button><button className="button quiet" type="button" disabled={Boolean(busy)} onClick={() => void add("markdown")}><Plus size={15} /> Markdown</button><button className="button quiet" type="button" disabled={Boolean(busy)} onClick={() => void restart()}><RotateCcw size={15} /> {busy === "restart" ? "Restarting…" : "Restart"}</button></div>
      {file.document.cells.length ? file.document.cells.map(cell => <Cell key={`${path}:${cell.id}`} api={api} projectId={projectId} path={path} cell={cell} file={file} run={latestRun(cell.id)} live={live[latestRun(cell.id)?.id ?? ""]?.output} active={active} onChanged={next => {if (currentProject.current === projectId && currentPath.current === path) setFile(next);}} onStarted={run => {setRuns(current => [run, ...current]); void refreshDetails().catch(err => setError(logDiagnostic("interface.notebook.refresh_failed", "Notebook could not be refreshed.", err)));}} onError={setError} />) : <div className="notebook-empty"><strong>Empty notebook</strong><p>Add a code cell to try Python.</p><button className="button primary" type="button" onClick={() => void add("code")}><Plus size={15} /> Add code cell</button></div>}
      <form className="notebook-packages" onSubmit={event => {event.preventDefault(); void searchPackage();}}><label>Project Python packages<input value={packageName} onChange={event => {setPackageName(event.target.value); setPackageLookup(null);}} placeholder="Exact package name, for example numpy" /></label><button className="button quiet" type="submit" disabled={!packageName.trim() || Boolean(busy)}>{busy === "package-search" ? "Finding…" : "Find"}</button><button className="button secondary" type="button" onClick={() => void install()} disabled={!packageName.trim() || Boolean(busy)}><PackageCheck size={15} /> {busy === "package" ? "Installing…" : "Install"}</button>{packageLookup && <p className="notebook-package-result" role="status"><strong>{packageLookup.name} {packageLookup.version}</strong>{packageLookup.summary && <span>{packageLookup.summary}</span>}</p>}</form>
    </div> : path ? <div className="notebook-empty" role="status"><strong>{readError ? `${path} is not loaded` : `Opening ${path}…`}</strong></div> : <div className="notebook-empty"><strong>No notebook open</strong><p>Create a Python notebook or choose one from this project.</p></div>}
  </section>;
}
