import { EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { describe, expect, it, vi } from "vitest";
import { enclosingScopes, stickyScroll } from "./editorStickyScroll";

function state(doc: string, tabSize: number) {
  return EditorState.create({ doc, extensions: [EditorState.tabSize.of(tabSize)] });
}

const python = [
  "class WorkspaceScan:",
  "    def run(self, root):",
  "        if root.exists():",
  "            return scan(root)",
  "    def other(self):",
  "        return 0",
].join("\n");

describe("sticky scroll scopes", () => {
  it("lists the declarations enclosing a line, outermost first", () => {
    expect(enclosingScopes(state(python, 4), 4)).toEqual([1, 2, 3]);
  });

  it("keeps only the outermost declarations when nesting runs deeper than the limit", () => {
    expect(enclosingScopes(state(python, 4), 4, 2)).toEqual([1, 2]);
  });

  it("skips sibling statements that do not open a block", () => {
    const doc = [
      "function outer() {",
      "  setup();",
      "  if (ready) {",
      "    run();",
      "  }",
      "  teardown();",
      "  finish();",
    ].join("\n");
    expect(enclosingScopes(state(doc, 2), 7)).toEqual([1]);
  });

  it("has no scopes for a top-level line", () => {
    expect(enclosingScopes(state(python, 4), 1)).toEqual([]);
  });
});

it("shows the new header after a replacement that keeps its line number", async () => {
  const view = new EditorView({ state: EditorState.create({ doc: python, extensions: [EditorState.tabSize.of(4), stickyScroll()] }), parent: document.body });
  try {
    const top = view.lineBlockAt(view.state.doc.line(3).from).top;
    view.scrollDOM.scrollTop = top + 1;
    view.scrollDOM.dispatchEvent(new Event("scroll"));
    const headers = () => [...view.dom.querySelectorAll(".cm-nebula-sticky-line")].map((line) => line.textContent);
    expect(headers()[0]).toBe("1class WorkspaceScan:");
    view.dispatch({ changes: { from: 6, to: 19, insert: "FolderScan" } });
    await vi.waitFor(() => expect(headers()[0]).toBe("1class FolderScan:"));
  } finally { view.destroy(); }
});
