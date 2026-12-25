import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { SelectionActionsProvider } from "./SelectionActionsProvider";
import {
  createHashedSelectionAttachment,
  createSelectionDraft,
  readDomSelection,
  readTextControlSelection,
  SELECTION_TEXT_LIMIT,
} from "./selectionActions";
import { bindXtermSelectionActions } from "./xtermSelectionAdapter";

function selectNodeText(node: Node, start = 0, end = node.textContent?.length ?? 0): Selection {
  const range = document.createRange();
  range.setStart(node, start);
  range.setEnd(node, end);
  const selection = document.getSelection() as Selection;
  selection.removeAllRanges();
  selection.addRange(range);
  return selection;
}

describe("selection actions on resize", () => {
  it("keeps a focused text box's caret, so WebKit keeps the keystrokes typed next", () => {
    render(<SelectionActionsProvider onAsk={vi.fn()} onAddNote={vi.fn()}><textarea aria-label="Composer" defaultValue="Draft" /><p>Plain text</p></SelectionActionsProvider>);
    const composer = screen.getByRole("textbox", { name: "Composer" }) as HTMLTextAreaElement;
    composer.focus();
    composer.setSelectionRange(5, 5);
    const clear = vi.spyOn(Selection.prototype, "removeAllRanges");
    try {
      fireEvent(window, new Event("resize"));
      expect(clear).not.toHaveBeenCalled();
      // Elsewhere a resize still clears a stale page selection with its popover.
      composer.blur();
      selectNodeText(screen.getByText("Plain text").firstChild!);
      fireEvent(window, new Event("resize"));
      expect(clear).toHaveBeenCalled();
    } finally {
      clear.mockRestore();
    }
  });
});

