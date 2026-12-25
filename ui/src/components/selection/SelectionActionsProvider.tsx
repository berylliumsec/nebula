import {
  createContext,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Clipboard, MessageSquarePlus, MessageSquareText, NotebookPen, Play, Sparkles } from "lucide-react";
import styles from "./SelectionActionsProvider.module.css";
import {
  copySelectionText,
  createSelectionDraft,
  isSelectableTextControl,
  readDomSelection,
  readTextControlSelection,
  SELECTION_NOTE_LIMIT,
  SELECTION_TEXT_LIMIT,
  type DomSelectionOptions,
  type PresentSelectionInput,
  type SelectionActionDraft,
} from "./selectionActions";
import { dialogObstacles, placeSelectionToolbar, type ToolbarPlacement } from "./toolbarPlacement";
import { REPORT_SELECTION_EVENT, REPORT_SELECTION_KIND, type ReportSelectionRequest } from "./reportSelection";
import { logCaughtDiagnostic } from "../../diagnostics";

interface SelectionActionsContextValue {
  presentSelection(selection: PresentSelectionInput): void;
  dismissSelection(): void;
}

/** How long a touch selection must stay still before its actions open. */
const TOUCH_SELECTION_SETTLE_MS = 250;

const SelectionActionsContext = createContext<SelectionActionsContextValue | undefined>(undefined);

export interface SelectionActionsProviderProps extends DomSelectionOptions {
  children: ReactNode;
  /** Opens an editable assistant draft. The provider never submits a turn. */
  onAsk: (draft: SelectionActionDraft) => void;
  /** Captures selected text as a project note. Omit to hide Take note. */
  onAddContext?: (draft: SelectionActionDraft) => void;
  onAddNote?: (draft: SelectionActionDraft) => void;
  /** Opens mandatory reviewed execution for explicitly runnable selections. */
  onRun?: (draft: SelectionActionDraft) => void;
  onCopyError?: (error: Error) => void;
}

export function useSelectionActions(): SelectionActionsContextValue {
  const value = useContext(SelectionActionsContext);
  if (!value) throw new Error("useSelectionActions must be used inside SelectionActionsProvider.");
  return value;
}

/** Lets optional surfaces, including isolated component tests, bind when a provider is present. */
export function useOptionalSelectionActions(): SelectionActionsContextValue | undefined {
  return useContext(SelectionActionsContext);
}

