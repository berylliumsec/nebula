import {act, fireEvent, render as renderPlain, screen, waitFor} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {beforeEach, expect, it, vi} from "vitest";
import type {ApiClient} from "../api/client";
import type {NotebookFile} from "../api/types";
import type {ReactElement} from "react";
import {DialogProvider} from "./DialogSystem";
import {applyOutputEvents, noOutputs, readableOutputs} from "./notebookOutputs";
import {NotebookPanel} from "./NotebookPanel";

const render = (panel: ReactElement) => renderPlain(panel, {wrapper: DialogProvider});

vi.mock("./CodeMirrorSurface", () => ({CodeMirrorSurface: ({value, onChange, onSave, ariaLabel}: {value: string; onChange: (value: string) => void; onSave: () => void; ariaLabel: string}) => <textarea aria-label={ariaLabel} value={value} onChange={event => onChange(event.target.value)} onKeyDown={event => {if ((event.ctrlKey || event.metaKey) && event.key === "s") onSave();}} />}));

const initial = (source = "print(1)", hash = "hash-a"): NotebookFile => ({path: "quick.ipynb", revision: "file-a", cell_revisions: {cell1: hash}, document: {nbformat: 4, nbformat_minor: 5, metadata: {}, cells: [{id: "cell1", cell_type: "code", source, execution_count: null, outputs: []}]}});

let api: Record<string, ReturnType<typeof vi.fn>>;
beforeEach(() => {
  api = {
    notebookStatus: vi.fn(async () => ({projectId: "p", executionMode: "host", hostAccessAcknowledged: true, consentRequired: false, runtimeReady: true, mcpProfileId: "nebula-notebook-p", mcpEnabled: true})),
    notebookFileIndex: vi.fn(async () => ({path: null, state: "none", detail: null, project_revision: 1})),
    setNotebookFileIndex: vi.fn(async (_projectId: string, path: string) => ({path, state: "connected", detail: null, project_revision: 2})),
    removeNotebookFileIndex: vi.fn(async () => ({path: null, state: "none", detail: null, project_revision: 3})),
    listNotebooks: vi.fn(async () => [{path: "quick.ipynb", size: 100, modifiedAt: "2026-10-13T00:00:00Z"}]),
    readNotebook: vi.fn(async () => initial()),
    listNotebookRuns: vi.fn(async () => []),
    saveNotebookCell: vi.fn(async () => initial("print(2)", "hash-b")),
    runNotebookCell: vi.fn(async () => ({id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "queued", detail: "", revision: 1})),
    readNotebookRun: vi.fn(async () => ({run: {id: "run1", status: "running"}, events: []})),
    watchNotebookRun: vi.fn(async () => {}),
    restartNotebookKernel: vi.fn(async () => ({restarted: true})),
    searchNotebookPackage: vi.fn(async () => ({name: "numpy", version: "2.3.0", summary: "Array computing", url: "https://pypi.org/project/numpy/"})),
  };
});

it("looks up a package name in the project's runtime before installation", async () => {
  const user = userEvent.setup();
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("textbox", {name: "code cell editor"});
  await user.type(screen.getByRole("textbox", {name: /Project Python packages/}), "numpy");
  await user.click(screen.getByRole("button", {name: "Find"}));
  await waitFor(() => expect(api.searchNotebookPackage).toHaveBeenCalledWith("p", "quick.ipynb", "numpy"));
  expect(await screen.findByText(/Array computing/)).toBeVisible();
});

it("reports when restart found no active kernel instead of claiming variables were cleared", async () => {
  const user = userEvent.setup();
  api.restartNotebookKernel.mockResolvedValueOnce({restarted: false, state: "absent"});
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("textbox", {name: "code cell editor"});
  await user.click(screen.getByRole("button", {name: "Restart"}));
  expect(await screen.findByRole("status")).toHaveTextContent("No active kernel; one will start when you run a cell.");
  expect(screen.getByRole("status")).not.toHaveTextContent("variables were cleared");
  await user.click(screen.getByRole("button", {name: "Restart"}));
  expect(await screen.findByRole("status")).toHaveTextContent("Kernel restarted; variables were cleared.");
});

