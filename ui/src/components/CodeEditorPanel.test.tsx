import "fake-indexeddb/auto";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type KeyboardEvent } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import { PROJECT_RUNTIME_UNAVAILABLE, ProjectRuntimeRecovery } from "../api/projectRuntime";
import type { ProviderHealth, WorkspaceEntry } from "../api/types";
import { WorkbenchEditorProvider } from "../state/WorkbenchEditorContext";
import { CodeEditorPanel } from "./CodeEditorPanel";
import { DialogProvider } from "./DialogSystem";
import { clearEditorSessions, loadEditorSessions, saveEditorSessions } from "../state/editorSessionPersistence";
import { ChromeProvider, type ChromeContextValue, type ContextualCommand } from "../state/ChromeContext";
import { DEFAULT_EDITOR_PREFERENCES, type AutoSaveMode } from "../state/editorPreferences";

beforeEach(() => {
  localStorage.clear();
  return clearEditorSessions();
});

vi.mock("./AIWritingDialog", () => ({
  AIWritingDialog: ({ sourceText, onApply, onClose }: { sourceText: string; onApply(result: { content: string }): void; onClose(): void }) => <div role="dialog" aria-label="Suggest a code change">
    <pre data-testid="suggestion-source">{sourceText}</pre>
    <button type="button" onClick={() => onApply({ content: "print('patched')" })}>Apply mock suggestion</button>
    <button type="button" onClick={onClose}>Close mock suggestion</button>
  </div>,
}));

vi.mock("./CodeMirrorSurface", () => ({
  CodeMirrorSurface: ({ ariaLabel = "Code editor", value, definitionRequest, findRequest, referencesRequest, reveal, fontSize, tabSize, wordWrap, onChange, onFocus, onSave, onSelectionChange }: { ariaLabel?: string; value: string; definitionRequest?: number; findRequest?: number; referencesRequest?: number; reveal?: { line: number }; fontSize?: number; tabSize?: number; wordWrap?: boolean; onChange(value: string): void; onFocus?(): void; onSave(): void; onSelectionChange?(text: string, from: number, to: number): void }) => <textarea
    aria-label={ariaLabel}
    data-find-request={findRequest}
    data-definition-request={definitionRequest}
    data-references-request={referencesRequest}
    data-reveal-line={reveal?.line}
    data-font-size={fontSize}
    data-tab-size={tabSize}
    data-word-wrap={wordWrap}
    value={value}
    onFocus={onFocus}
    onChange={(event) => onChange(event.target.value)}
    onSelect={(event) => {
      const target = event.currentTarget;
      onSelectionChange?.(target.value.slice(target.selectionStart, target.selectionEnd), target.selectionStart, target.selectionEnd);
    }}
    onKeyDown={(event: KeyboardEvent<HTMLTextAreaElement>) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        onSave();
      }
    }}
  />,
  languageLabelForPath: (path: string) => path.endsWith(".py") ? "Python" : "Plain text",
}));

const pythonEntry = {
  path: "tool.py",
  name: "tool.py",
  kind: "file" as const,
  size: 15,
  modifiedAt: "2026-07-16T12:00:00Z",
};

function listing(entries: WorkspaceEntry[] = [pythonEntry]) {
  return { engagementId: "project-1", path: "", entries, offset: 0, total: entries.length };
}

function panel(api: Partial<ApiClient>, active = true, providers?: ProviderHealth[]) {
  return <DialogProvider><WorkbenchEditorProvider><CodeEditorPanel
    active={active}
    api={api as ApiClient}
    engagementId="project-1"
    providers={providers}
  /></WorkbenchEditorProvider></DialogProvider>;
}

function renderPanel(api: Partial<ApiClient>, providers?: ProviderHealth[]) {
  return render(panel(api, true, providers));
}

const codeProvider = {
  id: "provider-1",
  name: "Local coder",
  kind: "local",
  enabled: true,
  state: "healthy",
  models: ["local-coder"],
  capabilities: ["code suggestions"],
  permitsSensitiveData: true,
  local: true,
} as unknown as ProviderHealth;

async function openDuplicateLineFile(user: ReturnType<typeof userEvent.setup>) {
  renderPanel({
    listWorkspace: vi.fn().mockResolvedValue(listing()),
    downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('a')\nprint('b')\nprint('a')\n"])),
  }, [codeProvider]);
  await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
  const editor = await screen.findByRole("textbox", { name: "Code editor" }) as HTMLTextAreaElement;
  await waitFor(() => expect(editor).toHaveValue("print('a')\nprint('b')\nprint('a')\n"));
  const second = editor.value.lastIndexOf("print('a')");
  editor.setSelectionRange(second, second + "print('a')".length);
  fireEvent.select(editor);
  await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Suggest" }));
  expect(await screen.findByTestId("suggestion-source")).toHaveTextContent("print('a')");
  return editor;
}