describe("selection actions", () => {
  it("bounds exact text and marks a truncated draft", () => {
    const text = `λ${"x".repeat(SELECTION_TEXT_LIMIT + 10)}`;
    const draft = createSelectionDraft({
      text,
      source: { kind: "test", label: "Test" },
    });
    expect(draft).toMatchObject({
      text: text.slice(0, SELECTION_TEXT_LIMIT),
      originalLength: text.length,
      truncated: true,
    });
  });

  it("reads the text beside a report selection, so repeated text has one place", () => {
    render(<div data-selection-source-kind="report_section" data-selection-source-id="r1:steps">{"Device: [Not provided]\nBuild: [Not provided]\n"}</div>);
    const node = screen.getByText(/Device:/).firstChild!;
    expect(readDomSelection(selectNodeText(node, 30, 44))).toMatchObject({
      text: "[Not provided]",
      context: { before: "Device: [Not provided]\nBuild: ", after: "\n" },
    });
  });

  it("does not split a Unicode surrogate pair at the limit", () => {
    const draft = createSelectionDraft({
      text: "a😀b",
      source: { kind: "test", label: "Test" },
    }, 2);
    expect(draft?.text).toBe("a");
    expect(draft?.truncated).toBe(true);
  });

  it("creates the exact SHA-256 chat attachment only on explicit conversion", async () => {
    const draft = createSelectionDraft({
      text: "λ selected",
      source: { kind: "terminal", id: "terminal-1", label: "Terminal" },
    });
    expect(await createHashedSelectionAttachment(draft as NonNullable<typeof draft>)).toEqual({
      sourceKind: "terminal",
      sourceId: "terminal-1",
      sourceLabel: "Terminal",
      text: "λ selected",
      sha256: "42892eb01060e5fa36ee4a1eb5d82344e09f38dc42a4d95f903174ebd54c0582",
      truncated: false,
    });
  });

  it("hashes and transmits boundary whitespace as exact selected context", async () => {
    const text = "\n  λ selected context  \t\n";
    const draft = createSelectionDraft({
      text,
      source: { kind: "document", label: "Document selection" },
    });

    const attachment = await createHashedSelectionAttachment(
      draft as NonNullable<typeof draft>,
    );

    expect(attachment.text).toBe(text);
    expect(attachment.sha256).toBe(
      "7c5bed747dbf110edd9f1269c27337b29a74a35722d08ad2b261e6c511c778af",
    );
  });

  it("creates selected-context hashes without Web Crypto on a LAN HTTP origin", async () => {
    const originalCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", undefined);
    const draft = createSelectionDraft({
      text: "LAN selection",
      source: { kind: "terminal", label: "Terminal" },
    });

    const attachment = await createHashedSelectionAttachment(
      draft as NonNullable<typeof draft>,
    );

    expect(attachment.sha256).toBe(
      "633cb283b483eb2b2e6fa1104caabb062e6b610ddf54842837a689d3dad5f04c",
    );
    vi.stubGlobal("crypto", originalCrypto);
  });

  it("rejects password and explicitly sensitive DOM selections", () => {
    const password = document.createElement("input");
    password.type = "password";
    password.value = "never copy this";
    document.body.append(password);
    password.setSelectionRange(0, password.value.length);
    expect(readTextControlSelection(password)).toBeUndefined();

    const sensitive = document.createElement("span");
    sensitive.dataset.nebulaSensitive = "true";
    sensitive.textContent = "secret rendered value";
    document.body.append(sensitive);
    expect(readDomSelection(selectNodeText(sensitive.firstChild as Text))).toBeUndefined();
    password.remove();
    sensitive.remove();
  });

  it("rejects one-time codes and marked token fields but keeps ordinary read-only text", () => {
    const code = document.createElement("input");
    code.autocomplete = "one-time-code";
    code.value = "123456";
    const token = document.createElement("input");
    token.readOnly = true;
    token.dataset.nebulaSensitive = "";
    token.value = "nst_SYNTHETIC1096_token";
    const ordinary = document.createElement("input");
    ordinary.readOnly = true;
    ordinary.value = "http://core.test/api/v1/storage/events";
    document.body.append(code, token, ordinary);
    for (const control of [code, token, ordinary]) control.setSelectionRange(0, control.value.length);
    expect(readTextControlSelection(code)).toBeUndefined();
    expect(readTextControlSelection(token)).toBeUndefined();
    expect(readTextControlSelection(ordinary)?.text).toBe(ordinary.value);

    const pairing = document.createElement("div");
    pairing.dataset.nebulaSensitive = "";
    pairing.innerHTML = "<strong>Scan</strong><code>http://core.test/#pair=PAIRSECRET1096</code>";
    document.body.append(pairing);
    expect(readDomSelection(selectNodeText(pairing.querySelector("code")!.firstChild as Text))).toBeUndefined();
    for (const element of [code, token, ordinary, pairing]) element.remove();
  });

  it("opens draft-only Ask and Take note actions with source metadata", async () => {
    const user = userEvent.setup();
    const onAsk = vi.fn();
    const onAddNote = vi.fn();
    render(<SelectionActionsProvider onAsk={onAsk} onAddNote={onAddNote}>
      <p data-selection-source-kind="finding" data-selection-source-id="finding-7" data-selection-source-label="Finding 7">
        exact λ text
      </p>
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("exact λ text");
    selectNodeText(paragraph.firstChild as Text, 6, 12);
    fireEvent.pointerUp(paragraph);
    expect(screen.getByRole("toolbar", { name: "Selected text actions" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Ask Nebula" }));
    expect(onAsk).toHaveBeenCalledWith(expect.objectContaining({
      text: "λ text",
      source: { kind: "finding", id: "finding-7", label: "Finding 7" },
    }));
    expect(onAddNote).not.toHaveBeenCalled();
    const exitingToolbar = screen.getByRole("toolbar", { name: "Selected text actions" });
    expect(exitingToolbar.className).toContain("exiting");
    fireEvent.animationEnd(exitingToolbar);
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull());

    selectNodeText(paragraph.firstChild as Text, 0, 5);
    fireEvent.pointerUp(paragraph);
    await user.click(screen.getByRole("button", { name: "Take note" }));
    expect(onAddNote).toHaveBeenCalledWith(expect.objectContaining({ text: "exact" }));
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull());
  });

  it("leaves the caret to a text box the action focused", async () => {
    const user = userEvent.setup();
    render(<SelectionActionsProvider onAsk={() => screen.getByRole("textbox", { name: "Question" }).focus()} onAddNote={vi.fn()}>
      <p>selected title</p>
      <textarea aria-label="Question" />
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("selected title");
    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);
    await user.click(screen.getByRole("button", { name: "Ask Nebula" }));
    fireEvent.animationEnd(screen.getByRole("toolbar", { name: "Selected text actions" }));
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull());
    expect(screen.getByRole("textbox", { name: "Question" })).toHaveFocus();
    // WebKit uses the document selection as the focused box's caret; clearing it drops typing.
    expect(document.getSelection()?.rangeCount).toBe(1);

    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);
    await user.click(screen.getByRole("button", { name: "Take note" }));
    fireEvent.animationEnd(screen.getByRole("toolbar", { name: "Selected text actions" }));
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull());
    expect(document.getSelection()?.rangeCount).toBe(0);
  });

  it("keeps actions available while the selected surface scrolls", () => {
    render(<SelectionActionsProvider onAsk={vi.fn()}>
      <p>selection that remains actionable</p>
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("selection that remains actionable");
    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);

    fireEvent.scroll(document);

    expect(screen.getByRole("toolbar", { name: "Selected text actions" })).toBeVisible();
  });

  it("clears the browser selection when Escape dismisses the actions", () => {
    render(<SelectionActionsProvider onAsk={vi.fn()}>
      <p>selection to dismiss</p>
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("selection to dismiss");
    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);
    expect(screen.getByRole("toolbar", { name: "Selected text actions" })).toBeVisible();

    fireEvent.keyDown(document, { key: "Escape" });

    expect(document.getSelection()?.rangeCount).toBe(0);
    expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull();
  });

  it("does not cover controls that opt out of selected-text actions", () => {
    render(<SelectionActionsProvider onAsk={vi.fn()}>
      <p>actionable transcript text</p>
      <textarea aria-label="Composer" data-selection-actions-disabled="true" defaultValue="draft message" />
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("actionable transcript text");
    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);
    expect(screen.getByRole("toolbar", { name: "Selected text actions" })).toBeVisible();

    const composer = screen.getByRole("textbox", { name: "Composer" }) as HTMLTextAreaElement;
    composer.setSelectionRange(0, composer.value.length);
    fireEvent.select(composer);

    expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull();
  });

  it("dismisses the selection actions after copying", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(<SelectionActionsProvider onAsk={vi.fn()}>
      <p>copy this text</p>
    </SelectionActionsProvider>);
    const paragraph = screen.getByText("copy this text");
    selectNodeText(paragraph.firstChild as Text);
    fireEvent.pointerUp(paragraph);

    await user.click(screen.getByRole("button", { name: "Copy" }));

    expect(writeText).toHaveBeenCalledWith("copy this text");
    const toolbar = screen.getByRole("toolbar", { name: "Selected text actions" });
    expect(toolbar.className).toContain("exiting");
    fireEvent.animationEnd(toolbar);
    await waitFor(() => expect(screen.queryByRole("toolbar", { name: "Selected text actions" })).toBeNull());
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: originalClipboard });
  });

  it("offers mandatory reviewed Run only for terminal selections", async () => {
    const user = userEvent.setup();
    const onRun = vi.fn();
    const { unmount } = render(<SelectionActionsProvider onAsk={vi.fn()} onRun={onRun}>
      <code data-selection-source-kind="terminal" data-selection-source-id="terminal-1" data-selection-source-label="Terminal selection">whoami</code>
    </SelectionActionsProvider>);
    const terminal = screen.getByText("whoami");
    selectNodeText(terminal.firstChild as Text);
    fireEvent.pointerUp(terminal);
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onRun).toHaveBeenCalledWith(expect.objectContaining({
      text: "whoami",
      source: { kind: "terminal", id: "terminal-1", label: "Terminal selection" },
    }));
    unmount();

    render(<SelectionActionsProvider onAsk={vi.fn()} onRun={onRun}>
      <p data-selection-source-kind="finding" data-selection-source-label="Finding">do not execute prose</p>
    </SelectionActionsProvider>);
    const finding = screen.getByText("do not execute prose");
    selectNodeText(finding.firstChild as Text);
    fireEvent.pointerUp(finding);
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  });

  it("adapts xterm's public selection API without sending it", async () => {
    let selectionListener: () => void = () => undefined;
    const present = vi.fn();
    const dispose = vi.fn();
    const terminal = {
      element: document.createElement("div"),
      getSelection: () => "whoami\n",
      hasSelection: () => true,
      onSelectionChange(listener: () => void) {
        selectionListener = listener;
        return { dispose };
      },
    };
    const binding = bindXtermSelectionActions(terminal, present, {
      source: { kind: "terminal", id: "terminal-1", label: "Terminal" },
    });
    selectionListener();
    await vi.waitFor(() => {
      expect(present).toHaveBeenCalledWith(expect.objectContaining({
        text: "whoami\n",
        source: { kind: "terminal", id: "terminal-1", label: "Terminal" },
      }));
    });
    fireEvent.pointerUp(terminal.element);
    await vi.waitFor(() => expect(present).toHaveBeenCalledTimes(2));
    binding.dispose();
    expect(dispose).toHaveBeenCalledOnce();
    fireEvent.pointerUp(terminal.element);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(present).toHaveBeenCalledTimes(2);
  });
});

