import { useEffect, useRef, useState } from "react";
import type { DebugProtocol } from "@vscode/debugprotocol";
import {
  Bug,
  ChevronRight,
  CircleStop,
  LoaderCircle,
  MessageSquareText,
  Pause,
  Play,
  RotateCcw,
  StepForward,
  X,
} from "lucide-react";
import type { ApiClient } from "../api/client";
import type { DebugSessionStart, WorkspaceDebugConfiguration } from "../api/types";
import { DebugTransport, type DebugTransportState } from "../api/debugger";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { InlineValidationNotice } from "./InlineValidationNotice";

interface EditorDebuggerPanelProps {
  api: ApiClient;
  engagementId: string;
  path: string;
  expectedSha256?: string;
  dirty: boolean;
  /** Breakpoint lines by workspace path; a session keeps using its own file's. */
  breakpoints: Record<string, number[]>;
  cursorLine: number;
  onToggleBreakpoint(line: number): void;
  onReveal(line: number, path: string): void;
  onUseWithAssistant?(context: DebugSnapshotContext): void;
  onClose(): void;
}

export interface DebugSnapshotContext {
  text: string;
  sourceKind: "debug_snapshot";
  sourceId: string;
  sourceLabel: string;
  truncated: boolean;
}

interface VariableGroup {
  name: string;
  variables: DebugProtocol.Variable[];
}

interface DebugSnapshotInput {
  sessionId: string;
  path: string;
  sourceSha256: string;
  imageDigest: string;
  state: string;
  stack: DebugProtocol.StackFrame[];
  variables: VariableGroup[];
  output: string[];
}

/** The file a session was launched from. It stays the same when the editor tab changes. */
interface DebugSource {
  path: string;
  sha256: string;
  arguments: string[];
}

/** One launch. Callbacks and replies from any other launch are ignored. */
interface DebugLaunch {
  source?: DebugSource;
  threadId?: number;
  configured: boolean;
  inspection: number;
  sentBreakpoints?: string;
}

const NO_BREAKPOINTS: number[] = [];

/** The workspace file a frame belongs to; undefined for library and generated code. */
const frameWorkspacePath = (frame: DebugProtocol.StackFrame) =>
  frame.source?.path?.startsWith("/workspace/") ? frame.source.path.slice("/workspace/".length) : undefined;

const clipSnapshotText = (value: string, limit: number) =>
  value.length > limit ? `${value.slice(0, limit)}\u2026` : value;

export function buildDebugSnapshot(input: DebugSnapshotInput): DebugSnapshotContext {
  const joinedOutput = input.output.join("");
  let truncated = joinedOutput.length > 10_000
    || input.stack.length > 50
    || input.variables.length > 8
    || input.variables.some((group) => group.variables.length > 100);
  const snapshot = {
    schema: "nebula.debug-snapshot/v1",
    source: {
      path: clipSnapshotText(input.path, 4096),
      sha256: clipSnapshotText(input.sourceSha256, 128),
    },
    runtime: {
      imageDigest: clipSnapshotText(input.imageDigest, 256),
      workspaceAccess: "read-only",
      networkAccess: "none",
    },
    session: {
      id: clipSnapshotText(input.sessionId, 256),
      state: clipSnapshotText(input.state, 64),
    },
    stack: input.stack.slice(0, 50).map((frame) => ({
      name: clipSnapshotText(frame.name, 512),
      path: clipSnapshotText(frame.source?.path?.replace("/workspace/", "") ?? "", 4096),
      line: frame.line,
      column: frame.column,
    })),
    variables: input.variables.slice(0, 8).map((group) => ({
      scope: clipSnapshotText(group.name, 256),
      values: group.variables.slice(0, 100).map((variable) => ({
        name: clipSnapshotText(variable.name, 256),
        type: clipSnapshotText(variable.type ?? "", 256),
        value: clipSnapshotText(variable.value, 1000),
      })),
    })),
    output: joinedOutput.slice(-10_000),
  };
  let text = JSON.stringify(snapshot, null, 2);
  if (text.length > 65_536) {
    truncated = true;
    text = JSON.stringify({
      ...snapshot,
      stack: snapshot.stack.slice(0, 10).map((frame) => ({
        ...frame,
        name: clipSnapshotText(frame.name, 256),
        path: clipSnapshotText(frame.path, 512),
      })),
      variables: [],
      output: snapshot.output.slice(-4000),
      truncationReason: "Snapshot exceeded the 64 KiB assistant-context limit; variables were omitted.",
    }, null, 2);
  }
  return {
    text,
    sourceKind: "debug_snapshot",
    sourceId: input.sessionId,
    sourceLabel: `Debugger: ${input.path}`,
    truncated,
  };
}

