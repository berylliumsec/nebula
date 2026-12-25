import type { DebugProtocol } from "@vscode/debugprotocol";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { buildDebugSnapshot, EditorDebuggerPanel } from "./EditorDebuggerPanel";

interface FakeTransport {
  options: { onEvent(event: DebugProtocol.Event): void; onState?(state: string, detail?: string): void };
  request: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
}

const transportMocks = vi.hoisted(() => ({
  instances: [] as FakeTransport[],
  bodies: {} as Record<string, object>,
  refused: new Set<string>(),
}));

vi.mock("../api/debugger", () => ({
  DebugTransport: class {
    request = vi.fn(async (command: string) => {
      if (transportMocks.refused.has(command)) throw new Error(`adapter refused ${command}`);
      return { seq: 1, type: "response", request_seq: 1, success: true, command, body: transportMocks.bodies[command] ?? {} };
    });
    connect = vi.fn(async () => { this.options.onState?.("ready"); });
    close = vi.fn();
    constructor(public options: FakeTransport["options"]) {
      transportMocks.instances.push(this as unknown as FakeTransport);
    }
  },
}));

function debuggerApi(): ApiClient {
  return {
    baseUrl: "http://127.0.0.1:8765/api/v1",
    getToken: () => "test-token",
    startDebugSession: vi.fn(async () => ({
      sessionId: "debug-session-1",
      websocketPath: "/debug/debug-session-1",
      websocketTicket: "ticket-1",
      protocol: "nebula.debug.v1",
      path: "tool.py",
      sourceSha256: "a".repeat(64),
      imageDigest: `sha256:${"b".repeat(64)}`,
      workspaceAccess: "read-only",
      network: "none",
      expiresAt: "2026-07-18T11:00:00Z",
    })),
  } as unknown as ApiClient;
}

describe("EditorDebuggerPanel breakpoints", () => {
  beforeEach(() => {
    transportMocks.instances.length = 0;
  });

  it("re-sends breakpoints toggled after launch to the running adapter", async () => {
    const props = {
      api: debuggerApi(),
      engagementId: "project-1",
      path: "tool.py",
      expectedSha256: "a".repeat(64),
      dirty: false,
      cursorLine: 1,
      onToggleBreakpoint: vi.fn(),
      onReveal: vi.fn(),
      onClose: vi.fn(),
    };
    const { rerender } = render(<EditorDebuggerPanel {...props} breakpoints={{ "tool.py": [10] }} />);

    fireEvent.click(screen.getByRole("button", { name: "Start isolated debugger" }));
    await waitFor(() => expect(transportMocks.instances).toHaveLength(1));
    const transport = transportMocks.instances[0];
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith("launch", expect.objectContaining({ program: "/workspace/tool.py" })));

    act(() => transport.options.onEvent({ seq: 2, type: "event", event: "initialized" }));
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith("configurationDone", undefined));
    const setBreakpointCalls = () => transport.request.mock.calls.filter(([command]) => command === "setBreakpoints");
    expect(setBreakpointCalls()).toHaveLength(1);
    expect(setBreakpointCalls()[0][1]).toMatchObject({ source: { path: "/workspace/tool.py" }, breakpoints: [{ line: 10 }] });

    // The operator clicks the gutter on line 40 while the debuggee is running.
    rerender(<EditorDebuggerPanel {...props} breakpoints={{ "tool.py": [10, 40] }} />);
    await waitFor(() => expect(setBreakpointCalls()).toHaveLength(2));
    expect(setBreakpointCalls()[1][1]).toMatchObject({ breakpoints: [{ line: 10 }, { line: 40 }] });

    // An unrelated re-render with the same breakpoints does not spam the adapter.
    rerender(<EditorDebuggerPanel {...props} breakpoints={{ "tool.py": [10, 40] }} cursorLine={2} />);
    await act(async () => { await Promise.resolve(); });
    expect(setBreakpointCalls()).toHaveLength(2);

    // Removing a breakpoint after launch is sent too, so it stops firing.
    rerender(<EditorDebuggerPanel {...props} breakpoints={{ "tool.py": [40] }} />);
    await waitFor(() => expect(setBreakpointCalls()).toHaveLength(3));
    expect(setBreakpointCalls()[2][1]).toMatchObject({ breakpoints: [{ line: 40 }] });

    // Once the session has ended nothing is sent.
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith("disconnect", expect.anything()));
    await waitFor(() => expect(screen.getByRole("button", { name: "Stop" })).toBeDisabled());
    rerender(<EditorDebuggerPanel {...props} breakpoints={{ "tool.py": [40, 50] }} />);
    await act(async () => { await Promise.resolve(); });
    expect(setBreakpointCalls()).toHaveLength(3);
  });
});