it("restarts a busy kernel only after confirming that its cell is ended", async () => {
  const user = userEvent.setup();
  const run = {id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1};
  api.listNotebookRuns.mockResolvedValue([run]);
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("button", {name: "Interrupt cell"});
  await user.click(screen.getByRole("button", {name: "Restart"}));
  expect(screen.getByRole("dialog", {name: "Restart the kernel?"})).toHaveTextContent(/ends the running cell.*may already have had effects/);
  await user.click(screen.getByRole("button", {name: "Cancel"}));
  expect(api.restartNotebookKernel).not.toHaveBeenCalled();

  let answer: (value: {restarted: boolean}) => void = () => undefined;
  api.restartNotebookKernel.mockImplementationOnce(() => new Promise(resolve => {answer = resolve;}));
  await user.click(screen.getByRole("button", {name: "Restart"}));
  await user.click(screen.getByRole("button", {name: "End cell and restart"}));
  expect(api.restartNotebookKernel).toHaveBeenCalledWith("p", "quick.ipynb", true);
  expect(screen.getByRole("button", {name: "Restarting…"})).toBeDisabled();
  api.listNotebookRuns.mockResolvedValue([{...run, status: "interrupted", detail: "The kernel was restarted while this cell ran."}]);
  await act(async () => answer({restarted: true}));
  expect(await screen.findByText("Kernel restarted; variables were cleared.")).toBeVisible();
  expect(await screen.findByText("The kernel was restarted while this cell ran.")).toHaveAttribute("role", "status");
});

it("applies display updates and clears to live output", async () => {
  api.listNotebookRuns.mockResolvedValue([{id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1}]);
  let sequence = 0;
  let emit: (kind: string, content: unknown) => void = () => undefined;
  api.watchNotebookRun.mockImplementation((_projectId: string, _runId: string, _cursor: number, onEvent: (event: unknown) => void) => {
    emit = (kind, content) => act(() => onEvent({sequence: ++sequence, event_type: "notebook.output", payload: {kind, content}}));
    return new Promise(() => undefined);
  });
  const display = (text: string, id = "d") => ({data: {"text/plain": text}, metadata: {}, transient: {display_id: id}});
  const view = render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const shown = () => [...view.container.querySelectorAll(".notebook-outputs > *")].map(item => item.textContent);
  await waitFor(() => expect(api.watchNotebookRun).toHaveBeenCalled());
  emit("display_data", display("10%"));
  emit("stream", {name: "stdout", text: "log"});
  emit("update_display_data", display("90%"));
  emit("update_display_data", display("elsewhere", "other-cell"));
  expect(shown()).toEqual(["90%", "log"]);
  emit("clear_output", {wait: true});
  expect(shown()).toEqual(["90%", "log"]);
  emit("stream", {name: "stdout", text: "redrawn"});
  expect(shown()).toEqual(["redrawn"]);
  emit("clear_output", {wait: false});
  expect(shown()).toEqual([]);
});

it("keeps bounded live output and counts the rest", () => {
  const event = (sequence: number, kind: string, content: unknown) => ({sequence, event_type: "notebook.output", payload: {kind, content}});
  const image = {data: {"image/png": "A".repeat(1_900_000)}, metadata: {}};
  let live = noOutputs;
  for (let index = 0; index < 15; index += 1) live = applyOutputEvents(live, [event(index, "display_data", image)]);
  expect(live.outputs).toHaveLength(10);
  expect(live.omitted).toBe(5);
  live = applyOutputEvents(live, [event(16, "clear_output", {wait: true}), event(17, "display_data", image)]);
  expect(live.outputs).toHaveLength(1);
  expect(live.omitted).toBe(0);
});

it("saves a changed cell before queueing execution", async () => {
  const user = userEvent.setup();
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const editor = await screen.findByRole("textbox", {name: "code cell editor"});
  fireEvent.change(editor, {target: {value: "print(2)"}});
  await user.click(screen.getByRole("button", {name: "Run cell"}));
  await waitFor(() => expect(api.saveNotebookCell).toHaveBeenCalledWith("p", expect.objectContaining({cellId: "cell1", source: "print(2)", expectedSourceHash: "hash-a"})));
  expect(api.runNotebookCell).toHaveBeenCalledWith("p", "quick.ipynb", "cell1");
});

