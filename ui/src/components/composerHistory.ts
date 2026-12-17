import { useCallback, useEffect, useRef, type KeyboardEvent } from "react";

/**
 * ↑/↓ recall of the operator's earlier messages in the open conversation, shared
 * by the chat composer, Butler mode and the Butler pane.
 *
 * ↑ in an empty composer recalls the newest message; each further ↑ (with the caret
 * on the first line) steps one message back. ↓ (caret on the last line) steps
 * forward and, past the newest, empties the composer again. Editing a recalled
 * message ends the walk, so ↑/↓ move the caret as usual from then on.
 */
export type ComposerHistoryStep = { index: number; draft: string };

/** `entries` run oldest first; `index` is the recalled entry, or -1 when not walking. */
export function stepComposerHistory(input: {
  key: string;
  entries: readonly string[];
  index: number;
  draft: string;
  selectionStart: number;
  selectionEnd: number;
}): ComposerHistoryStep | undefined {
  const { key, entries, draft, selectionStart, selectionEnd } = input;
  if (key !== "ArrowUp" && key !== "ArrowDown") return undefined;
  const walking = input.index >= 0 && input.index < entries.length && entries[input.index] === draft;
  if (!walking && draft.length > 0) return undefined;
  if (selectionStart !== selectionEnd) return undefined;
  if (key === "ArrowUp") {
    if (draft.slice(0, selectionStart).includes("\n")) return undefined;
    const from = walking ? input.index : entries.length;
    // Skip repeats of the message already shown, so one ↑ always shows something new.
    let next = from - 1;
    while (next >= 0 && entries[next] === draft) next -= 1;
    return next >= 0 ? { index: next, draft: entries[next] } : { index: walking ? input.index : -1, draft };
  }
  if (!walking) return undefined;
  if (draft.slice(selectionEnd).includes("\n")) return undefined;
  let next = input.index + 1;
  while (next < entries.length && entries[next] === draft) next += 1;
  return next < entries.length ? { index: next, draft: entries[next] } : { index: -1, draft: "" };
}

/**
 * Returns a keydown handler for the composer textarea. It returns true when it
 * consumed the key; call it after the composer's own menus have had the key.
 * `resetKey` (the conversation id) ends any walk when the conversation changes.
 */
export function useComposerHistory({ entries, draft, setDraft, resetKey }: {
  entries: readonly string[];
  draft: string;
  setDraft: (value: string) => void;
  resetKey?: string;
}): (event: KeyboardEvent<HTMLTextAreaElement>) => boolean {
  const index = useRef(-1);
  useEffect(() => { index.current = -1; }, [resetKey]);
  return useCallback((event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.nativeEvent.isComposing) return false;
    const control = event.currentTarget;
    const step = stepComposerHistory({
      key: event.key,
      entries,
      index: index.current,
      draft,
      selectionStart: control.selectionStart ?? draft.length,
      selectionEnd: control.selectionEnd ?? draft.length,
    });
    if (!step) return false;
    // An empty textarea has no caret movement to consume the key, so WebKit can pass
    // it through to the scrolling transcript; keep it with the composer.
    event.preventDefault();
    index.current = step.index;
    if (step.draft !== draft) {
      setDraft(step.draft);
      globalThis.requestAnimationFrame?.(() => control.setSelectionRange(step.draft.length, step.draft.length));
    }
    return true;
  }, [entries, draft, setDraft]);
}
