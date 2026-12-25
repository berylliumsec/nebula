/**
 * Line endings of an open file.
 *
 * CodeMirror splits on any line break and joins with LF, so on its own it
 * rewrites every line of a CRLF file on the first edit. This keeps the file's
 * endings beside the document. A file with one kind of ending keeps that kind
 * everywhere. A file with mixed endings keeps each line's own ending, and a new
 * line takes the ending of the line it was typed or pasted into.
 */

import { invertedEffects } from "@codemirror/commands";
import { StateEffect, StateField, Text, type ChangeSet, type EditorState, type Extension } from "@codemirror/state";
import { diffLines } from "diff";

export interface LineEndings {
  /** The ending of a file that uses one kind, or the most common one. */
  ending: string;
  /** Each line break's own ending; present only while the kinds are mixed. */
  each?: readonly string[];
}

const LF: LineEndings = { ending: "\n" };

export const normalizeLineEndings = (text: string) => text.replace(/\r\n?/g, "\n");

export function readLineEndings(text: string): LineEndings {
  if (!text.includes("\r")) return LF;
  const each = text.match(/\r\n?|\n/g) ?? [];
  const counts = new Map<string, number>();
  for (const ending of each) counts.set(ending, (counts.get(ending) ?? 0) + 1);
  const [[ending]] = [...counts].sort((left, right) => right[1] - left[1]);
  return counts.size === 1 ? { ending } : { ending, each };
}

function write(doc: Text, endings: LineEndings): string {
  if (!endings.each) return doc.sliceString(0, doc.length, endings.ending);
  const parts: string[] = [];
  let line = 0;
  for (const text of doc.iterLines()) {
    if (line > 0) parts.push(endings.each[line - 1] ?? endings.ending);
    parts.push(text);
    line += 1;
  }
  return parts.join("");
}

/** A replaced break keeps its ending; an added one takes that of the line it lands in. */
function replacedEndings(endings: LineEndings, each: readonly string[], first: number, removed: number, added: number): string[] {
  const nearby = each[first + removed] ?? each[first - 1] ?? endings.ending;
  return Array.from({ length: added }, (_item, index) => index < removed ? each[first + index] : nearby);
}

function mapEndings(endings: LineEndings, each: readonly string[], before: Text, changes: ChangeSet): LineEndings {
  const next: string[] = [];
  let taken = 0;
  let changed = false;
  changes.iterChanges((fromA, toA, _fromB, _toB, inserted) => {
    const first = before.lineAt(fromA).number - 1;
    const removed = before.lineAt(toA).number - 1 - first;
    const added = inserted.lines - 1;
    if (!removed && !added) return;
    changed = true;
    while (taken < first) next.push(each[taken++]);
    next.push(...replacedEndings(endings, each, first, removed, added));
    taken = first + removed;
  });
  if (!changed) return endings;
  while (taken < each.length) next.push(each[taken++]);
  return { ending: endings.ending, each: next };
}

export const setLineEndings = StateEffect.define<LineEndings>();

export const lineEndingsField = StateField.define<LineEndings>({
  create: () => LF,
  update(endings, transaction) {
    let replaced: LineEndings | undefined;
    for (const effect of transaction.effects) {
      if (effect.is(setLineEndings) && (!effect.value.each || effect.value.each.length === transaction.newDoc.lines - 1)) replaced = effect.value;
    }
    if (replaced) return replaced;
    if (!endings.each || !transaction.docChanged) return endings;
    return mapEndings(endings, endings.each, transaction.startState.doc, transaction.changes);
  },
});

/** Track the endings of `text`, and bring them back with undo and redo. */
export function lineEndings(text: string): Extension {
  return [
    lineEndingsField.init(() => readLineEndings(text)),
    invertedEffects.of((transaction) => {
      const before = transaction.startState.field(lineEndingsField);
      return transaction.state.field(lineEndingsField) === before ? [] : [setLineEndings.of(before)];
    }),
  ];
}

/** The document as the file holds it, with its own line endings. */
export function editorText(state: EditorState): string {
  return write(state.doc, state.field(lineEndingsField));
}

/**
 * Give text written outside the editor, such as an accepted suggestion, the
 * endings of the draft it replaces. Lines that did not change keep theirs.
 */
export function withLineEndingsOf(draft: string, next: string): string {
  const endings = readLineEndings(draft);
  const text = normalizeLineEndings(next);
  const doc = Text.of(text.split("\n"));
  const { each } = endings;
  if (!each) return write(doc, endings);
  const mapped: string[] = [];
  let line = 0;
  let removed = 0;
  const lines = (value: string) => value.split("\n").length - 1;
  for (const change of diffLines(normalizeLineEndings(draft), text)) {
    const count = lines(change.value);
    if (change.removed) {
      removed += count;
      continue;
    }
    if (change.added) {
      mapped.push(...replacedEndings(endings, each, line, removed, count));
      line += removed;
      removed = 0;
      continue;
    }
    line += removed;
    removed = 0;
    for (let index = 0; index < count; index += 1) mapped.push(each[line + index] ?? endings.ending);
    line += count;
  }
  return write(doc, { ending: endings.ending, each: mapped });
}