it("keeps an unsaved operator draft when an agent changes the same cell", async () => {
  const user = userEvent.setup();
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p-conflict" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const editor = await screen.findByRole("textbox", {name: "code cell editor"});
  fireEvent.change(editor, {target: {value: "print(2)"}});
  api.readNotebook.mockResolvedValue(initial("print(3)", "hash-agent"));
  await user.click(screen.getByRole("button", {name: "Refresh notebook"}));
  expect(await screen.findByRole("alert")).toHaveTextContent(/changed elsewhere/);
  expect(editor).toHaveValue("print(2)");
  expect(screen.getByRole("button", {name: "Save cell"})).toBeDisabled();
});

it("shows authenticated notebook events as they arrive", async () => {
  api.listNotebookRuns.mockResolvedValue([{id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1}]);
  api.watchNotebookRun.mockImplementation(async (_projectId: string, _runId: string, _cursor: number, onEvent: (event: unknown) => void) => {
    onEvent({sequence: 1, event_type: "notebook.output", payload: {kind: "stream", content: {name: "stdout", text: "live output"}}});
  });
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  expect(await screen.findByText("live output")).toBeVisible();
  expect(api.watchNotebookRun).toHaveBeenCalledWith("p", "run1", 0, expect.any(Function), expect.any(AbortSignal));
});

it("keeps live output past the first page of events and reads events the stream missed", async () => {
  const run = (id: string) => ({id, engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1});
  const event = (sequence: number, label = "line") => ({sequence, event_type: "notebook.output", payload: {kind: "stream", content: {name: "stdout", text: `${label} ${sequence}\n`}}});
  const saved: Record<string, ReturnType<typeof event>[]> = {
    run1: Array.from({length: 1100}, (_, index) => event(index + 1)),
    run2: [event(1, "second run")],
  };
  api.listNotebookRuns.mockResolvedValue([run("run1")]);
  api.readNotebookRun.mockImplementation(async (_projectId: string, id: string, after = 0) => {
    const events = saved[id].filter(item => item.sequence > after).slice(0, 1000);
    return {run: run(id), events, next_sequence: events[events.length - 1]?.sequence ?? after};
  });
  api.watchNotebookRun.mockImplementation(async (_projectId: string, id: string, after: number, onEvent: (event: unknown) => void) => {
    saved[id].filter(item => item.sequence > after).forEach(onEvent);
  });
  const lines = () => [...document.querySelectorAll(".notebook-outputs")].flatMap(item => item.textContent?.match(/^line \d+$/gm) ?? []);
  const expected = () => saved.run1.map(item => item.payload.content.text.trim());
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await waitFor(() => expect(lines()).toEqual(expected()), {timeout: 4000});

  // The stream has ended, so only the periodic refresh can bring this one.
  saved.run1.push(event(1101));
  await waitFor(() => expect(lines()).toEqual(expected()), {timeout: 4000});

  api.listNotebookRuns.mockResolvedValue([run("run2")]);
  expect(await screen.findByText("second run 1", {}, {timeout: 4000})).toBeVisible();
  expect(lines()).toEqual([]);
}, 20_000);

it("opens a selected notebook while a large workspace inventory is still running", async () => {
  api.listNotebooks.mockImplementation(() => new Promise(() => undefined));
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  expect(await screen.findByRole("textbox", {name: "code cell editor"})).toHaveValue("print(1)");
  expect(screen.getByRole("combobox", {name: "Notebook"})).toHaveValue("quick.ipynb");
  expect(screen.getByRole("combobox", {name: "Notebook"})).toHaveTextContent("Finding notebooks…");
  await new Promise(resolve => setTimeout(resolve, 1600));
  expect(api.listNotebooks).toHaveBeenCalledTimes(1);
  expect(api.readNotebook.mock.calls.length).toBeGreaterThan(1);
});

it("explicit refresh reloads the inventory even when Core has a cached list", async () => {
  const user = userEvent.setup();
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("textbox", {name: "code cell editor"});
  await waitFor(() => expect(api.listNotebooks).toHaveBeenCalledWith("p", false));
  await user.click(screen.getByRole("button", {name: "Refresh notebook"}));
  await waitFor(() => expect(api.listNotebooks).toHaveBeenCalledWith("p", true));
});

