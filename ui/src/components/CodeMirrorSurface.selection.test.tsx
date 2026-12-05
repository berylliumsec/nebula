import { act, fireEvent, render, screen } from "@testing-library/react";
import { EditorView } from "@codemirror/view";
import { describe, expect, it, vi } from "vitest";
import { CodeMirrorSurface } from "./CodeMirrorSurface";
import { SelectionActionsProvider } from "./selection/SelectionActionsProvider";

describe("CodeMirror selection actions", () => {
  it("offers Ask for text highlighted inside the shadow-root editor", async () => {
    Object.defineProperty(document, "fonts", { configurable: true, value: { ready: Promise.resolve() } });
    const onAsk = vi.fn();
    const result = render(<div data-selection-recipient="butler"><SelectionActionsProvider onAsk={onAsk}>
      <CodeMirrorSurface active filePath="notes/defect.md" value={"first line\nsecond line\n"} onChange={() => {}} onCursorChange={() => {}} onSave={() => {}} />
    </SelectionActionsProvider></div>);
    const host = result.container.querySelector(".code-mirror-host")!;
    const view = EditorView.findFromDOM(host.shadowRoot!.querySelector(".cm-editor") as HTMLElement)!;

    // Typing never opens the toolbar.
    fireEvent.keyUp(host, { key: "x" });
    await act(() => new Promise((resolve) => requestAnimationFrame(resolve)));
    expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull();

    act(() => view.dispatch({ selection: { anchor: 0, head: 10 } }));
    fireEvent.pointerUp(host);
    const ask = await screen.findByRole("button", { name: "Ask Nebula" });
    fireEvent.click(ask);
    expect(onAsk).toHaveBeenCalledWith(expect.objectContaining({
      text: "first line",
      source: expect.objectContaining({ kind: "workspace_file", id: "notes/defect.md", label: "defect.md", metadata: { recipient: "butler" } }),
    }));
  });
});