export function EditorDebuggerPanel({
  api,
  engagementId,
  path,
  expectedSha256,
  dirty,
  breakpoints,
  cursorLine,
  onToggleBreakpoint,
  onReveal,
  onUseWithAssistant,
  onClose,
}: EditorDebuggerPanelProps) {
  const transportRef = useRef<DebugTransport | undefined>(undefined);
  const launchRef = useRef<DebugLaunch>({ configured: false, inspection: 0 });
  const breakpointsRef = useRef(breakpoints);
  breakpointsRef.current = breakpoints;
  const openFileRef = useRef({ path, onReveal });
  openFileRef.current = { path, onReveal };
  const [source, setSource] = useState<DebugSource>();
  const [pausing, setPausing] = useState(false);
  const [state, setState] = useState<
    DebugTransportState | "idle" | "running" | "stopped" | "ended"
  >("idle");
  const [error, setError] = useState<string>();
  const [argumentText, setArgumentText] = useState("[]");
  const [argumentsError, setArgumentsError] = useState<string>();
  const [stack, setStack] = useState<DebugProtocol.StackFrame[]>([]);
  const [variables, setVariables] = useState<VariableGroup[]>([]);
  const [output, setOutput] = useState<string[]>([]);
  const [evaluated, setEvaluated] = useState("");
  const [expression, setExpression] = useState("");
  const [sessionDetail, setSessionDetail] = useState<{
    id: string;
    digest: string;
    expiresAt: string;
  }>();
  const [profiles, setProfiles] = useState<WorkspaceDebugConfiguration[]>([]);
  const [selectedProfile, setSelectedProfile] = useState("");
  const [profilesLoading, setProfilesLoading] = useState(false);
  const [profilesError, setProfilesError] = useState<string>();
  const [profilesRevision, setProfilesRevision] = useState(0);

  /** End the current launch, so nothing it still has in flight can act here. */
  const release = () => {
    launchRef.current = { configured: false, inspection: 0 };
    transportRef.current?.close();
    transportRef.current = undefined;
    setPausing(false);
  };

  useEffect(() => release, []);

  useEffect(() => {
    // A failed start belongs to the file it was for.
    if (state !== "failed") return;
    setState("idle");
    setError(undefined);
  }, [path]);

  useEffect(() => {
    if (typeof api.workspaceDebugConfigurations !== "function") return;
    const controller = new AbortController();
    setProfilesLoading(true);
    setProfilesError(undefined);
    void api.workspaceDebugConfigurations(engagementId, path, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setProfiles(result.configurations);
        const preferred = result.configurations.find((profile) => profile.supported);
        if (preferred) {
          setSelectedProfile(preferred.id);
          setArgumentText(JSON.stringify(preferred.arguments));
        } else {
          setSelectedProfile("");
        }
      })
      .catch((caughtError: unknown) => {
        void logCaughtDiagnostic("interface.code_debugger.profiles", "VS Code launch profiles could not be loaded.", caughtError, "code_debugger");
        if (!controller.signal.aborted) setProfilesError(caughtError instanceof Error ? caughtError.message : "Launch profiles are unavailable.");
      })
      .finally(() => { if (!controller.signal.aborted) setProfilesLoading(false); });
    return () => controller.abort();
  }, [api, engagementId, path, profilesRevision]);

  const request = async (command: string, args?: object) => {
    const transport = transportRef.current;
    if (!transport) return undefined;
    try {
      const response = await transport.request(command, args);
      return transportRef.current === transport ? response : undefined;
    } catch (caughtError) {
      void logCaughtDiagnostic(
        "interface.code_debugger.request",
        "A debugger request failed.",
        caughtError,
        "code_debugger",
      );
      if (transportRef.current !== transport) return undefined;
      setError(
        caughtError instanceof Error
          ? caughtError.message
          : "The debugger request failed.",
      );
      return undefined;
    }
  };

  /** The thread to act on: the last one that stopped while it lives, else the first. */
  const liveThread = async (): Promise<number | undefined> => {
    const launch = launchRef.current;
    const response = (await request("threads")) as DebugProtocol.ThreadsResponse | undefined;
    if (!response) return undefined;
    const threads = response.body?.threads ?? [];
    const thread = threads.find((candidate) => candidate.id === launch.threadId) ?? threads[0];
    if (!thread) setError("The program has no thread to control yet. Try again in a moment.");
    return thread?.id;
  };

  const inspectStop = async (stoppedThreadId?: number) => {
    const launch = launchRef.current;
    const inspection = ++launch.inspection;
    const current = () => launchRef.current === launch && launch.inspection === inspection;
    const threadId = stoppedThreadId ?? await liveThread();
    if (threadId === undefined || !current()) return;
    launch.threadId = threadId;
    const response = (await request("stackTrace", {
      threadId,
      startFrame: 0,
      levels: 50,
    })) as DebugProtocol.StackTraceResponse | undefined;
    if (!current()) return;
    const frames = response?.body.stackFrames ?? [];
    setStack(frames);
    const [top] = frames;
    if (!top) return;
    // Follow the stop only in the file it happened in; never move another file's cursor.
    if (top.line && frameWorkspacePath(top) === openFileRef.current.path) openFileRef.current.onReveal(top.line, openFileRef.current.path);
    const scopesResponse = (await request("scopes", {
      frameId: top.id,
    })) as DebugProtocol.ScopesResponse | undefined;
    const groups = await Promise.all(
      (scopesResponse?.body.scopes ?? []).map(async (scope) => {
        const variablesResponse = (await request("variables", {
          variablesReference: scope.variablesReference,
          start: 0,
          count: 200,
        })) as DebugProtocol.VariablesResponse | undefined;
        return {
          name: scope.name,
          variables: variablesResponse?.body.variables ?? [],
        };
      }),
    );
    if (current()) setVariables(groups);
  };

  const sendBreakpoints = async (sessionPath: string, lines: number[]) => {
    launchRef.current.sentBreakpoints = lines.join(",");
    await request("setBreakpoints", {
      source: { name: sessionPath.split("/").at(-1), path: `/workspace/${sessionPath}` },
      breakpoints: lines.map((line) => ({ line })),
      sourceModified: false,
    });
  };

  const configure = async () => {
    const launch = launchRef.current;
    if (launch.configured || !launch.source) return;
    launch.configured = true;
    await sendBreakpoints(launch.source.path, breakpointsRef.current[launch.source.path] ?? NO_BREAKPOINTS);
    await request("configurationDone");
  };

  const sessionLive = ["ready", "running", "stopped"].includes(state);
  const sessionBreakpoints = (source && breakpoints[source.path]) ?? NO_BREAKPOINTS;
  useEffect(() => {
    // DAP accepts setBreakpoints at any time after `initialized`, so a gutter
    // toggle during a session replaces the adapter's set instead of only
    // moving the marker. `sentBreakpoints` keeps unrelated renders quiet.
    if (!source || !sessionLive || !launchRef.current.configured) return;
    if (launchRef.current.sentBreakpoints === sessionBreakpoints.join(",")) return;
    void sendBreakpoints(source.path, sessionBreakpoints);
  }, [sessionBreakpoints, sessionLive, source]);

  const onEvent = (event: DebugProtocol.Event) => {
    if (event.event === "initialized") void configure();
    else if (event.event === "stopped") {
      const stopped = event as DebugProtocol.StoppedEvent;
      setPausing(false);
      setState("stopped");
      void inspectStop(stopped.body.threadId);
    } else if (event.event === "continued") {
      launchRef.current.inspection += 1;
      setState("running");
      setStack([]);
      setVariables([]);
    } else if (event.event === "output") {
      const item = event as DebugProtocol.OutputEvent;
      setOutput((current) => [...current, item.body.output].slice(-500));
    } else if (event.event === "terminated" || event.event === "exited") {
      setPausing(false);
      setState("ended");
    }
  };

  /** Core holds the project for a session until a debugger attaches or it is released. */
  const abandon = async (session: DebugSessionStart) => {
    try {
      await api.stopDebugSession(engagementId, session.sessionId, session.websocketTicket);
    } catch (caughtError) {
      void logCaughtDiagnostic(
        "interface.code_debugger.release",
        "A debug session that was closed while starting could not be released; Core ends it at its attach deadline.",
        caughtError,
        "code_debugger",
      );
    }
  };

  const start = async (restartArguments?: string[]) => {
    release();
    setStack([]);
    setVariables([]);
    setOutput([]);
    setEvaluated("");
    setError(undefined);
    setArgumentsError(undefined);
    if (!expectedSha256 || dirty) {
      setError(
        "Save this Python file before debugging so Nebula can bind the session to exact bytes.",
      );
      return;
    }
    let parsedArguments: string[];
    try {
      const parsed = restartArguments ?? JSON.parse(argumentText) as unknown;
      if (
        !Array.isArray(parsed) ||
        parsed.some((item) => typeof item !== "string")
      )
        throw new Error();
      parsedArguments = parsed;
    } catch {
      // diagnostic-expected: invalid operator input is explained inline before any session is created.
      setArgumentsError(
        'Arguments must be a JSON string array, for example ["--target", "sample.bin"].',
      );
      return;
    }
    const launchSource: DebugSource = { path, sha256: expectedSha256, arguments: parsedArguments };
    const launch: DebugLaunch = { source: launchSource, configured: false, inspection: 0 };
    launchRef.current = launch;
    const current = () => launchRef.current === launch;
    setSource(launchSource);
    setSessionDetail(undefined);
    setState("connecting");
    try {
      const session = await api.startDebugSession(engagementId, {
        path,
        expectedSha256,
        arguments: parsedArguments,
      });
      if (!current()) {
        await abandon(session);
        return;
      }
      setSessionDetail({
        id: session.sessionId,
        digest: session.imageDigest,
        expiresAt: session.expiresAt,
      });
      const transport = new DebugTransport({
        apiBaseUrl: api.baseUrl,
        token: api.getToken(),
        session,
        onEvent: (event) => { if (current()) onEvent(event); },
        onAdapterOutput: (text) => {
          if (current()) setOutput((lines) => [...lines, text].slice(-500));
        },
        onState: (next, detail) => {
          if (!current()) return;
          if (next === "failed") setError(detail);
          else if (next === "closed") setState("ended");
          else if (next === "ready") setState("ready");
        },
      });
      transportRef.current = transport;
      try {
        await transport.connect();
      } catch (connectError) {
        // diagnostic-expected: the outer handler reports it once the unattached session is released.
        void abandon(session);
        throw connectError;
      }
      if (!current()) return;
      await transport.request("initialize", {
        clientID: "nebula",
        clientName: "Nebula Security Workbench",
        adapterID: "python",
        pathFormat: "path",
        linesStartAt1: true,
        columnsStartAt1: true,
        supportsVariableType: true,
        supportsVariablePaging: true,
        supportsRunInTerminalRequest: false,
      });
      if (!current()) return;
      void transport
        .request("launch", {
          name: `Debug ${path}`,
          type: "python",
          request: "launch",
          program: `/workspace/${path}`,
          cwd: "/workspace",
          args: parsedArguments,
          justMyCode: false,
          console: "internalConsole",
        })
        .catch((launchError) => {
          void logCaughtDiagnostic(
            "interface.code_debugger.launch",
            "The isolated Python launch failed after the debugger connected.",
            launchError,
            "code_debugger",
          );
          if (!current()) return;
          setError(
            launchError instanceof Error
              ? launchError.message
              : "Python launch failed.",
          );
        });
      setState("running");
    } catch (caughtError) {
      // diagnostic-expected: closing or stopping the debugger abandons a start that has not finished.
      if (!current()) return;
      void logCaughtDiagnostic(
        "interface.code_debugger.start",
        "The isolated debugger could not start.",
        caughtError,
        "code_debugger",
      );
      release();
      setState("failed");
      setError(
        caughtError instanceof Error
          ? caughtError.message
          : "The isolated debugger could not start.",
      );
    }
  };

  const control = async (command: "continue" | "next" | "stepIn" | "stepOut") => {
    setError(undefined);
    const launch = launchRef.current;
    const threadId = launch.threadId ?? await liveThread();
    if (threadId === undefined) return;
    // The program stays stopped, and steppable, unless the adapter accepts.
    if (!await request(command, { threadId })) return;
    launch.inspection += 1;
    setState((current) => current === "stopped" ? "running" : current);
  };

  const pause = async () => {
    setError(undefined);
    setPausing(true);
    const threadId = await liveThread();
    if (threadId === undefined || !await request("pause", { threadId })) setPausing(false);
  };

  const stop = async () => {
    const launch = launchRef.current;
    // Nothing is attached while connecting, so there is only the start to abandon.
    if (state !== "connecting") await request("disconnect", { restart: false, terminateDebuggee: true });
    if (launchRef.current !== launch) return;
    release();
    setState("ended");
  };

  const evaluate = async () => {
    const frameId = stack[0]?.id;
    if (!expression.trim() || frameId === undefined) return;
    const response = (await request("evaluate", {
      expression,
      frameId,
      context: "repl",
    })) as DebugProtocol.EvaluateResponse | undefined;
    if (response) setEvaluated(response.body.result);
  };

  const askNebula = () => {
    if (!onUseWithAssistant || !sessionDetail || !source) return;
    onUseWithAssistant(buildDebugSnapshot({
      sessionId: sessionDetail.id,
      path: source.path,
      sourceSha256: source.sha256,
      imageDigest: sessionDetail.digest,
      state,
      stack,
      variables,
      output,
    }));
  };

  const active = !["idle", "failed"].includes(state);
  const openBreakpoints = breakpoints[path] ?? NO_BREAKPOINTS;
  const otherFileOpen = source !== undefined && source.path !== path;
  const debugOpenFile = () => {
    release();
    setSource(undefined);
    setSessionDetail(undefined);
    setError(undefined);
    setState("idle");
  };
  return (
    <section
      className="editor-debugger"
      role="dialog"
      aria-modal="false"
      aria-label="Python debugger"
    >
      <header>
        <span>
          <Bug size={16} />
          <strong>Python debugger</strong>
          <small>{active && source ? source.path : path}</small>
        </span>
        <button
          className="icon-button subtle"
          type="button"
          aria-label="Close debugger"
          onClick={onClose}
        >
          <X size={16} />
        </button>
      </header>
      {!active && (
        <div className="editor-debugger-preflight">
          <div>
            <strong>Isolated launch review</strong>
            <p>
              The saved file runs in Nebula’s prepared Kali runtime. The project
              is read-only, networking is disabled, and the session expires
              after one hour.
            </p>
          </div>
          <dl>
            <div>
              <dt>Source</dt>
              <dd>
                {expectedSha256
                  ? `${expectedSha256.slice(0, 12)}…`
                  : "Save required"}
              </dd>
            </div>
            <div>
              <dt>Breakpoints</dt>
              <dd>{openBreakpoints.length || "None"}</dd>
            </div>
            <div>
              <dt>Runtime</dt>
              <dd>Prepared Kali · debugpy</dd>
            </div>
          </dl>
          <label>
            Launch profile
            <select
              value={selectedProfile}
              disabled={profilesLoading}
              onChange={(event) => {
                const profile = profiles.find((candidate) => candidate.id === event.target.value);
                setSelectedProfile(event.target.value);
                if (profile?.supported) setArgumentText(JSON.stringify(profile.arguments));
              }}
            >
              <option value="">{profilesLoading ? "Loading .vscode/launch.json…" : "Manual arguments"}</option>
              {profiles.map((profile) => <option key={profile.id} value={profile.id} disabled={!profile.supported}>{profile.name}{profile.supported ? "" : ` — ${profile.unsupportedReason}`}</option>)}
            </select>
          </label>
          {profiles.filter((profile) => !profile.supported).length > 0 && <div className="editor-debugger-profile-notes" aria-label="Unsupported launch profiles">{profiles.filter((profile) => !profile.supported).map((profile) => <p key={profile.id}><strong>{profile.name}</strong> {profile.unsupportedReason}</p>)}</div>}
          {profilesError && <div className="editor-debugger-profile-error"><DiagnosticErrorNotice error={profilesError} fallback="Launch profiles are unavailable; manual arguments still work." compact /><button className="button quiet" type="button" onClick={() => setProfilesRevision((revision) => revision + 1)}>Retry launch profiles</button></div>}
          <label>
            Python arguments (JSON array)
            <input
              value={argumentText}
              spellCheck={false}
              onChange={(event) => {
                setArgumentText(event.target.value);
                setSelectedProfile("");
              }}
            />
          </label>
          {argumentsError && (
            <InlineValidationNotice message={argumentsError} />
          )}
          {error && (
            <DiagnosticErrorNotice
              error={error}
              fallback="The debugger could not start."
              compact
            />
          )}
          <div className="dialog-actions">
            <button
              className="button quiet"
              type="button"
              aria-pressed={openBreakpoints.includes(cursorLine)}
              onClick={() => onToggleBreakpoint(cursorLine)}
            >
              Toggle breakpoint at line {cursorLine}
            </button>
            <button
              className="button primary"
              type="button"
              disabled={dirty || !expectedSha256 || state === "connecting"}
              onClick={() => void start()}
            >
              {state === "connecting" ? (
                <LoaderCircle className="spin" size={14} />
              ) : (
                <Play size={14} />
              )}{" "}
              Start isolated debugger
            </button>
          </div>
        </div>
      )}
      {active && (
        <>
          <nav className="editor-debugger-controls" aria-label="Debug controls">
            <button
              type="button"
              aria-label="Continue"
              disabled={state !== "stopped"}
              onClick={() => void control("continue")}
            >
              <Play size={15} />
            </button>
            <button
              type="button"
              aria-label="Pause"
              disabled={state !== "running"}
              onClick={() => void pause()}
            >
              <Pause size={15} />
            </button>
            <button
              type="button"
              aria-label="Step over"
              disabled={state !== "stopped"}
              onClick={() => void control("next")}
            >
              <StepForward size={15} />
            </button>
            <button
              type="button"
              aria-label="Step into"
              disabled={state !== "stopped"}
              onClick={() => void control("stepIn")}
            >
              <ChevronRight size={15} />
            </button>
            <button
              type="button"
              aria-label="Step out"
              disabled={state !== "stopped"}
              onClick={() => void control("stepOut")}
            >
              <RotateCcw size={15} />
            </button>
            <button type="button" aria-label="Stop" disabled={state === "ended"} onClick={() => void stop()}>
              <CircleStop size={15} />
            </button>
            {state === "ended" && (otherFileOpen
              ? <button type="button" aria-label={`Debug ${path.split("/").at(-1)}`} title={`Debug ${path}`} onClick={debugOpenFile}><Bug size={15} /></button>
              : <button type="button" aria-label="Restart debugger" onClick={() => void start(source?.arguments)}><RotateCcw size={15} /></button>)}
            <button
              type="button"
              aria-label="Ask Nebula about debugger state"
              title="Attach a bounded debugger snapshot to a Nebula chat draft"
              disabled={!onUseWithAssistant || !sessionDetail || !["stopped", "ended"].includes(state)}
              onClick={askNebula}
            >
              <MessageSquareText size={15} />
            </button>
            <span>
              {pausing ? "pausing" : state}
              {sessionDetail
                ? ` · ${sessionDetail.digest.slice(0, 18)}… · expires ${new Date(sessionDetail.expiresAt).toLocaleTimeString()}`
                : ""}
            </span>
          </nav>
          {error && (
            <DiagnosticErrorNotice
              error={error}
              fallback="The debugger failed."
              compact
            />
          )}
          <div className="editor-debugger-columns">
            <section>
              <h3>Call stack</h3>
              {stack.length ? (
                stack.map((frame) => {
                  const framePath = frameWorkspacePath(frame);
                  return <button
                    type="button"
                    key={frame.id}
                    disabled={!framePath || !frame.line}
                    title={framePath ? undefined : "This frame is outside the project files."}
                    onClick={() => { if (framePath) onReveal(frame.line, framePath); }}
                  >
                    <strong>{frame.name}</strong>
                    <small>
                      {frame.source?.path?.replace("/workspace/", "") ??
                        "Python"}
                      :{frame.line}
                    </small>
                  </button>;
                })
              ) : (
                <p>
                  {state === "stopped"
                    ? "No frames returned."
                    : "Pause or hit a breakpoint to inspect frames."}
                </p>
              )}
            </section>
            <section>
              <h3>Variables</h3>
              {variables.length ? (
                variables.map((group) => (
                  <div key={group.name}>
                    <strong>{group.name}</strong>
                    {group.variables.map((variable, index) => (
                      <p key={`${variable.name}-${index}`}>
                        <code>{variable.name}</code>
                        <span>{variable.value}</span>
                      </p>
                    ))}
                  </div>
                ))
              ) : (
                <p>Variables appear while execution is stopped.</p>
              )}
            </section>
          </div>
          <section className="editor-debugger-console">
            <h3>Debug console</h3>
            <pre aria-live="polite">{output.join("") || "No output yet."}</pre>
            <div>
              <input
                aria-label="Evaluate Python expression"
                value={expression}
                onChange={(event) => setExpression(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") void evaluate();
                }}
              />
              <button
                className="button quiet"
                type="button"
                disabled={state !== "stopped" || !expression.trim()}
                onClick={() => void evaluate()}
              >
                Evaluate
              </button>
            </div>
            {evaluated && <output>{evaluated}</output>}
          </section>
        </>
      )}
    </section>
  );
}