it("keeps the selected file usable and retries a failed inventory", async () => {
  api.listNotebooks.mockRejectedValueOnce(new Error("Inventory unavailable"));
  const user = userEvent.setup();
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  expect(await screen.findByRole("textbox", {name: "code cell editor"})).toHaveValue("print(1)");
  expect(await screen.findByRole("alert")).toHaveTextContent("Inventory unavailable");
  await user.click(screen.getByRole("button", {name: "Retry"}));
  await waitFor(() => expect(api.listNotebooks).toHaveBeenCalledWith("p", true));
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

it("clears the prior project's file index controls while the next project loads", async () => {
  api.notebookFileIndex.mockImplementation(async (projectId: string) => projectId === "a"
    ? {path: "/indexes/first.db", state: "connected", detail: null, project_revision: 1}
    : new Promise(() => undefined));
  const onPathChange = vi.fn();
  const props = {api: api as unknown as ApiClient, active: true, path: "quick.ipynb", onPathChange, onProjectSettings: vi.fn()};
  const {rerender} = render(<NotebookPanel {...props} projectId="a" />);
  fireEvent.click(screen.getByText("File index"));
  expect(await screen.findByText("/indexes/first.db")).toBeVisible();
  expect(screen.getByRole("button", {name: "Remove index"})).toBeEnabled();

  rerender(<NotebookPanel {...props} projectId="b" />);
  expect(screen.queryByText("/indexes/first.db")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", {name: "Remove index"})).not.toBeInTheDocument();
  expect(screen.getByRole("button", {name: "Browse index files"})).toBeDisabled();
  expect(api.removeNotebookFileIndex).not.toHaveBeenCalled();
});

it("keeps text typed while a cell save is in flight and saves it next at the new revision", async () => {
  const user = userEvent.setup();
  let finish: (file: NotebookFile) => void = () => undefined;
  api.saveNotebookCell.mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p-inflight" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const editor = await screen.findByRole("textbox", {name: "code cell editor"});
  fireEvent.change(editor, {target: {value: "print(2)"}});
  await user.click(screen.getByRole("button", {name: "Save cell"}));
  fireEvent.change(editor, {target: {value: "print(2)\nmore()"}});
  api.readNotebook.mockResolvedValue(initial("print(2)", "hash-b"));
  await act(async () => finish(initial("print(2)", "hash-b")));
  expect(editor).toHaveValue("print(2)\nmore()");
  await user.click(screen.getByRole("button", {name: "Save cell"}));
  expect(api.saveNotebookCell).toHaveBeenLastCalledWith("p-inflight", expect.objectContaining({source: "print(2)\nmore()", expectedSourceHash: "hash-b"}));
});

it("keeps text typed between a painted save and its effect", async () => {
  let finish: (file: NotebookFile) => void = () => undefined;
  api.saveNotebookCell.mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
  const view = render(<NotebookPanel api={api as unknown as ApiClient} projectId="p-painted" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const editor = await screen.findByRole("textbox", {name: "code cell editor"});
  fireEvent.change(editor, {target: {value: "print(2)"}});
  fireEvent.click(screen.getByRole("button", {name: "Save cell"}));
  await waitFor(() => expect(api.saveNotebookCell).toHaveBeenCalled());
  api.readNotebook.mockResolvedValue(initial("print(2)", "hash-b"));
  let typed = false;
  // Runs right after the commit that removes the save button, before its effects.
  const painted = new MutationObserver(() => {
    if (typed || screen.queryByRole("button", {name: "Save cell"})) return;
    typed = true;
    fireEvent.change(editor, {target: {value: "print(2)\nmore()"}});
  });
  painted.observe(view.container, {childList: true, subtree: true});
  finish(initial("print(2)", "hash-b"));
  await waitFor(() => expect(typed).toBe(true));
  painted.disconnect();
  await waitFor(() => expect(screen.getByRole("button", {name: "Save cell"})).toBeEnabled());
  expect(editor).toHaveValue("print(2)\nmore()");
});

it("keeps an unsaved cell across a switch to another notebook until it is saved", async () => {
  const user = userEvent.setup();
  api.readNotebook.mockImplementation(async (_projectId: string, path: string) => ({...initial(), path}));
  const panel = (path: string) => <NotebookPanel api={api as unknown as ApiClient} projectId="p-switch" active path={path} onPathChange={vi.fn()} onProjectSettings={vi.fn()} />;
  const view = render(panel("quick.ipynb"));
  fireEvent.change(await screen.findByRole("textbox", {name: "code cell editor"}), {target: {value: "unsaved()"}});
  view.rerender(panel("other.ipynb"));
  expect(await screen.findByRole("textbox", {name: "code cell editor"})).toHaveValue("print(1)");
  view.rerender(panel("quick.ipynb"));
  expect(await screen.findByRole("textbox", {name: "code cell editor"})).toHaveValue("unsaved()");
  api.saveNotebookCell.mockResolvedValue(initial("unsaved()", "hash-b"));
  api.readNotebook.mockImplementation(async (_projectId: string, path: string) => path === "quick.ipynb" ? initial("unsaved()", "hash-b") : {...initial(), path});
  await user.click(screen.getByRole("button", {name: "Save cell"}));
  await waitFor(() => expect(screen.queryByRole("button", {name: "Save cell"})).toBeNull());
  // Nothing stale returns once Core holds a later version.
  view.rerender(panel("other.ipynb"));
  await waitFor(() => expect(screen.getByRole("textbox", {name: "code cell editor"})).toHaveValue("print(1)"));
  api.readNotebook.mockResolvedValue(initial("agent()", "hash-c"));
  view.rerender(panel("quick.ipynb"));
  await waitFor(() => expect(screen.getByRole("textbox", {name: "code cell editor"})).toHaveValue("agent()"));
});

it("shows a progress bar as one line that is redrawn, beside printed text", () => {
  const live = (text: string, name = "stdout") => ({kind: "stream", content: {name, text}});
  const texts = (outputs: Record<string, unknown>[]) => readableOutputs(outputs).map(output => output.text);
  expect(texts([live("Scan started\n"), live("\rProgress 5%"), live("\rProgress 10%"), live("\nScan finished\n")])).toEqual(["Scan started\nProgress 10%\nScan finished\n"]);
  // A shorter redraw leaves the end of the longer line, as a terminal does; saved output has a list of lines.
  expect(texts([{output_type: "stream", name: "stdout", text: ["100%\r", "ok\r\n", "next"]}])).toEqual(["ok0%\nnext"]);
  // Errors stay apart from printed text, and a long cell keeps its earlier blocks.
  expect(texts([live("a"), live("b", "stderr"), live("c")])).toEqual(["a", "b", "c"]);
  const long = `${"x".repeat(60_000)}\n`;
  expect(texts([live(long), live("more")])).toEqual([long, "more"]);
});

it("says that an interrupt was sent while the cell keeps running", async () => {
  const user = userEvent.setup();
  const run = {id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1};
  api.listNotebookRuns.mockResolvedValue([run]);
  api.interruptNotebookRun = vi.fn(async () => run);
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await user.click(await screen.findByRole("button", {name: "Interrupt cell"}));
  expect(await screen.findByText(/Interrupt sent\. The cell is still running/)).toBeVisible();
});

it("keeps the newest printed line of a running cell in view until the reader scrolls up", async () => {
  const run = {id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1};
  api.listNotebookRuns.mockResolvedValue([run]);
  let send: (event: unknown) => void = () => undefined;
  api.watchNotebookRun.mockImplementation(async (_projectId: string, _id: string, _after: number, onEvent: (event: unknown) => void) => {send = onEvent;});
  const height = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(900);
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("button", {name: "Interrupt cell"});
  await waitFor(() => expect(api.watchNotebookRun).toHaveBeenCalled());
  const print = (sequence: number) => act(async () => send({sequence, event_type: "notebook.output", payload: {kind: "stream", content: {name: "stdout", text: `step ${sequence}\n`}}}));
  await print(1);
  const text = document.querySelector(".notebook-output-text") as HTMLElement;
  expect(text.scrollTop).toBe(900);
  text.scrollTop = 100;
  fireEvent.scroll(text);
  await print(2);
  expect(text).toHaveTextContent("step 1 step 2");
  expect(text.scrollTop).toBe(100);
  height.mockRestore();
});

it("waits for a project that is starting and says that the chosen notebook is opening", async () => {
  const away = Object.assign(new Error("The project runtime is not ready."), {status: 503, code: "project_runtime_unavailable"});
  for (const read of [api.notebookStatus, api.listNotebooks, api.readNotebook, api.listNotebookRuns]) read.mockRejectedValueOnce(away);
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  expect(await screen.findByText("Opening quick.ipynb…")).toBeVisible();
  await waitFor(() => expect(api.notebookStatus).toHaveBeenCalled());
  await act(async () => undefined);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("No notebook open")).not.toBeInTheDocument();
  expect(await screen.findByRole("textbox", {name: "code cell editor"}, {timeout: 4000})).toBeVisible();
  expect(await screen.findByText("Host Python", {}, {timeout: 4000})).toBeVisible();
});

it("clears the error of a lost connection with the next read that works", async () => {
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await screen.findByRole("textbox", {name: "code cell editor"});
  api.readNotebook.mockRejectedValueOnce(new Error("Failed to fetch"));
  expect(await screen.findByRole("alert", {}, {timeout: 4000})).toHaveTextContent("Failed to fetch");
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument(), {timeout: 4000});
});

it("keeps the keyboard focus on a cell's button while unsaved text is saved and run", async () => {
  const user = userEvent.setup();
  let saved: (file: NotebookFile) => void = () => undefined;
  api.saveNotebookCell.mockImplementationOnce(() => new Promise(resolve => {saved = resolve;}));
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  await user.type(await screen.findByRole("textbox", {name: "code cell editor"}), "0");
  const button = screen.getByRole("button", {name: "Run cell"});
  button.focus();
  await user.keyboard("{Enter}{Enter}");
  expect(button).toHaveAttribute("aria-disabled", "true");
  expect(button).toHaveFocus();
  api.readNotebook.mockResolvedValue(initial("print(1)0", "hash-b"));
  api.listNotebookRuns.mockResolvedValue([{id: "run1", engagement_id: "p", notebook_path: "quick.ipynb", cell_id: "cell1", status: "running", detail: "", revision: 1}]);
  await act(async () => saved(initial("print(1)0", "hash-b")));
  expect(await screen.findByRole("button", {name: "Interrupt cell"})).toHaveFocus();
  expect(api.saveNotebookCell).toHaveBeenCalledTimes(1);
  expect(api.runNotebookCell).toHaveBeenCalledTimes(1);
});

it("names the revision it shows and keeps a save that finishes during an unchanged poll", async () => {
  const user = userEvent.setup();
  const polls: Array<{known?: NotebookFile; answer: (file: NotebookFile) => void}> = [];
  render(<NotebookPanel api={api as unknown as ApiClient} projectId="p" active path="quick.ipynb" onPathChange={vi.fn()} onProjectSettings={vi.fn()} />);
  const editor = await screen.findByRole("textbox", {name: "code cell editor"});
  api.readNotebook.mockImplementation((_projectId: string, _path: string, known?: NotebookFile) => new Promise(answer => {polls.push({known, answer});}));
  await waitFor(() => expect(polls).toHaveLength(1), {timeout: 3_000});
  expect(polls[0].known).toMatchObject({revision: "file-a"});

  api.saveNotebookCell.mockResolvedValueOnce({...initial("print(1)0", "hash-b"), revision: "file-b"});
  await user.type(editor, "0");
  await user.click(screen.getByRole("button", {name: "Save cell"}));
  await waitFor(() => expect(screen.queryByRole("button", {name: "Save cell"})).toBeNull());
  await act(async () => polls[0].answer(polls[0].known!));
  expect(screen.getByRole("textbox", {name: "code cell editor"})).toHaveValue("print(1)0");
  await waitFor(() => expect(polls).toHaveLength(2), {timeout: 3_000});
  expect(polls[1].known).toMatchObject({revision: "file-b"});
});