it("keeps a new selection usable while the previous context action exits", () => {
  const onAsk = vi.fn(); const onAddContext = vi.fn();
  render(<SelectionActionsProvider onAsk={onAsk} onAddContext={onAddContext}><p>first selection</p><p>next selection</p></SelectionActionsProvider>);
  const first = screen.getByText("first selection");
  selectNodeText(first.firstChild as Text); fireEvent.pointerUp(first);
  fireEvent.click(screen.getByRole("button", { name: "Add context to chat" }));
  expect(onAddContext).toHaveBeenCalledWith(expect.objectContaining({ text: "first selection" }));
  const next = screen.getByText("next selection");
  selectNodeText(next.firstChild as Text); fireEvent.pointerUp(next);
  expect(screen.getByRole("toolbar").className).not.toContain("exiting");
  fireEvent.click(screen.getByRole("button", { name: "Ask Nebula" }));
  expect(onAsk).toHaveBeenCalledWith(expect.objectContaining({ text: "next selection" }));
});

describe("Add to Butler with a note", () => {
  const toButler = () => ({ kind: "conversation", label: "Butler thread: Stall", metadata: { recipient: "butler" } });
  it("adds the selection with the operator's note", () => {
    const onAddContext = vi.fn();
    render(<SelectionActionsProvider onAsk={vi.fn()} onAddContext={onAddContext} resolveSource={toButler}><p>412 ms gap</p></SelectionActionsProvider>);
    const text = screen.getByText("412 ms gap");
    selectNodeText(text.firstChild as Text); fireEvent.pointerUp(text);
    fireEvent.click(screen.getByRole("button", { name: "Add to Butler…" }));
    expect(onAddContext).not.toHaveBeenCalled();
    const note = screen.getByRole("textbox", { name: "Your note on this excerpt" });
    fireEvent.change(note, { target: { value: "  compare with the 90 ms runs " } });
    fireEvent.keyDown(note, { key: "Enter" });
    expect(onAddContext).toHaveBeenCalledWith(expect.objectContaining({ text: "412 ms gap", note: "compare with the 90 ms runs" }));
  });
  it("adds without a note, or goes back to the menu", () => {
    const onAddContext = vi.fn();
    render(<SelectionActionsProvider onAsk={vi.fn()} onAddContext={onAddContext} resolveSource={toButler}><p>excerpt</p></SelectionActionsProvider>);
    const text = screen.getByText("excerpt");
    selectNodeText(text.firstChild as Text); fireEvent.pointerUp(text);
    fireEvent.click(screen.getByRole("button", { name: "Add to Butler…" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByRole("button", { name: "Add to Butler…" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Add to Butler…" }));
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(onAddContext).toHaveBeenCalledWith(expect.objectContaining({ text: "excerpt", note: undefined }));
  });
  it("opens after an iPhone long-press selection, which sends no pointerup", () => {
    vi.useFakeTimers();
    try {
      const onAddContext = vi.fn();
      render(<SelectionActionsProvider onAsk={vi.fn()} onAddContext={onAddContext} resolveSource={toButler}><p>412 ms gap</p><textarea aria-label="Composer" defaultValue="Draft" /></SelectionActionsProvider>);
      const text = screen.getByText("412 ms gap");
      fireEvent.pointerDown(text, { pointerType: "touch" });
      fireEvent.pointerCancel(text, { pointerType: "touch" });
      selectNodeText(text.firstChild as Text, 0, 3);
      fireEvent(document, new Event("selectionchange"));
      // Dragging a handle keeps changing the selection; the actions wait for it to settle.
      selectNodeText(text.firstChild as Text);
      fireEvent(document, new Event("selectionchange"));
      act(() => { vi.advanceTimersByTime(300); });
      fireEvent.click(screen.getByRole("button", { name: "Add to Butler…" }));
      fireEvent.click(screen.getByRole("button", { name: "Add" }));
      expect(onAddContext).toHaveBeenCalledWith(expect.objectContaining({ text: "412 ms gap" }));
      // A caret moving in a text box is typing, not a selection to act on.
      const composer = screen.getByRole("textbox", { name: "Composer" }) as HTMLTextAreaElement;
      fireEvent.pointerDown(composer, { pointerType: "touch" });
      composer.focus();
      composer.setSelectionRange(2, 2);
      fireEvent(document, new Event("selectionchange"));
      act(() => { vi.advanceTimersByTime(300); });
      expect(screen.queryByRole("button", { name: "Add to Butler…" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
  it("leaves a mouse selection to pointerup", () => {
    vi.useFakeTimers();
    try {
      render(<SelectionActionsProvider onAsk={vi.fn()} onAddContext={vi.fn()} resolveSource={toButler}><p>excerpt</p></SelectionActionsProvider>);
      const text = screen.getByText("excerpt");
      fireEvent.pointerDown(text, { pointerType: "mouse" });
      selectNodeText(text.firstChild as Text);
      fireEvent(document, new Event("selectionchange"));
      act(() => { vi.advanceTimersByTime(300); });
      expect(screen.queryByRole("button", { name: "Add to Butler…" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
  it("Escape in the note box goes back to the menu", () => {
    render(<SelectionActionsProvider onAsk={vi.fn()} onAddContext={vi.fn()} resolveSource={toButler}><p>excerpt</p></SelectionActionsProvider>);
    const text = screen.getByText("excerpt");
    selectNodeText(text.firstChild as Text); fireEvent.pointerUp(text);
    fireEvent.click(screen.getByRole("button", { name: "Add to Butler…" }));
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Your note on this excerpt" }), { key: "Escape" });
    expect(screen.queryByRole("textbox", { name: "Your note on this excerpt" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add to Butler…" })).toBeTruthy();
  });
});
