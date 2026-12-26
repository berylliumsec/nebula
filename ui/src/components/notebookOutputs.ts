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
