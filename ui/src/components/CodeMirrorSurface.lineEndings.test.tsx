import { act, render } from "@testing-library/react";
import { redo, undo } from "@codemirror/commands";
import { EditorView } from "@codemirror/view";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CodeMirrorSurface } from "./CodeMirrorSurface";
import { withLineEndingsOf } from "./editorLineEndings";

function open(value: string) {
  const onChange = vi.fn();
  const surface = (next: string) => <CodeMirrorSurface active filePath="run.bat" value={next} onChange={onChange} onCursorChange={() => {}} onSave={() => {}} initialViewport={{ anchor: 5, head: 5, top: 0, left: 0 }} />;
  const result = render(surface(value));
  const view = EditorView.findFromDOM(result.container.querySelector(".code-mirror-host")!.shadowRoot!.querySelector(".cm-editor") as HTMLElement)!;
  return {
    view,
    onChange,
    rerender: (next: string) => result.rerender(surface(next)),
    edit: (from: number, to: number, insert: string) => act(() => view.dispatch({ changes: { from, to, insert } })),
    latest: () => onChange.mock.lastCall?.[0],
  };
}

describe("line endings of the open file", () => {
  beforeEach(() => Object.defineProperty(document, "fonts", { configurable: true, value: { ready: Promise.resolve() } }));

  it("opens a CRLF file without a change, keeping the restored cursor", () => {
    const { view, onChange } = open("@echo off\r\necho one\r\n");
    expect(view.state.selection.main.head).toBe(5);
    expect(undo(view)).toBe(false);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("keeps CRLF through typing, a new line, LF paste, undo and redo", () => {
    const file = "@echo off\r\necho one\r\n";
    const editor = open(file);
    editor.edit(0, 0, "x");
    expect(editor.latest()).toBe("x@echo off\r\necho one\r\n");
    editor.edit(1, 1, "one\ntwo\n");
    expect(editor.latest()).toBe("xone\r\ntwo\r\n@echo off\r\necho one\r\n");
    act(() => { undo(editor.view); });
    act(() => { undo(editor.view); });
    // Undone completely, the draft equals the saved file again, so it is not dirty.
    expect(editor.latest()).toBe(file);
    act(() => { redo(editor.view); });
    act(() => { redo(editor.view); });
    expect(editor.latest()).toBe("xone\r\ntwo\r\n@echo off\r\necho one\r\n");
  });

  it("keeps every untouched line's own ending in a mixed file", () => {
    const file = "a\r\nb\nc\r\nd";
    const editor = open(file);
    // A new line takes the ending of the line it is typed into.
    editor.edit(3, 3, "\nB");
    expect(editor.latest()).toBe("a\r\nb\nB\nc\r\nd");
    act(() => { undo(editor.view); });
    expect(editor.latest()).toBe(file);
    // Removing the LF line and undoing brings back its LF, not the common CRLF.
    editor.edit(2, 4, "");
    expect(editor.latest()).toBe("a\r\nc\r\nd");
    act(() => { undo(editor.view); });
    expect(editor.latest()).toBe(file);
  });

  it("takes the endings of a version reloaded from Core", () => {
    const editor = open("a\r\nb\r\n");
    editor.rerender("a\nb\n");
    editor.edit(0, 0, "x");
    expect(editor.latest()).toBe("xa\nb\n");
  });

  it("gives an accepted suggestion the draft's endings, line by line when mixed", () => {
    expect(withLineEndingsOf("a\r\nb\r\n", "a\nB\nc\n")).toBe("a\r\nB\r\nc\r\n");
    expect(withLineEndingsOf("a\r\nb\nc\r\nd\n", "A\nb\nc\nnew\nd\n")).toBe("A\r\nb\nc\r\nnew\nd\n");
  });
});