describe("CodeEditorPanel", () => {
  it("lists every entry of a folder larger than one page", async () => {
    const folders: WorkspaceEntry[] = Array.from({ length: 3 }, (_, index) => ({ path: `dir-${index}`, name: `dir-${index}`, kind: "directory", size: 0, modifiedAt: "2026-07-16T12:00:00Z" }));
    const listWorkspace = vi.fn()
      .mockResolvedValueOnce({ ...listing(folders.slice(0, 2)), nextOffset: 2 })
      .mockResolvedValueOnce({ ...listing([folders[2]!, pythonEntry]), offset: 2 });
    renderPanel({ listWorkspace });
    const tree = await screen.findByRole("tree", { name: "Workspace file tree" });
    expect(await within(tree).findByRole("treeitem", { name: "tool.py" })).toBeTruthy();
    expect(within(tree).getByRole("treeitem", { name: "dir-2" })).toBeTruthy();
    expect(listWorkspace).toHaveBeenNthCalledWith(2, "project-1", "", 2, expect.anything(), 1000);
    expect(screen.queryByRole("button", { name: /Load more/ })).toBeNull();
  });

  it("previews the unsaved Markdown buffer and returns to its source without saving", async () => {
    const user = userEvent.setup();
    const readme = { path: "README.md", name: "README.md", kind: "file" as const, size: 14, modifiedAt: "2026-07-16T12:00:00Z" };
    const uploadWorkspaceFile = vi.fn();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing([readme, pythonEntry])),
      downloadWorkspaceFile: vi.fn().mockImplementation((_project, path) => Promise.resolve(new Blob([path === "README.md" ? "# Original" : "print('a')\n"]))),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /README\.md/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    fireEvent.change(editor, { target: { value: "# Draft title\n\n- **First** item\n" } });
    const previewButton = screen.getByRole("button", { name: "Preview Markdown" });
    expect(previewButton).toHaveAttribute("aria-pressed", "false");
    await user.click(previewButton);
    const preview = screen.getByRole("region", { name: "Markdown preview: README.md" });
    expect(within(preview).getByRole("heading", { name: "Draft title" })).toBeVisible();
    expect(within(preview).getByRole("listitem")).toHaveTextContent("First item");
    expect(screen.queryByRole("textbox", { name: "Code editor" })).not.toBeInTheDocument();
    expect(screen.getByText("Unsaved draft", { exact: true })).toBeVisible();
    expect(uploadWorkspaceFile).not.toHaveBeenCalled();

    await user.click(screen.getByRole("treeitem", { name: /tool\.py/ }));
    expect(screen.queryByRole("button", { name: "Preview Markdown" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: /README\.md/ }));
    expect(screen.getByRole("region", { name: "Markdown preview: README.md" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Edit Markdown" }));
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("# Draft title\n\n- **First** item\n");
    expect(screen.getByRole("button", { name: "Preview Markdown" })).toBeVisible();
  });

  it("applies a suggestion to the selected range rather than the first identical text", async () => {
    const user = userEvent.setup();
    const editor = await openDuplicateLineFile(user);
    await user.click(screen.getByRole("button", { name: "Apply mock suggestion" }));
    expect(editor).toHaveValue("print('a')\nprint('b')\nprint('patched')\n");
  });

  it("jumps to a requested line only in the file it was requested for", async () => {
    const user = userEvent.setup();
    const other = { ...pythonEntry, path: "other.py", name: "other.py" };
    render(<DialogProvider><WorkbenchEditorProvider><CodeEditorPanel
      active
      api={{ listWorkspace: vi.fn().mockResolvedValue(listing([pythonEntry, other])), downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["a\nb\nc\n"])) } as unknown as ApiClient}
      engagementId="project-1"
      initialOpenPath="tool.py"
      initialOpenLine={3}
    /></WorkbenchEditorProvider></DialogProvider>);
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveAttribute("data-reveal-line", "3"));
    await user.click(await screen.findByRole("treeitem", { name: /other\.py/ }));
    await screen.findByRole("tab", { name: /other\.py/, selected: true });
    expect(screen.getByRole("textbox", { name: "Code editor" })).not.toHaveAttribute("data-reveal-line");
  });

  it("refuses a suggestion when the selected range no longer holds the reviewed text", async () => {
    const user = userEvent.setup();
    const editor = await openDuplicateLineFile(user);
    fireEvent.change(editor, { target: { value: "# header\nprint('a')\nprint('b')\nprint('a')\n" } });
    await user.click(screen.getByRole("button", { name: "Apply mock suggestion" }));
    expect(await screen.findByText("The selected code changed while the suggestion was being prepared. Select it again before applying.")).toBeVisible();
    expect(editor).toHaveValue("# header\nprint('a')\nprint('b')\nprint('a')\n");
  });

  it("keeps newer typing while a save receipt advances the saved baseline", async () => {
    const user = userEvent.setup();
    type Receipt = Awaited<ReturnType<ApiClient["uploadWorkspaceFile"]>>;
    let finishSave!: (receipt: Receipt) => void;
    const first = new Promise<Receipt>((resolve) => { finishSave = resolve; });
    const receipt = { engagementId: "project-1", path: "tool.py", size: 7, sha256: "a".repeat(64), overwritten: true };
    const uploadWorkspaceFile = vi.fn().mockReturnValueOnce(first).mockResolvedValue(receipt);
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["original"])), uploadWorkspaceFile });

    await user.click(await screen.findByRole("treeitem", { name: "tool.py" }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    fireEvent.change(editor, { target: { value: "draft A" } });
    await user.click(screen.getByRole("button", { name: /^Save$/ }));
    fireEvent.change(editor, { target: { value: "draft B" } });
    finishSave(receipt);
    await waitFor(() => expect(screen.getByRole("button", { name: /^Save$/ })).toBeEnabled());
    expect(editor).toHaveValue("draft B");
    expect(screen.getByText("Unsaved draft", { exact: true })).toBeVisible();
    await user.click(screen.getByRole("button", { name: /^Save$/ }));
    expect(uploadWorkspaceFile.mock.calls[1][5]).toBe(receipt.sha256);
    expect(await uploadWorkspaceFile.mock.calls[1][2].text()).toBe("draft B");
  });

  it("closes a dirty tab only after Core confirms Save and close", async () => {
    const user = userEvent.setup();
    type Receipt = Awaited<ReturnType<ApiClient["uploadWorkspaceFile"]>>;
    let finishSave!: (receipt: Receipt) => void;
    const uploadWorkspaceFile = vi.fn(() => new Promise<Receipt>((resolve) => { finishSave = resolve; }));
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["original"])), uploadWorkspaceFile });

    await user.click(await screen.findByRole("treeitem", { name: "tool.py" }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    fireEvent.change(editor, { target: { value: "draft" } });
    await user.click(screen.getByRole("button", { name: "Close tool.py" }));
    const dialog = screen.getByRole("dialog", { name: "Close tool.py?" });
    await user.click(within(dialog).getByRole("button", { name: "Save and close" }));
    expect(screen.getByRole("tab", { name: /tool\.py/ })).toBeVisible();
    finishSave({ engagementId: "project-1", path: "tool.py", size: 5, sha256: "b".repeat(64), overwritten: true });
    await waitFor(() => expect(screen.queryByRole("tab", { name: /tool\.py/ })).not.toBeInTheDocument());
  });

  it("opens, edits, and conditionally saves the shared workspace file", async () => {
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn().mockResolvedValue({
      engagementId: "project-1",
      path: "tool.py",
      size: 16,
      sha256: "b".repeat(64),
      overwritten: true,
    });
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.clear(editor);
    await user.type(editor, "print('saved')");
    await user.keyboard("{Control>}s{/Control}");

    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledTimes(1));
    const args = uploadWorkspaceFile.mock.calls[0];
    expect(args.slice(0, 2)).toEqual(["project-1", "tool.py"]);
    expect(args[3]).toBe(true);
    expect(args[4]).toBeUndefined();
    expect(args[5]).toMatch(/^[a-f0-9]{64}$/);
    expect(await (args[2] as Blob).text()).toBe("print('saved')");
    expect(await screen.findByText("Saved to workspace")).toBeVisible();
  });

  it("preserves a UTF-8 byte order mark when saving an edited file", async () => {
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn().mockResolvedValue({
      engagementId: "project-1",
      path: "tool.py",
      size: 17,
      sha256: "b".repeat(64),
      overwritten: true,
    });
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob([new Uint8Array([0xef, 0xbb, 0xbf]), "print('first')\n"])),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await waitFor(() => expect(editor).toHaveValue("print('first')\n"));
    await user.clear(editor);
    await user.type(editor, "print('saved')");
    await user.keyboard("{Control>}s{/Control}");

    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledTimes(1));
    const uploaded = new Uint8Array(await (uploadWorkspaceFile.mock.calls[0][2] as Blob).arrayBuffer());
    expect(Array.from(uploaded.slice(0, 3))).toEqual([0xef, 0xbb, 0xbf]);
    expect(new TextDecoder().decode(uploaded.slice(3))).toBe("print('saved')");
  });

  it("retains a stale draft and requires explicit confirmation to force overwrite", async () => {
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn()
      .mockRejectedValueOnce(new ApiError("workspace file changed", 412))
      .mockResolvedValueOnce({ engagementId: "project-1", path: "tool.py", size: 14, sha256: "c".repeat(64), overwritten: true });
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.clear(editor);
    await user.type(editor, "print('draft')");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Newer workspace version detected")).toBeVisible();
    expect(editor).toHaveValue("print('draft')");
    await user.click(screen.getByRole("button", { name: "Force overwrite" }));
    const dialog = await screen.findByRole("dialog", { name: "Overwrite the newer workspace file?" });
    await user.click(within(dialog).getByRole("button", { name: "Overwrite file" }));

    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledTimes(2));
    expect(uploadWorkspaceFile.mock.calls[1][5]).toBeUndefined();
    expect(await (uploadWorkspaceFile.mock.calls[1][2] as Blob).text()).toBe("print('draft')");
  });

  it("keeps one unsaved engagement buffer when the editor route unmounts", async () => {
    const user = userEvent.setup();
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing([])) } as unknown as ApiClient;
    function Harness() {
      const [visible, setVisible] = useState(true);
      return <WorkbenchEditorProvider><button type="button" onClick={() => setVisible((value) => !value)}>Toggle editor</button>{visible && <CodeEditorPanel active api={api} engagementId="project-1" />}</WorkbenchEditorProvider>;
    }
    render(<DialogProvider><Harness /></DialogProvider>);

    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    await user.type(screen.getByRole("textbox", { name: "Code editor" }), "print('persisted draft')");
    await user.click(screen.getByRole("button", { name: "Toggle editor" }));
    expect(screen.queryByRole("textbox", { name: "Code editor" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Toggle editor" }));
    expect(await screen.findByRole("textbox", { name: "Code editor" })).toHaveValue("print('persisted draft')");
  });

  it("restores an exact dirty draft after the complete editor provider remounts", async () => {
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing([])) } as unknown as ApiClient;
    const first = render(panel(api));
    const user = userEvent.setup();

    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    fireEvent.change(screen.getByRole("textbox", { name: "File path" }), { target: { value: "research/notes.txt" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Code editor" }), { target: { value: "exact λ draft\nsecond line" } });
    await waitFor(async () => expect((await loadEditorSessions())["project-1"]?.buffers[0]?.content).toBe("exact λ draft\nsecond line"), { timeout: 2_000 });
    first.unmount();

    render(panel(api));
    expect(await screen.findByRole("textbox", { name: "File path" })).toHaveValue("research/notes.txt");
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("exact λ draft\nsecond line");
    expect(screen.getByText(/^1 open · 1 unsaved · recovery on$/)).toBeVisible();
  });

  it("keeps two pane drafts independent and follows the focused pane", async () => {
    const user = userEvent.setup();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    await user.click(screen.getByRole("button", { name: "New editor file" }));
    await user.click(screen.getByRole("button", { name: "Split editor" }));
    const primary = screen.getByRole("textbox", { name: "Primary code editor: untitled.txt" });
    const secondary = screen.getByRole("textbox", { name: "Secondary code editor: tool.py" });
    fireEvent.change(primary, { target: { value: "primary draft" } });
    fireEvent.change(secondary, { target: { value: "secondary draft" } });
    fireEvent.focus(secondary);
    expect(screen.getByRole("navigation", { name: "Active file path" })).toHaveTextContent("tool.py");
    fireEvent.focus(primary);
    expect(screen.getByRole("textbox", { name: "File path" })).toHaveValue("untitled.txt");
    await user.click(screen.getByRole("button", { name: "Close split editor" }));
    expect(screen.getAllByRole("textbox", { name: "Code editor" })).toHaveLength(1);
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("primary draft");
    expect(within(screen.getByRole("tablist", { name: "Open editor files" })).getAllByRole("tab")).toHaveLength(2);
  });

  it("applies and retains device-local editor settings", async () => {
    const user = userEvent.setup();
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing([])) });
    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Editor settings" }));
    const dialog = screen.getByRole("dialog", { name: "Editor settings and keybindings" });
    await user.selectOptions(within(dialog).getByLabelText("Font size"), "16");
    await user.selectOptions(within(dialog).getByLabelText("Tab size"), "4");
    await user.click(within(dialog).getByRole("checkbox", { name: /Word wrap/ }));
    await user.click(within(dialog).getByRole("button", { name: "Apply settings" }));
    const editor = screen.getByRole("textbox", { name: "Code editor" });
    expect(editor).toHaveAttribute("data-font-size", "16");
    expect(editor).toHaveAttribute("data-tab-size", "4");
    expect(editor).toHaveAttribute("data-word-wrap", "true");
    expect(localStorage.getItem("nebula.editor.preferences.v1")).toContain('"fontSize":16');
  });

  it("exposes bounded definition and reference navigation through controls and shortcuts", async () => {
    const user = userEvent.setup();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["def scan():\n    return scan()\n"])),
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = screen.getByRole("textbox", { name: "Code editor" });
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Go to definition" }));
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Find references" }));
    expect(editor).toHaveAttribute("data-definition-request", "1");
    expect(editor).toHaveAttribute("data-references-request", "1");

    await user.keyboard("{F12}");
    await user.keyboard("{Shift>}{F12}{/Shift}");
    expect(editor).toHaveAttribute("data-definition-request", "2");
    expect(editor).toHaveAttribute("data-references-request", "2");
  });

  it("refreshes workspace files when the persistent editor becomes active again", async () => {
    const terminalEntry = {
      path: "from-terminal.py",
      name: "from-terminal.py",
      kind: "file" as const,
      size: 10,
      modifiedAt: "2026-07-16T12:01:00Z",
    };
    const listWorkspace = vi.fn()
      .mockResolvedValueOnce(listing())
      .mockResolvedValueOnce(listing([pythonEntry, terminalEntry]));
    const api = { listWorkspace };
    const view = render(panel(api));

    expect(await screen.findByRole("treeitem", { name: /tool\.py/ })).toBeVisible();
    view.rerender(panel(api, false));
    view.rerender(panel(api, true));

    expect(await screen.findByRole("treeitem", { name: /from-terminal\.py/ })).toBeVisible();
    expect(listWorkspace).toHaveBeenCalledTimes(2);
  });

  it("reloads a clean open tab when Terminal changes the shared workspace", async () => {
    const user = userEvent.setup();
    const downloadWorkspaceFile = vi.fn()
      .mockResolvedValueOnce(new Blob(["print('editor')\n"]))
      .mockResolvedValueOnce(new Blob(["print('terminal')\n"]));
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile };
    const view = render(panel(api));

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    expect(await screen.findByRole("textbox", { name: "Code editor" })).toHaveValue("print('editor')\n");
    view.rerender(panel(api, false));
    view.rerender(panel(api, true));

    await waitFor(() => expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("print('terminal')\n"));
    expect(await screen.findByText("Workspace synchronized: 1 reloaded.")).toBeVisible();
  });

  it("preserves a dirty tab and flags an external Terminal change before save", async () => {
    const user = userEvent.setup();
    const downloadWorkspaceFile = vi.fn()
      .mockResolvedValueOnce(new Blob(["print('editor')\n"]))
      .mockResolvedValueOnce(new Blob(["print('terminal')\n"]));
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile };
    const view = render(panel(api));

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Code editor" }), { target: { value: "print('unsaved research')\n" } });
    view.rerender(panel(api, false));
    view.rerender(panel(api, true));

    expect(await screen.findByText("Newer workspace version detected")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("print('unsaved research')\n");
    expect(screen.getByLabelText("External workspace conflict")).toBeVisible();
  });

  it("never overwrites typing that begins while an external refresh is in flight", async () => {
    const user = userEvent.setup();
    let resolveExternal!: (blob: Blob) => void;
    const external = new Promise<Blob>((resolve) => { resolveExternal = resolve; });
    const downloadWorkspaceFile = vi.fn()
      .mockResolvedValueOnce(new Blob(["print('editor')\n"]))
      .mockReturnValueOnce(external);
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile };
    const view = render(panel(api));

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    view.rerender(panel(api, false));
    view.rerender(panel(api, true));
    await waitFor(() => expect(downloadWorkspaceFile).toHaveBeenCalledTimes(2));
    fireEvent.change(screen.getByRole("textbox", { name: "Code editor" }), { target: { value: "print('typed during refresh')\n" } });
    await act(async () => resolveExternal(new Blob(["print('terminal')\n"])));

    expect(await screen.findByText("Newer workspace version detected")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("print('typed during refresh')\n");
  });

  it("turns a dirty externally deleted file into an explicit recoverable draft", async () => {
    const user = userEvent.setup();
    const downloadWorkspaceFile = vi.fn()
      .mockResolvedValueOnce(new Blob(["print('editor')\n"]))
      .mockRejectedValueOnce(new ApiError("workspace file not found", 404));
    const api = { listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile };
    const view = render(panel(api));

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Code editor" }), { target: { value: "print('keep this')\n" } });
    view.rerender(panel(api, false));
    view.rerender(panel(api, true));

    expect(await screen.findByText("Workspace file was deleted")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("print('keep this')\n");
    await user.click(screen.getByRole("button", { name: "Save as new" }));
    expect(screen.queryByText("Workspace file was deleted")).not.toBeInTheDocument();
    expect(screen.getByText("The deleted workspace file is now an unsaved draft with a new name. Review the path before saving.")).toBeVisible();
  });

  it("explains the shared linked workspace and hands runtime work to Terminal", async () => {
    const user = userEvent.setup();
    const onOpenTerminal = vi.fn();
    const api = {
      listWorkspace: vi.fn().mockResolvedValue(listing([])),
      containerTerminalCapabilities: vi.fn().mockResolvedValue({
        engagementId: "project-1",
        ready: true,
        sourceImage: "docker.io/kalilinux/kali-rolling@sha256:exact",
        installedPackages: ["kali-linux-headless"],
        network: {},
        security: {},
        workspace: "/workspace",
        limits: {},
        idleTimeoutSeconds: 900,
        freshContainer: true,
      }),
    } as unknown as ApiClient;
    render(<DialogProvider><WorkbenchEditorProvider><CodeEditorPanel active api={api} engagementId="project-1" workspacePath="/srv/research/acme" onOpenTerminal={onOpenTerminal} /></WorkbenchEditorProvider></DialogProvider>);

    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Environment" }));
    const dialog = await screen.findByRole("dialog", { name: "Workspace environment" });
    expect(within(dialog).getByText("Linked host folder")).toBeVisible();
    expect(within(dialog).getByText("/srv/research/acme")).toBeVisible();
    expect(await within(dialog).findByText("Kali runtime ready")).toBeVisible();
    await user.click(within(dialog).getByRole("button", { name: "Open Terminal" }));
    expect(onOpenTerminal).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog", { name: "Workspace environment" })).not.toBeInTheDocument();
  });

  it("preserves exact source once and hands an unverified candidate draft to Findings", async () => {
    const user = userEvent.setup();
    const onCreateFindingDraft = vi.fn();
    const promoteWorkspaceFile = vi.fn().mockResolvedValue({ id: "evidence-source", sha256: "a".repeat(64) });
    const api = {
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('candidate')\n"])),
      promoteWorkspaceFile,
    } as unknown as ApiClient;
    render(<DialogProvider><WorkbenchEditorProvider><CodeEditorPanel active api={api} engagementId="project-1" onCreateFindingDraft={onCreateFindingDraft} /></WorkbenchEditorProvider></DialogProvider>);

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Candidate finding" }));
    let confirmation = await screen.findByRole("dialog", { name: "Draft an evidence-backed candidate finding?" });
    expect(confirmation).toHaveTextContent("Nothing is validated or confirmed automatically");
    await user.click(within(confirmation).getByRole("button", { name: "Continue to Findings" }));

    await waitFor(() => expect(onCreateFindingDraft).toHaveBeenCalledTimes(1));
    expect(onCreateFindingDraft).toHaveBeenCalledWith(expect.objectContaining({
      engagementId: "project-1",
      evidenceId: "evidence-source",
      title: "tool.py:1 security observation",
      description: expect.stringContaining("Evidence record: evidence-source"),
    }));
    expect(promoteWorkspaceFile).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Candidate finding" }));
    confirmation = await screen.findByRole("dialog", { name: "Draft an evidence-backed candidate finding?" });
    expect(confirmation).toHaveTextContent("reuse the immutable evidence already preserved");
    await user.click(within(confirmation).getByRole("button", { name: "Continue to Findings" }));
    await waitFor(() => expect(onCreateFindingDraft).toHaveBeenCalledTimes(2));
    expect(promoteWorkspaceFile).toHaveBeenCalledTimes(1);
  });

  it("progressively discloses mobile files and secondary editor actions", async () => {
    const user = userEvent.setup();
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing([])) });

    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    const panelElement = screen.getByRole("textbox", { name: "Code editor" }).closest(".code-editor-panel");
    expect(panelElement).toHaveClass("has-buffer");
    expect(panelElement).not.toHaveAttribute("data-mobile-view", "files");

    const more = screen.getByRole("button", { name: "More editor actions" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    await user.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Editor actions")).toBeInTheDocument();
    await user.click(within(screen.getByLabelText("Editor actions")).getByRole("button", { name: /Find in file/ }));
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveAttribute("data-find-request", "1");
    expect(screen.queryByLabelText("Editor actions")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show editor files" }));
    expect(panelElement).toHaveAttribute("data-mobile-view", "files");
    expect(screen.queryByLabelText("Editor actions")).not.toBeInTheDocument();
    await user.click(within(screen.getByRole("navigation", { name: "Code workspace views" })).getByRole("button", { name: "Editor" }));
    expect(panelElement).not.toHaveAttribute("data-mobile-view", "files");
  });

  it("refuses binary workspace content", async () => {
    const user = userEvent.setup();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob([new Uint8Array([65, 0, 66])])),
    });
    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    expect(await screen.findByText(/^This file is binary, uses an unsupported encoding/)).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Code editor" })).not.toBeInTheDocument();
  });

  it("keeps independent dirty drafts while switching between editor tabs", async () => {
    const user = userEvent.setup();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.clear(editor);
    await user.type(editor, "print('dirty first')");
    expect(within(screen.getByRole("tablist", { name: "Open editor files" })).getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["tool.py"]);
    await user.click(screen.getByRole("button", { name: "New editor file" }));
    expect(within(screen.getByRole("tablist", { name: "Open editor files" })).getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["tool.py", "untitled.txt"]);
    const secondEditor = screen.getByRole("textbox", { name: "Code editor" });
    fireEvent.change(secondEditor, { target: { value: "second draft" } });

    expect(within(screen.getByRole("tablist", { name: "Open editor files" })).getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["tool.py", "untitled.txt"]);
    await user.click(screen.getByRole("tab", { name: /tool\.py/ }));
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("print('dirty first')");
    await user.click(screen.getByRole("tab", { name: /untitled\.txt/i }));
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("second draft");
    expect(screen.getByText(/^2 open · 2 unsaved ·/)).toBeVisible();
  });

  it("quick-opens a recursive workspace result without discarding the current tab", async () => {
    const user = userEvent.setup();
    const searchWorkspace = vi.fn().mockResolvedValue({
      engagementId: "project-1",
      query: "scanner",
      mode: "files",
      matches: [{ path: "src/scanner.py", kind: "path", preview: "src/scanner.py" }],
      scannedFiles: 8,
      truncated: false,
    });
    const downloadWorkspaceFile = vi.fn()
      .mockResolvedValueOnce(new Blob(["print('first')\n"]))
      .mockResolvedValueOnce(new Blob(["def scan():\n    pass\n"]));
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile, searchWorkspace });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    await user.click(screen.getByRole("button", { name: "Search editor files and folders" }));
    const dialog = await screen.findByRole("dialog", { name: "Search workspace" });
    const searchInput = within(dialog).getByRole("combobox", { name: "Find a workspace file" });
    await user.click(searchInput);
    await user.type(searchInput, "scanner");
    await user.click(await within(dialog).findByRole("option", { name: /scanner\.py.*src/ }));

    expect(await screen.findByRole("tab", { name: /scanner\.py/ })).toHaveAttribute("aria-selected", "true");
    expect(within(screen.getByRole("tablist", { name: "Open editor files" })).getAllByRole("tab")).toHaveLength(2);
    expect(screen.getByRole("textbox", { name: "Code editor" })).toHaveValue("def scan():\n    pass\n");
    expect(searchWorkspace).toHaveBeenCalledWith("project-1", "scanner", "files", "", expect.any(AbortSignal));
  });

  it("says which files a contents search could not read in full", async () => {
    const user = userEvent.setup();
    const searchWorkspace = vi.fn().mockResolvedValue({
      engagementId: "project-1", query: "needle", mode: "text", matches: [],
      scannedFiles: 8, unsearchedCount: 2, unsearchedFiles: ["logs/huge.log", "dump.json"], truncated: false,
    });
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile: vi.fn(), searchWorkspace });

    await user.click(await screen.findByRole("button", { name: "Search editor files and folders" }));
    const dialog = await screen.findByRole("dialog", { name: "Search workspace" });
    await user.click(within(dialog).getByRole("button", { name: /^Contents/ }));
    await user.type(within(dialog).getByRole("combobox", { name: "Search workspace text" }), "needle");
    const note = await within(dialog).findByText("Too large to search fully: logs/huge.log and 1 more");
    expect(within(dialog).getByRole("status")).toContainElement(note);
    await user.click(within(dialog).getByRole("button", { name: /^Files/ }));
    expect(note).not.toBeInTheDocument();
  });

  it("waits for a starting project's worker instead of an empty tree, then lists and quick-opens in place", async () => {
    const user = userEvent.setup();
    // The client records each coded 503 with the shared recovery; one probe answers once the worker is up.
    const probe = vi.fn().mockResolvedValue({ answered: true });
    const projectRuntime = new ProjectRuntimeRecovery(probe);
    const starting = (path: string) => {
      projectRuntime.unavailable(path, undefined, "starting");
      return new ApiError("The project runtime is not ready.", 503, undefined, { detail: "The project runtime is not ready.", code: PROJECT_RUNTIME_UNAVAILABLE, reason: "starting", retryable: true });
    };
    const listWorkspace = vi.fn()
      .mockImplementationOnce(async () => { throw starting("engagements/project-1/workspace"); })
      .mockResolvedValue(listing());
    const searchWorkspace = vi.fn()
      .mockImplementationOnce(async () => { throw starting("engagements/project-1/workspace/search?query=tool"); })
      .mockResolvedValue({ engagementId: "project-1", query: "tool", mode: "files", matches: [{ path: "tool.py", kind: "path", preview: "tool.py" }], scannedFiles: 1, truncated: false });
    renderPanel({ listWorkspace, searchWorkspace, downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('a')\n"])), projectRuntime } as unknown as Partial<ApiClient>);

    await waitFor(() => expect(listWorkspace).toHaveBeenCalledTimes(1));
    // Starting is not empty and not a failure: the tree says it is loading.
    expect(screen.queryByText("No files here")).not.toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading files" })).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(projectRuntime.state).toBe("reconnecting");
    expect(await screen.findByRole("treeitem", { name: /tool\.py/ }, { timeout: 4_000 })).toBeVisible();
    expect(listWorkspace).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Search editor files and folders" }));
    const dialog = await screen.findByRole("dialog", { name: "Search workspace" });
    await user.type(within(dialog).getByRole("combobox", { name: "Find a workspace file" }), "tool");
    await waitFor(() => expect(searchWorkspace).toHaveBeenCalledTimes(1));
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    expect(within(dialog).queryByText("No matches")).not.toBeInTheDocument();
    expect(await within(dialog).findByRole("option", { name: /tool\.py/ }, { timeout: 4_000 })).toBeVisible();
    expect(searchWorkspace).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows repository changes and a hardened diff without duplicating Git mutations", async () => {
    const user = userEvent.setup();
    const sourceControlStatus = vi.fn().mockResolvedValue({
      engagementId: "project-1",
      state: "ready",
      branch: "research/fix",
      head: "abcdef123456",
      files: [{
        path: "tool.py",
        indexStatus: "unmodified",
        worktreeStatus: "modified",
      }],
      truncated: false,
      detail: "1 changed path.",
    });
    const sourceControlDiff = vi.fn().mockResolvedValue({
      engagementId: "project-1",
      path: "tool.py",
      staged: false,
      text: "@@ -1 +1 @@\n-print('old')\n+print('new')",
      truncated: false,
      head: "abcdef123456",
    });
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      sourceControlStatus,
      sourceControlDiff,
    });

    await user.click(screen.getByRole("tab", { name: "Changes" }));
    expect(await screen.findByText("research/fix")).toBeVisible();
    expect(screen.getByText("modified")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Working diff" }));

    const changes = screen.getByRole("region", { name: "Workspace changes" });
    expect(within(changes).getByLabelText("Diff contents")).toHaveTextContent("print('new')");
    expect(within(changes).queryByRole("button", { name: /commit|push/i })).not.toBeInTheDocument();
    expect(sourceControlStatus).toHaveBeenCalledWith("project-1", expect.any(AbortSignal));
    expect(sourceControlDiff).toHaveBeenCalledWith("project-1", "tool.py", false, expect.any(AbortSignal));
  });

  it("discovers project tasks and hands exact commands to reviewed execution", async () => {
    const user = userEvent.setup();
    const onRun = vi.fn();
    const api = {
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      workspaceTasks: vi.fn().mockResolvedValue({
        engagementId: "project-1",
        scannedEntries: 12,
        truncated: false,
        tasks: [
          { id: "a".repeat(64), label: "pytest: all discovered tests", command: "python -m pytest", kind: "test", source: "pytest", detail: "3 test files discovered", supported: true },
          { id: "b".repeat(64), label: "VS Code extension task", command: ":", kind: "custom", source: ".vscode/tasks.json", detail: "VS Code task", supported: false, unsupportedReason: "Task type requires a VS Code extension and is not executed by Nebula." },
        ],
      }),
    } as unknown as ApiClient;
    render(<DialogProvider><WorkbenchEditorProvider><CodeEditorPanel active api={api} engagementId="project-1" onRun={onRun} /></WorkbenchEditorProvider></DialogProvider>);

    await user.click(await screen.findByRole("button", { name: "Project tasks" }));
    const dialog = await screen.findByRole("dialog", { name: "Project tasks and tests" });
    const unsupported = within(dialog).getByRole("option", { name: /VS Code extension task/ });
    expect(unsupported).toBeDisabled();
    expect(unsupported).toHaveTextContent("not executed by Nebula");
    await user.click(within(dialog).getByRole("option", { name: /pytest: all discovered tests/ }));

    expect(onRun).toHaveBeenCalledWith(expect.objectContaining({
      source: "set -eu\npython -m pytest\n",
      language: "bash",
      origin: expect.objectContaining({ sourceKind: "workspace_task", sourceLabel: "pytest: all discovered tests" }),
    }));
  });

  it("reviews a saved Python file before opening the isolated debugger", async () => {
    const user = userEvent.setup();
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('debug')\n"])),
      workspaceDebugConfigurations: vi.fn().mockResolvedValue({
        engagementId: "project-1",
        activePath: "tool.py",
        truncated: false,
        configurations: [
          { id: "profile-1", name: "Debug fixture", path: "tool.py", arguments: ["--fixture", "/workspace/sample.bin"], source: ".vscode/launch.json", detail: "VS Code Python launch profile", supported: true },
          { id: "profile-2", name: "Attach live process", arguments: [], source: ".vscode/launch.json", detail: "VS Code launch profile", supported: false, unsupportedReason: "Attach profiles cannot cross Nebula's isolated debug boundary." },
        ],
      }),
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    await user.click(screen.getByRole("button", { name: "More editor actions" }));
    await user.click(screen.getByRole("button", { name: "Debug saved Python" }));

    const debuggerPanel = await screen.findByRole("dialog", { name: "Python debugger" });
    expect(within(debuggerPanel).getByText("Isolated launch review")).toBeVisible();
    expect(within(debuggerPanel).getByText(/project is read-only, networking is disabled/)).toBeVisible();
    expect(within(debuggerPanel).getByRole("button", { name: "Start isolated debugger" })).toBeEnabled();
    expect(await within(debuggerPanel).findByLabelText("Launch profile")).toHaveValue("profile-1");
    expect(within(debuggerPanel).getByLabelText("Python arguments (JSON array)")).toHaveValue('["--fixture","/workspace/sample.bin"]');
    expect(within(debuggerPanel).getByLabelText("Unsupported launch profiles")).toHaveTextContent("Attach profiles cannot cross Nebula's isolated debug boundary.");
  });

  it("registers contextual palette commands that preserve the existing debugger review", async () => {
    const user = userEvent.setup();
    const setContextualCommands = vi.fn();
    const chrome: ChromeContextValue = {
      activityOpen: false,
      paletteOpen: false,
      settingLensOpen: false,
      sidebarCollapsed: false,
      toolbarHost: null,
      openPalette: vi.fn(),
      setActivityOpen: vi.fn(),
      setContextualCommands,
      setPaletteOpen: vi.fn(),
      setToolbarHost: vi.fn(),
      toggleActivity: vi.fn(),
      toggleSidebar: vi.fn(),
    };
    render(<ChromeProvider value={chrome}><DialogProvider><WorkbenchEditorProvider><CodeEditorPanel
      active
      api={{
        listWorkspace: vi.fn().mockResolvedValue(listing()),
        downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('debug')\n"])),
      } as unknown as ApiClient}
      engagementId="project-1"
      onRun={vi.fn()}
    /></WorkbenchEditorProvider></DialogProvider></ChromeProvider>);

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    await waitFor(() => expect(setContextualCommands).toHaveBeenCalled());
    const registrations = setContextualCommands.mock.calls
      .map(([commands]) => commands as ContextualCommand[])
      .filter((commands) => commands.length > 0);
    const commands = registrations.at(-1)!;
    expect(commands.find((command) => command.id === "editor.debug")).toMatchObject({
      disabled: false,
      shortcut: "F5",
    });
    expect(commands.find((command) => command.id === "editor.tasks")).toMatchObject({
      disabled: false,
      shortcut: "Mod+Shift+B",
    });

    act(() => commands.find((command) => command.id === "editor.debug")!.run());
    expect(await screen.findByRole("dialog", { name: "Python debugger" })).toBeVisible();
    expect(screen.getByText("Isolated launch review")).toBeVisible();
  });
  function chooseAutoSave(mode: AutoSaveMode) {
    localStorage.setItem("nebula.editor.preferences.v1", JSON.stringify({ ...DEFAULT_EDITOR_PREFERENCES, autoSave: mode }));
  }

  const savedFile = {
    engagementId: "project-1",
    path: "tool.py",
    size: 13,
    sha256: "c".repeat(64),
    overwritten: true,
  };

  it("auto-saves the open workspace file when focus leaves the editor", async () => {
    chooseAutoSave("onFocusChange");
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn().mockResolvedValue(savedFile);
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.clear(editor);
    await user.type(editor, "print('auto')");
    expect(uploadWorkspaceFile).not.toHaveBeenCalled();

    fireEvent.blur(window);
    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledTimes(1));
    expect(await (uploadWorkspaceFile.mock.calls[0][2] as Blob).text()).toBe("print('auto')");
  });

  it("auto-saves once editing settles when the delay mode is chosen", async () => {
    chooseAutoSave("afterDelay");
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn().mockResolvedValue(savedFile);
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('first')\n"])),
      uploadWorkspaceFile,
    });

    await user.click(await screen.findByRole("treeitem", { name: /tool\.py/ }));
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.clear(editor);
    await user.type(editor, "print('later')");
    await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledTimes(1), { timeout: 4000 });
  });

  it("never auto-saves a draft that has no workspace file yet", async () => {
    chooseAutoSave("onFocusChange");
    const user = userEvent.setup();
    const uploadWorkspaceFile = vi.fn().mockResolvedValue(savedFile);
    renderPanel({
      listWorkspace: vi.fn().mockResolvedValue(listing()),
      uploadWorkspaceFile,
    });

    await user.click((await screen.findAllByRole("button", { name: "New file" }))[0]);
    const editor = await screen.findByRole("textbox", { name: "Code editor" });
    await user.type(editor, "draft");
    fireEvent.blur(window);

    await waitFor(() => expect(screen.getByText("Unsaved draft")).toBeVisible());
    expect(uploadWorkspaceFile).not.toHaveBeenCalled();
  });

  it("shows a clickable path trail and navigable status cells for the active file", async () => {
    const user = userEvent.setup();
    const listWorkspace = vi.fn().mockResolvedValue(listing([{
      path: "scans/scan.py",
      name: "scan.py",
      kind: "file" as const,
      size: 12,
      modifiedAt: "2026-09-20T12:00:00Z",
    }]));
    renderPanel({
      listWorkspace,
      downloadWorkspaceFile: vi.fn().mockResolvedValue(new Blob(["print('x')\n"])),
    });

    await user.click(await screen.findByRole("treeitem", { name: /scan\.py/ }));
    const trail = await screen.findByRole("navigation", { name: "Active file path" });
    expect(within(trail).getByRole("button", { name: "scans" })).toBeVisible();
    expect(trail).toHaveTextContent("scan.py");

    await user.click(within(trail).getByRole("button", { name: "scans" }));
    await waitFor(() => expect(listWorkspace).toHaveBeenCalledWith("project-1", "scans", 0, expect.anything(), 1000));

    await user.click(screen.getByRole("button", { name: /Ln 1, Col 1/ }));
    await user.click(screen.getByRole("button", { name: /UTF-8/ }));
    expect(await screen.findByRole("dialog", { name: "Editor settings and keybindings" })).toBeVisible();
  });
});