describe("EditorDebuggerPanel session", () => {
  const sha = (letter: string) => letter.repeat(64);
  const props = (over: object = {}) => ({
    api: debuggerApi(),
    engagementId: "project-1",
    path: "tool.py",
    expectedSha256: sha("a"),
    dirty: false,
    breakpoints: { "tool.py": [10], "other.py": [3] },
    cursorLine: 1,
    onToggleBreakpoint: vi.fn(),
    onReveal: vi.fn(),
    onClose: vi.fn(),
    onUseWithAssistant: vi.fn(),
    ...over,
  });
  const other = { path: "other.py", expectedSha256: sha("c") };
  const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  const button = (name: string | RegExp) => screen.getByRole("button", { name });
  const event = (transport: FakeTransport, name: string, body: object = {}) =>
    act(async () => transport.options.onEvent({ seq: 2, type: "event", event: name, body } as DebugProtocol.Event));
  const stopAt = async (transport: FakeTransport, path: string) => {
    transportMocks.bodies.stackTrace = { stackFrames: [{ id: 1, name: "f", source: { path }, line: 77, column: 1 }] };
    await event(transport, "stopped", { reason: "breakpoint", threadId: 7 });
    await settle();
  };
  const launch = async () => {
    fireEvent.click(button("Start isolated debugger"));
    await settle();
    const transport = transportMocks.instances.at(-1)!;
    expect(transport.request).toHaveBeenCalledWith("launch", expect.anything());
    await event(transport, "initialized");
    return transport;
  };
  const commands = (transport: FakeTransport) => transport.request.mock.calls.map(([command]) => command);

  beforeEach(() => {
    transportMocks.instances.length = 0;
    transportMocks.refused.clear();
    transportMocks.bodies = { scopes: { scopes: [] }, threads: { threads: [{ id: 1, name: "MainThread" }] } };
  });

  it("keeps one file per session when the editor tab changes", async () => {
    const initial = props();
    const { rerender } = render(<EditorDebuggerPanel {...initial} />);
    const transport = await launch();
    rerender(<EditorDebuggerPanel {...initial} {...other} />);
    await stopAt(transport, "/workspace/tool.py");

    expect(screen.getByText("tool.py", { selector: "header small" })).toBeInTheDocument();
    expect(initial.onReveal).not.toHaveBeenCalled();
    const sent = transport.request.mock.calls.filter(([command]) => command === "setBreakpoints").map(([, args]) => args);
    expect(sent).toEqual([expect.objectContaining({ source: { name: "tool.py", path: "/workspace/tool.py" }, breakpoints: [{ line: 10 }] })]);
    fireEvent.click(button(/Ask Nebula/));
    expect(JSON.parse(initial.onUseWithAssistant.mock.calls[0][0].text).source).toEqual({ path: "tool.py", sha256: sha("a") });
    // Choosing the frame opens its file rather than moving the cursor in the open one.
    fireEvent.click(button(/^f/));
    expect(initial.onReveal).toHaveBeenCalledWith(77, "tool.py");

    await event(transport, "terminated");
    expect(screen.queryByRole("button", { name: "Restart debugger" })).toBeNull();
    fireEvent.click(button("Debug other.py"));
    expect(screen.getByText("other.py", { selector: "header small" })).toBeInTheDocument();
    expect(button("Start isolated debugger")).toBeEnabled();
  });

  it("sends the launched file's breakpoints when the tab changes before the adapter is ready", async () => {
    const initial = props();
    const { rerender } = render(<EditorDebuggerPanel {...initial} />);
    fireEvent.click(button("Start isolated debugger"));
    await settle();
    rerender(<EditorDebuggerPanel {...initial} {...other} />);
    const transport = transportMocks.instances[0];
    await event(transport, "initialized");
    expect(transport.request).toHaveBeenCalledWith("setBreakpoints", expect.objectContaining({ source: { name: "tool.py", path: "/workspace/tool.py" }, breakpoints: [{ line: 10 }] }));
  });

  it("follows a stop in the open file but not one inside a library", async () => {
    const initial = props();
    render(<EditorDebuggerPanel {...initial} />);
    const transport = await launch();
    await stopAt(transport, "/usr/lib/python3.11/json/decoder.py");
    expect(initial.onReveal).not.toHaveBeenCalled();
    expect(button(/^f/)).toBeDisabled();
    await stopAt(transport, "/workspace/tool.py");
    expect(initial.onReveal).toHaveBeenCalledWith(77, "tool.py");
  });

  it("pauses a program that has not stopped yet", async () => {
    render(<EditorDebuggerPanel {...props()} />);
    const transport = await launch();
    fireEvent.click(button("Pause"));
    expect(screen.getByText(/^pausing/)).toBeInTheDocument();
    await settle();
    expect(transport.request).toHaveBeenCalledWith("pause", { threadId: 1 });
    await stopAt(transport, "/workspace/tool.py");
    expect(screen.getByText(/^stopped/)).toBeInTheDocument();
  });

  it.each(["Continue", "Step over"])("stays stopped when %s is refused", async (name) => {
    render(<EditorDebuggerPanel {...props()} />);
    const transport = await launch();
    await stopAt(transport, "/workspace/tool.py");
    transportMocks.refused.add("continue").add("next");
    fireEvent.click(button(name));
    await settle();
    expect(screen.getByText(/adapter refused/)).toBeInTheDocument();
    expect(button("Continue")).toBeEnabled();
    transportMocks.refused.clear();
    fireEvent.click(button(name));
    await settle();
    expect(button("Continue")).toBeDisabled();
    expect(screen.queryByText(/adapter refused/)).toBeNull();
  });

  it.each(["close", "stop"])("never launches a session given up with %s while it was starting", async (how) => {
    let started!: (session: unknown) => void;
    const session = await debuggerApi().startDebugSession("project-1", { path: "tool.py", expectedSha256: sha("a") });
    const stopDebugSession = vi.fn(async () => undefined);
    const api = { ...debuggerApi(), startDebugSession: () => new Promise((resolve) => { started = resolve; }), stopDebugSession };
    const { unmount } = render(<EditorDebuggerPanel {...props({ api })} />);
    fireEvent.click(button("Start isolated debugger"));
    if (how === "close") unmount();
    else fireEvent.click(button("Stop"));
    await act(async () => started(session));
    await settle();
    expect(transportMocks.instances).toHaveLength(0);
    expect(stopDebugSession).toHaveBeenCalledWith("project-1", "debug-session-1", "ticket-1");
    if (how === "stop") expect(button("Restart debugger")).toBeInTheDocument();
  });

  it("ignores the old session's late close after a restart", async () => {
    render(<EditorDebuggerPanel {...props()} />);
    const first = await launch();
    await event(first, "terminated");
    fireEvent.click(button("Restart debugger"));
    await settle();
    expect(transportMocks.instances).toHaveLength(2);
    act(() => first.options.onState?.("closed", "The debugger connection closed."));
    expect(screen.getByText(/^running/)).toBeInTheDocument();
    expect(button("Stop")).toBeEnabled();
    expect(commands(transportMocks.instances[1])).toContain("launch");
  });
});

