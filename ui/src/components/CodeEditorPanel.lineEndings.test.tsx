import "fake-indexeddb/auto";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { EditorView } from "@codemirror/view";
import { beforeEach, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { ProviderHealth } from "../api/types";
import { WorkbenchEditorProvider } from "../state/WorkbenchEditorContext";
import { CodeEditorPanel } from "./CodeEditorPanel";
import { DialogProvider } from "./DialogSystem";

vi.mock("./AIWritingDialog", () => ({
  AIWritingDialog: ({ onApply }: { onApply(result: { content: string }): void }) => <button type="button" onClick={() => onApply({ content: "echo two\necho 2" })}>Apply mock suggestion</button>,
}));

const provider = { id: "provider-1", name: "Local coder", kind: "local", enabled: true, state: "healthy", models: ["local-coder"], capabilities: ["code suggestions"], permitsSensitiveData: true, local: true } as unknown as ProviderHealth;
const uploadWorkspaceFile = vi.fn();
const readText = (blob: Blob) => new Promise<string>((resolve) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result));
  reader.readAsText(blob);
});

/** The real CodeMirror surface over a CRLF file with a repeated line. */
async function openBatchFile() {
  const api = {
    listWorkspace: vi.fn(async () => ({ engagementId: "p", path: "", entries: [{ path: "run.bat", name: "run.bat", kind: "file", size: 32, modifiedAt: "2026-07-16T12:00:00Z" }], offset: 0, total: 1 })),
    downloadWorkspaceFile: vi.fn(async () => new Blob(["echo one\r\nrem x\r\necho one\r\n"])),
    uploadWorkspaceFile,
  } as unknown as ApiClient;
  const { container } = render(<DialogProvider><WorkbenchEditorProvider><CodeEditorPanel active api={api} engagementId="p" providers={[provider]} /></WorkbenchEditorProvider></DialogProvider>);
  await userEvent.click(await screen.findByRole("treeitem", { name: /run\.bat/ }));
  const editor = await waitFor(() => {
    const element = container.querySelector(".code-mirror-host")?.shadowRoot?.querySelector(".cm-editor");
    expect(element).toBeTruthy();
    return element as HTMLElement;
  });
  return EditorView.findFromDOM(editor)!;
}

async function savedText() {
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(uploadWorkspaceFile).toHaveBeenCalledOnce());
  return readText(uploadWorkspaceFile.mock.calls[0][2] as Blob);
}

beforeEach(() => {
  Object.defineProperty(document, "fonts", { configurable: true, value: { ready: Promise.resolve() } });
  uploadWorkspaceFile.mockReset().mockResolvedValue({ path: "run.bat", size: 1, sha256: "b".repeat(64) });
});

it("saves a one-character edit without touching the other lines of a CRLF file", async () => {
  const view = await openBatchFile();
  act(() => view.dispatch({ changes: { from: 0, insert: "x" } }));
  await screen.findByText("Unsaved draft");
  expect(await savedText()).toBe("xecho one\r\nrem x\r\necho one\r\n");
});

it("applies a suggestion to the selected lines of a CRLF file", async () => {
  const view = await openBatchFile();
  const second = view.state.doc.toString().lastIndexOf("echo one");
  act(() => view.dispatch({ selection: { anchor: second, head: second + "echo one".length } }));
  fireEvent.click(screen.getByRole("button", { name: "More editor actions" }));
  fireEvent.click(screen.getByRole("button", { name: "Suggest" }));
  fireEvent.click(await screen.findByRole("button", { name: "Apply mock suggestion" }));
  expect(await savedText()).toBe("echo one\r\nrem x\r\necho two\r\necho 2\r\n");
});
