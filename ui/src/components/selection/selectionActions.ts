import { sha256Hex } from "../../sha256";
import { REPORT_SELECTION_KIND, type ReportSelectionContext } from "./reportSelection";

export const SELECTION_TEXT_LIMIT = 20_000;
/** Most an operator's note on one excerpt can hold. */
export const SELECTION_NOTE_LIMIT = 2_000;
/** What the Butler side panel shows and sends when only excerpts go to Butler. */
export const EXCERPT_ONLY_PROMPT = "See the selected context and my notes on it.";

export interface SelectionSource {
  /** Stable source category persisted with a chat or note attachment. */
  kind: string;
  /** Stable identifier when the source already has one. */
  id?: string;
  /** Short, user-facing label shown with the draft attachment. */
  label: string;
  metadata?: Readonly<Record<string, string>>;
}

export interface SelectionAnchor {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface SelectionActionDraft {
  text: string;
  originalLength: number;
  truncated: boolean;
  source: SelectionSource;
  anchor: SelectionAnchor;
  /** The text beside selected report text, so a change to repeated text has one place. */
  context?: ReportSelectionContext;
  /** The operator's own note on this excerpt, when they wrote one. */
  note?: string;
}

/** Wire-compatible with api/types.ChatContextAttachment without coupling UI primitives to the API client. */
export interface HashedSelectionAttachment {
  sourceKind: string;
  sourceId?: string;
  sourceLabel: string;
  text: string;
  sha256: string;
  truncated: boolean;
}

export interface PresentSelectionInput {
  text: string;
  source: SelectionSource;
  anchorRect?: Pick<DOMRect, "left" | "top" | "right" | "bottom">;
}

export interface DomSelectionOptions {
  limit?: number;
  isSensitive?: (element: Element) => boolean;
  resolveSource?: (element: Element | null) => SelectionSource;
}

const DEFAULT_SOURCE: SelectionSource = {
  kind: "document",
  label: "Page selection",
};

const TEXT_INPUT_TYPES = new Set([
  "",
  "email",
  "search",
  "tel",
  "text",
  "url",
]);

function anchorFromRect(
  rect: Pick<DOMRect, "left" | "top" | "right" | "bottom"> | undefined,
): SelectionAnchor {
  if (!rect) return { left: 0, top: 0, right: 0, bottom: 0 };
  return {
    left: Number.isFinite(rect.left) ? rect.left : 0,
    top: Number.isFinite(rect.top) ? rect.top : 0,
    right: Number.isFinite(rect.right) ? rect.right : 0,
    bottom: Number.isFinite(rect.bottom) ? rect.bottom : 0,
  };
}

export function createSelectionDraft(
  input: PresentSelectionInput,
  limit = SELECTION_TEXT_LIMIT,
): SelectionActionDraft | undefined {
  const boundedLimit = Math.max(1, Math.floor(limit));
  if (!input.text.length) return undefined;
  let end = Math.min(input.text.length, boundedLimit);
  // Never leave an unpaired UTF-16 surrogate at the attachment boundary.
  if (end < input.text.length
    && end > 0
    && input.text.charCodeAt(end - 1) >= 0xd800
    && input.text.charCodeAt(end - 1) <= 0xdbff
    && input.text.charCodeAt(end) >= 0xdc00
    && input.text.charCodeAt(end) <= 0xdfff) {
    end -= 1;
  }
  return {
    text: input.text.slice(0, end),
    originalLength: input.text.length,
    truncated: input.text.length > boundedLimit,
    source: {
      ...input.source,
      metadata: input.source.metadata ? { ...input.source.metadata } : undefined,
    },
    anchor: anchorFromRect(input.anchorRect),
  };
}

const SECRET_AUTOCOMPLETE = /\b(?:current-password|new-password|one-time-code)\b/;

/**
 * Secret fields never feed selection actions: password inputs, fields whose
 * autocomplete names a password or one-time code, and anything inside
 * `data-nebula-sensitive`, which marks issued tokens, keys and pairing links.
 */
export function isSensitiveSelectionElement(element: Element): boolean {
  if (element.closest("[data-nebula-sensitive], [data-selection-actions='off']")) return true;
  if (!(element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement)) return false;
  if (element instanceof HTMLInputElement && element.type.toLowerCase() === "password") return true;
  return SECRET_AUTOCOMPLETE.test((element.getAttribute("autocomplete") ?? "").toLowerCase());
}

function elementForNode(node: Node | null): Element | null {
  if (!node) return null;
  return node instanceof Element ? node : node.parentElement;
}

function defaultSource(element: Element | null): SelectionSource {
  const sourceElement = element?.closest<HTMLElement>("[data-selection-source-kind]");
  if (!sourceElement) return DEFAULT_SOURCE;
  return {
    kind: sourceElement.dataset.selectionSourceKind || "document",
    id: sourceElement.dataset.selectionSourceId || undefined,
    label: sourceElement.dataset.selectionSourceLabel || "Selected text",
  };
}

function rangeContainsSensitiveContent(
  range: Range,
  isSensitive: (element: Element) => boolean,
): boolean {
  const boundaryElements = [
    elementForNode(range.startContainer),
    elementForNode(range.endContainer),
    elementForNode(range.commonAncestorContainer),
  ];
  if (boundaryElements.some((element) => element && isSensitive(element))) return true;

  const fragment = range.cloneContents();
  const elements = Array.from(fragment.querySelectorAll("*"));
  return elements.some(isSensitive);
}

function rangeRect(range: Range, fallback?: Element | null): SelectionAnchor {
  if (typeof range.getBoundingClientRect === "function") {
    const rect = range.getBoundingClientRect();
    if (rect.width || rect.height) return anchorFromRect(rect);
  }
  return anchorFromRect(fallback?.getBoundingClientRect());
}

const REPORT_CONTEXT_LENGTH = 160;

function withReportContext(draft: SelectionActionDraft | undefined, before: () => string, after: () => string): SelectionActionDraft | undefined {
  if (draft?.source.kind !== REPORT_SELECTION_KIND) return draft;
  // Array.from splits by code point, so no surrogate pair is cut.
  const lead = Array.from(before()).slice(-REPORT_CONTEXT_LENGTH).join("");
  const tail = Array.from(after()).slice(0, REPORT_CONTEXT_LENGTH).join("");
  return { ...draft, context: { before: lead, after: tail } };
}

/**
 * Reads an ordinary DOM selection without modifying or clearing it. Selections
 * that touch a sensitive boundary are rejected as a whole.
 */
export function readDomSelection(
  selection: Selection | null,
  options: DomSelectionOptions = {},
): SelectionActionDraft | undefined {
  if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return undefined;
  const range = selection.getRangeAt(0);
  const sourceElement = elementForNode(range.commonAncestorContainer);
  const sensitive = (element: Element) => isSensitiveSelectionElement(element) || Boolean(options.isSensitive?.(element));
  if (rangeContainsSensitiveContent(range, sensitive)) return undefined;
  const text = selection.toString();
  const draft = createSelectionDraft({
    text,
    source: (options.resolveSource ?? defaultSource)(sourceElement),
    anchorRect: rangeRect(range, sourceElement),
  }, options.limit);
  const beside = (start: boolean) => {
    const holder = sourceElement?.closest("[data-selection-source-kind]");
    if (!holder) return "";
    const side = document.createRange();
    side.selectNodeContents(holder);
    if (start) side.setEnd(range.startContainer, range.startOffset);
    else side.setStart(range.endContainer, range.endOffset);
    return side.toString();
  };
  return withReportContext(draft, () => beside(true), () => beside(false));
}

export type SelectableTextControl = HTMLInputElement | HTMLTextAreaElement;

export function isSelectableTextControl(target: EventTarget | null): target is SelectableTextControl {
  if (target instanceof HTMLTextAreaElement) return true;
  return target instanceof HTMLInputElement && TEXT_INPUT_TYPES.has(target.type.toLowerCase());
}

/** Reads the exact selection from a permitted input or textarea. */
export function readTextControlSelection(
  control: SelectableTextControl,
  options: DomSelectionOptions = {},
): SelectionActionDraft | undefined {
  const sensitive = (element: Element) => isSensitiveSelectionElement(element) || Boolean(options.isSensitive?.(element));
  if (sensitive(control)) return undefined;
  const start = control.selectionStart;
  const end = control.selectionEnd;
  if (start === null || end === null || start === end) return undefined;
  const source = (options.resolveSource ?? defaultSource)(control);
  const [from, to] = [Math.min(start, end), Math.max(start, end)];
  return withReportContext(createSelectionDraft({
    text: control.value.slice(from, to),
    source,
    anchorRect: control.getBoundingClientRect(),
  }, options.limit), () => control.value.slice(0, from), () => control.value.slice(to));
}

export async function copySelectionText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // diagnostic-expected: browser permissions may deny the modern API; try legacy copy.
    }
  }
  const active = document.activeElement;
  const control = active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement ? active : undefined;
  const controlSelection = control && control.selectionStart !== null
    ? [control.selectionStart, control.selectionEnd, control.selectionDirection ?? undefined] as const : undefined;
  const selection = document.getSelection();
  const ranges = selection ? Array.from({ length: selection.rangeCount }, (_, index) => selection.getRangeAt(index).cloneRange()) : [];
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.readOnly = true;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.append(textarea);
  // Textareas normalize CRLF; supply the original bytes to the copy event.
  const onCopy = (event: ClipboardEvent) => {
    if (event.clipboardData) {
      event.clipboardData.setData("text/plain", text);
      event.preventDefault();
    }
  };
  document.addEventListener("copy", onCopy);
  try {
    textarea.select();
    if (!document.execCommand?.("copy")) throw new Error("Copy failed. Select the text and copy it manually, or try again.");
  } catch (cause) {
    throw new Error("Copy failed. Select the text and copy it manually, or try again.", { cause });
  } finally {
    document.removeEventListener("copy", onCopy);
    textarea.remove();
    if (active instanceof HTMLElement) active.focus({ preventScroll: true });
    if (control && controlSelection) control.setSelectionRange(...controlSelection);
    if (selection) {
      selection.removeAllRanges();
      for (const range of ranges) selection.addRange(range);
    }
  }
}

/** Hashes the exact bounded draft only when the user submits it. */
export async function createHashedSelectionAttachment(
  draft: SelectionActionDraft,
): Promise<HashedSelectionAttachment> {
  if (!/^[a-z0-9._-]+$/.test(draft.source.kind) || draft.source.kind.length > 100) {
    throw new Error("Selection source kinds must be 1 to 100 lowercase identifier characters.");
  }
  if (!draft.source.label.length || draft.source.label.length > 500) {
    throw new Error("Selection source labels must contain 1 to 500 characters.");
  }
  if (draft.source.id && draft.source.id.length > 200) {
    throw new Error("Selection source identifiers cannot exceed 200 characters.");
  }
  return {
    sourceKind: draft.source.kind,
    sourceId: draft.source.id,
    sourceLabel: draft.source.label,
    text: draft.text,
    sha256: sha256Hex(draft.text),
    truncated: draft.truncated,
  };
}