describe("buildDebugSnapshot", () => {
  it("creates a bounded, typed assistant context with exact security boundaries", () => {
    const variables = Array.from({ length: 101 }, (_, index) => ({
      name: `value_${index}`,
      value: "x".repeat(1200),
      variablesReference: 0,
    })) as DebugProtocol.Variable[];

    const context = buildDebugSnapshot({
      sessionId: "debug-session-1",
      path: "research/parser.py",
      sourceSha256: "a".repeat(64),
      imageDigest: `sha256:${"b".repeat(64)}`,
      state: "stopped",
      stack: [{
        id: 1,
        name: "parse_target",
        source: { path: "/workspace/research/parser.py" },
        line: 42,
        column: 3,
      }],
      variables: [{ name: "Locals", variables }],
      output: ["prefix\n", "o".repeat(12_000)],
    });

    expect(context).toMatchObject({
      sourceKind: "debug_snapshot",
      sourceId: "debug-session-1",
      sourceLabel: "Debugger: research/parser.py",
      truncated: true,
    });
    expect(context.text.length).toBeLessThanOrEqual(65_536);
    const snapshot = JSON.parse(context.text);
    expect(snapshot).toMatchObject({
      schema: "nebula.debug-snapshot/v1",
      source: { path: "research/parser.py", sha256: "a".repeat(64) },
      runtime: {
        imageDigest: `sha256:${"b".repeat(64)}`,
        workspaceAccess: "read-only",
        networkAccess: "none",
      },
      session: { id: "debug-session-1", state: "stopped" },
      stack: [{ name: "parse_target", path: "research/parser.py", line: 42, column: 3 }],
    });
    expect(snapshot.output.length).toBeLessThanOrEqual(10_000);
  });
});