export function SelectionActionsProvider({
  children,
  onAsk,
  onAddContext,
  onAddNote,
  onRun,
  onCopyError,
  limit = SELECTION_TEXT_LIMIT,
  isSensitive,
  resolveSource,
}: SelectionActionsProviderProps) {
  const [draft, setDraft] = useState<SelectionActionDraft>();
  // The note being written for a selection added to Butler; undefined while the menu shows.
  const [noting, setNoting] = useState<{ draft: SelectionActionDraft; text: string }>();
  const [isExiting, setIsExiting] = useState(false);
  const popoverRef = useRef<HTMLDivElement>(null);
  const exitTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const domOptions = useMemo(() => ({ limit, isSensitive, resolveSource }), [limit, isSensitive, resolveSource]);

  const presentSelection = useCallback((selection: PresentSelectionInput) => {
    if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
    setIsExiting(false);
    setDraft(createSelectionDraft(selection, limit));
  }, [limit]);
  const closeActions = useCallback(() => {
    if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
    exitTimerRef.current = undefined;
    setIsExiting(false);
    setDraft(undefined);
  }, []);
  const dismissSelection = useCallback(() => {
    document.getSelection()?.removeAllRanges();
    closeActions();
  }, [closeActions]);
  const exitFocusRef = useRef<Element | null>(null);
  const finishExit = useCallback(() => {
    const focused = document.activeElement;
    // An action such as Ask Nebula can focus its own text box before the exit
    // finishes. The document selection is then that box's caret, and WebKit
    // drops every keystroke once it is cleared, so the box keeps it.
    const tookTyping = isSelectableTextControl(focused) || (focused instanceof HTMLElement && focused.isContentEditable);
    if (focused !== exitFocusRef.current && tookTyping) closeActions();
    else dismissSelection();
  }, [closeActions, dismissSelection]);
  const dismissSelectionElegantly = useCallback(() => {
    if (isExiting) return;
    exitFocusRef.current = document.activeElement;
    setIsExiting(true);
    // animationend handles normal browsers; the timer also covers interrupted
    // animations and DOM environments that do not dispatch animation events.
    exitTimerRef.current = setTimeout(finishExit, 180);
  }, [finishExit, isExiting]);

  useEffect(() => () => {
    if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
  }, []);

  useEffect(() => {
    const readFrom = (target: EventTarget | null) => {
      if (popoverRef.current?.contains(target as Node | null)) return;
      if (
        target instanceof Element
        && target.closest("[data-selection-actions-disabled]")
      ) {
        setDraft(undefined);
        return;
      }
      const next = isSelectableTextControl(target)
        ? readTextControlSelection(target, domOptions)
        : readDomSelection(document.getSelection(), domOptions);
      if (next) {
        // A new selection supersedes an earlier action's exit animation.
        if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
        exitTimerRef.current = undefined;
        setIsExiting(false);
      }
      setDraft(next);
    };
    const read = (event: Event) => {
      if (event instanceof KeyboardEvent && event.key === "Escape") return;
      readFrom(event.target);
    };
    // iOS hands a long-press selection to its own text interaction: the page
    // gets pointercancel instead of pointerup, and dragging the handles sends
    // no pointer events at all. After a touch, the selection itself opens the
    // actions once the operator stops adjusting it.
    let touched = false;
    let settle: ReturnType<typeof setTimeout> | undefined;
    const readTouchSelection = () => {
      if (!touched) return;
      clearTimeout(settle);
      settle = setTimeout(() => {
        const selection = document.getSelection();
        const focused = document.activeElement;
        // A text box's caret moves are typing, not a selection to act on.
        if (!selection || selection.isCollapsed || isSelectableTextControl(focused) || (focused instanceof HTMLElement && focused.isContentEditable)) return;
        const anchor = selection.anchorNode;
        readFrom(anchor instanceof Element ? anchor : anchor?.parentElement ?? null);
      }, TOUCH_SELECTION_SETTLE_MS);
    };
    const dismissForPointer = (event: PointerEvent) => {
      touched = event.pointerType === "touch" || event.pointerType === "pen";
      if (!popoverRef.current?.contains(event.target as Node | null)) setDraft(undefined);
    };
    const dismissForEscape = (event: KeyboardEvent) => {
      // Escape in the note box goes back to the menu; its own handler does that.
      if (event.target instanceof HTMLTextAreaElement && popoverRef.current?.contains(event.target)) return;
      if (event.key === "Escape") dismissSelection();
    };
    document.addEventListener("pointerdown", dismissForPointer, true);
    document.addEventListener("pointerup", read, true);
    document.addEventListener("keyup", read, true);
    document.addEventListener("select", read, true);
    document.addEventListener("keydown", dismissForEscape, true);
    document.addEventListener("selectionchange", readTouchSelection);
    // A resize (on a phone, often the software keyboard opening) only moves
    // the popover. While a text box has focus the document selection is its
    // caret, and WebKit drops every keystroke once that is cleared.
    const dismissForResize = () => {
      const focused = document.activeElement;
      // Writing a note opens a phone's keyboard; the note box stays open.
      if (focused && popoverRef.current?.contains(focused)) return;
      if (isSelectableTextControl(focused) || (focused instanceof HTMLElement && focused.isContentEditable)) closeActions();
      else dismissSelection();
    };
    globalThis.addEventListener("resize", dismissForResize);
    return () => {
      document.removeEventListener("pointerdown", dismissForPointer, true);
      document.removeEventListener("pointerup", read, true);
      document.removeEventListener("keyup", read, true);
      document.removeEventListener("select", read, true);
      document.removeEventListener("keydown", dismissForEscape, true);
      document.removeEventListener("selectionchange", readTouchSelection);
      clearTimeout(settle);
      globalThis.removeEventListener("resize", dismissForResize);
    };
  }, [closeActions, dismissSelection, domOptions]);

  const context = useMemo(() => ({ presentSelection, dismissSelection }), [presentSelection, dismissSelection]);
  const notingOpen = Boolean(draft && noting?.draft === draft);
  // The toolbar renders hidden first so its real size, including wrapping on
  // a phone, decides where it fits. A placement belongs to one draft only.
  const [placed, setPlaced] = useState<{ draft: SelectionActionDraft; placement: ToolbarPlacement | null }>();
  useLayoutEffect(() => {
    const node = popoverRef.current;
    if (!draft || !node) return;
    const rect = node.getBoundingClientRect();
    setPlaced({
      draft,
      placement: placeSelectionToolbar({
        anchor: draft.anchor,
        size: { width: rect.width, height: rect.height },
        viewport: { width: globalThis.innerWidth || 1024, height: globalThis.innerHeight || 768 },
        ...dialogObstacles(draft.anchor, node),
      }),
    });
  }, [draft, notingOpen]);
  const placement = draft && placed?.draft === draft ? placed.placement : undefined;
  const showAbove = placement?.side === "above";
  const position = placement
    ? { left: placement.left, top: placement.top }
    : { left: 0, top: 0, visibility: "hidden" as const, pointerEvents: "none" as const };

  // The note box takes focus and typing; the menu's buttons keep the selection.
  const preserveSelection = (event: ReactPointerEvent) => { if (!(event.target instanceof HTMLTextAreaElement)) event.preventDefault(); };
  const toButler = draft?.source.metadata?.recipient === "butler";
  // The note field grows with what the operator writes, up to its CSS cap.
  const growNote = (field: HTMLTextAreaElement) => { field.style.height = "auto"; field.style.height = `${field.scrollHeight}px`; };
  const addNoted = (note: string | undefined) => {
    if (!draft) return;
    // The note box stays until the exit ends, so the menu does not flash back.
    dismissSelectionElegantly();
    onAddContext?.({ ...draft, note: note?.trim() || undefined });
  };

  return <SelectionActionsContext.Provider value={context}>
    {children}
    {draft && placement !== null && <div
      ref={popoverRef}
      className={`${styles.popover}${isExiting ? ` ${styles.exiting}` : ""}`}
      style={position}
      role="toolbar"
      aria-label="Selected text actions"
      data-placement={showAbove ? "above" : "below"}
      onPointerDown={preserveSelection}
      onAnimationEnd={(event) => {
        if (isExiting && event.target === event.currentTarget) finishExit();
      }}
    >
      {notingOpen && noting ? <form className={styles.noteForm} aria-label="Add to Butler with a note" onSubmit={(event) => { event.preventDefault(); addNoted(noting.text); }}>
        <q className={styles.noteQuote}>{draft.text}</q>
        <textarea className={styles.noteField} autoFocus rows={1} maxLength={SELECTION_NOTE_LIMIT} aria-label="Your note on this excerpt" placeholder="Add a note for Butler (optional)" value={noting.text}
          onChange={(event) => { setNoting({ draft, text: event.target.value }); growNote(event.currentTarget); }}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); addNoted(noting.text); }
            if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); setNoting(undefined); }
          }} />
        <span className={styles.noteActions}>
          <button className={styles.noteBack} type="button" onClick={() => setNoting(undefined)}>Back</button>
          <button className={styles.noteAdd} type="submit">Add</button>
        </span>
      </form> : <>
      {draft.truncated && <span className={styles.notice} title={`${draft.originalLength.toLocaleString()} characters selected`}>
        First {draft.text.length.toLocaleString()} characters
      </span>}
      <button className={styles.action} type="button" onClick={() => {
        dismissSelectionElegantly();
        void copySelectionText(draft.text).catch((reason: unknown) => {
          void logCaughtDiagnostic("interface.selection_actions_provider.caught_failure_01", "A handled interface operation failed.", reason, "selection_actions_provider");
          onCopyError?.(reason instanceof Error ? reason : new Error("The selected text could not be copied."));
        });
      }}><Clipboard size={14} /> Copy</button>
      {onAddContext && (toButler
        ? <button className={styles.action} type="button" onClick={() => setNoting({ draft, text: "" })}><MessageSquarePlus size={14} /> Add to Butler…</button>
        : <button className={styles.action} type="button" onClick={() => {
          dismissSelectionElegantly();
          onAddContext(draft);
        }}><MessageSquarePlus size={14} /> Add context to chat</button>)}
      {onAddNote && <button className={styles.action} type="button" onClick={() => {
        dismissSelectionElegantly();
        onAddNote(draft);
      }}><NotebookPen size={14} /> Take note</button>}
      {onRun && ["terminal", "terminal_command"].includes(draft.source.kind) && <button className={styles.action} type="button" onClick={() => {
        dismissSelectionElegantly();
        onRun(draft);
      }}><Play size={14} /> Run</button>}
      {draft.source.kind === REPORT_SELECTION_KIND && draft.source.id && <button className={styles.action} type="button" onClick={() => {
        dismissSelectionElegantly();
        globalThis.dispatchEvent(new CustomEvent<ReportSelectionRequest>(REPORT_SELECTION_EVENT, {
          detail: { sourceId: draft.source.id ?? "", text: draft.text, truncated: draft.truncated, context: draft.context },
        }));
      }}><Sparkles size={14} /> Ask Butler to change</button>}
      <button className={styles.action} type="button" onClick={() => {
        dismissSelectionElegantly();
        onAsk(draft);
      }}><MessageSquareText size={14} /> Ask Nebula</button>
      </>}
    </div>}
  </SelectionActionsContext.Provider>;
}
