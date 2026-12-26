import type { NotebookRunEvent } from "../api/types";

/** What a running cell shows now: Core applies the same rules when it saves the notebook. */
export interface LiveOutputs {
  /** False until the first output event, so earlier saved output stays visible. */
  started: boolean;
  outputs: Record<string, unknown>[];
  omitted: number;
  size: number;
  clearNext: boolean;
}

// The notebook limit in Core. Output past it is never saved, so it is not kept here either.
const MAX_OUTPUT_CHARACTERS = 20_000_000;

export const noOutputs: LiveOutputs = {started: false, outputs: [], omitted: 0, size: 0, clearNext: false};

const record = (value: unknown) => value && typeof value === "object" ? value as Record<string, unknown> : {};
const displayId = (output: Record<string, unknown>) => record(record(output.content).transient).display_id;
const sizeOf = (output: Record<string, unknown>) => JSON.stringify(output).length;

export function applyOutputEvents(current: LiveOutputs, events: NotebookRunEvent[]): LiveOutputs {
  const payloads = events.filter(event => event.event_type === "notebook.output").map(event => event.payload);
  if (!payloads.length) return current;
  let {outputs, omitted, size, clearNext} = {...current, outputs: [...current.outputs]};
  const clear = () => { outputs = []; omitted = 0; size = 0; clearNext = false; };
  for (const payload of payloads) {
    const content = record(payload.content);
    if (payload.kind === "clear_output") {
      if (content.wait) clearNext = true; else clear();
      continue;
    }
    if (payload.kind === "update_display_data") {
      const id = displayId(payload);
      if (id === undefined) continue;
      outputs = outputs.map(output => {
        if (displayId(output) !== id) return output;
        let next: Record<string, unknown> = {...output, content: {...record(output.content), data: content.data, metadata: content.metadata}};
        const others = size - sizeOf(output);
        if (others + sizeOf(next) > MAX_OUTPUT_CHARACTERS) next = {...next, content: {...record(next.content), data: {"text/plain": "[Output too large to keep]"}, metadata: {}}};
        size = others + sizeOf(next);
        return next;
      });
      continue;
    }
    if (clearNext) clear();
    const added = sizeOf(payload);
    if (size + added > MAX_OUTPUT_CHARACTERS) { omitted += 1; continue; }
    outputs.push(payload);
    size += added;
  }
  return {started: true, outputs, omitted, size, clearNext};
}

const cellText = (value: unknown) => Array.isArray(value) ? value.join("") : String(value ?? "");

/** A line as a terminal shows it: text after a carriage return overwrites the line's start. */
function overwrittenLine(line: string): string {
  if (!line.includes("\r")) return line;
  return line.split("\r").reduce((shown, next) => next + shown.slice(next.length));
}

// A block this long ends at its next line break, so more output of a long cell
// adds a block instead of laying out all earlier text again.
const BLOCK_CHARACTERS = 50_000;

/**
 * The outputs as a reader sees them. Printed text arrives in many pieces, and a
 * progress bar redraws one line; neither is a new line of its own.
 */
export function readableOutputs(outputs: Record<string, unknown>[]): Record<string, unknown>[] {
  const shown: Record<string, unknown>[] = [];
  let pieces: string[] = [];
  let length = 0;
  let name: unknown;
  const finish = () => {
    const text = pieces.join("");
    if (pieces.length) shown.push({output_type: "stream", name, text: text.includes("\r") ? text.split("\n").map(overwrittenLine).join("\n") : text});
    pieces = [];
    length = 0;
  };
  for (const output of outputs) {
    if ((output.output_type ?? output.kind) !== "stream") { finish(); shown.push(output); continue; }
    const content = output.content && typeof output.content === "object" ? record(output.content) : output;
    if (pieces.length && content.name !== name) finish();
    name = content.name;
    const text = cellText(content.text);
    pieces.push(text);
    length += text.length;
    if (length >= BLOCK_CHARACTERS && text.endsWith("\n")) finish();
  }
  finish();
  return shown;
}