describe("a reopened tab whose file has not loaded", () => {
  const seedTab = () => saveEditorSessions({ "project-1": { activeId: "t", primaryId: "t", buffers: [
    { id: "t", filePath: "tool.py", existing: true, content: "print('real')\n", savedContent: "print('real')\n", expectedSha256: "a".repeat(64) },
  ] } });

  it("cannot be edited or saved over the file, and loads on retry", async () => {
    await seedTab();
    const uploadWorkspaceFile = vi.fn();
    const downloadWorkspaceFile = vi.fn().mockRejectedValueOnce(new ApiError("Workspace unreadable", 500)).mockResolvedValue(new Blob(["print('real')\n"]));
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile, uploadWorkspaceFile });
    expect(await screen.findByText(/Could not restore tool\.py: Workspace unreadable/)).toBeVisible();
    expect(screen.getByText("The workspace file is unchanged. Editing starts once it loads.")).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Code editor" })).not.toBeInTheDocument();
    fireEvent.keyDown(document.body, { key: "s", ctrlKey: true });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(uploadWorkspaceFile).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("textbox", { name: "Code editor" })).toHaveValue("print('real')\n");
  });

  it("waits for an idle project instead of failing, and takes no typing meanwhile", async () => {
    await seedTab();
    let ready!: () => void;
    const projectRuntime = { waitForRuntime: vi.fn(() => new Promise<void>((resolve) => { ready = resolve; })) } as unknown as ProjectRuntimeRecovery;
    const downloadWorkspaceFile = vi.fn()
      .mockRejectedValueOnce(new ApiError("Project runtime unavailable", 503, undefined, { code: PROJECT_RUNTIME_UNAVAILABLE }))
      .mockResolvedValue(new Blob(["print('real')\n"]));
    renderPanel({ listWorkspace: vi.fn().mockResolvedValue(listing()), downloadWorkspaceFile, projectRuntime });
    expect(await screen.findByText(/Waiting for the project to start\. tool\.py loads when it does/)).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Code editor" })).not.toBeInTheDocument();
    await act(async () => ready());
    expect(await screen.findByRole("textbox", { name: "Code editor" })).toHaveValue("print('real')\n");
  });
});
