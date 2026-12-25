/**
 * The raw view's text, printed here rather than by `JSON.stringify`, so every
 * line can be tied back to the path that produced it. The output matches
 * `JSON.stringify(value, null, 2)` exactly: this is a printer, not a
 * transformation, and the values it prints are the published ones.
 */

import { ExactNumber } from "../../api/exactJson";
import { joinPath } from "./normalize";
import { MASK } from "./redaction";

export interface RawDocument {
  lines: string[];
  /** Path to the line on which that value starts. */
  lineForPath: Map<string, number>;
  truncated: boolean;
  /** Values printed as a mask because a hint hides them. */
  masked: number;
}

/** Print hidden values as a mask instead of as published. */
export interface RawMask {
  redacted: ReadonlySet<string>;
  /** Where the printed value sits in the result, when it is not the root. */
  path?: string;
  /** The printed value is itself under a hidden field. */
  hidden?: boolean;
}

/** Lines printed before the view stops and says the text was cut. */
export const MAX_RAW_LINES = 200_000;

function encodeScalar(value: unknown): string {
  if (value instanceof ExactNumber) return value.text;
  const encoded = JSON.stringify(value);
  // `undefined`, functions and symbols have no JSON form; an array prints them
  // as null, which is what `JSON.stringify` does.
  return encoded === undefined ? "null" : encoded;
}

function omitted(value: unknown): boolean {
  return value === undefined || typeof value === "function" || typeof value === "symbol";
}

export function renderRaw(value: unknown, mask?: RawMask): RawDocument {
  const lines: string[] = [];
  const lineForPath = new Map<string, number>();
  let truncated = false;
  let masked = 0;

  const push = (text: string): boolean => {
    if (lines.length >= MAX_RAW_LINES) {
      truncated = true;
      return false;
    }
    lines.push(text);
    return true;
  };

  const emit = (
    current: unknown,
    path: string,
    indent: string,
    prefix: string,
    suffix: string,
    seen: readonly object[],
    parentHidden: boolean,
    key?: string | number,
  ): void => {
    if (truncated) return;
    lineForPath.set(path, lines.length);
    const hidden = parentHidden || Boolean(mask && (mask.redacted.has(path) || (key !== undefined && mask.redacted.has(String(key)))));
    const container = current !== null && typeof current === "object" && !(current instanceof ExactNumber);
    if (container && seen.includes(current as object)) {
      push(`${indent}${prefix}"[circular reference]"${suffix}`);
      return;
    }
    if (Array.isArray(current)) {
      if (current.length === 0) {
        push(`${indent}${prefix}[]${suffix}`);
        return;
      }
      if (!push(`${indent}${prefix}[`)) return;
      const nested = [...seen, current as object];
      current.forEach((item, index) => {
        emit(omitted(item) ? null : item, joinPath(path, index), `${indent}  `, "", index === current.length - 1 ? "" : ",", nested, hidden, index);
      });
      push(`${indent}]${suffix}`);
      return;
    }
    if (container) {
      const entries = Object.entries(current as Record<string, unknown>).filter((entry) => !omitted(entry[1]));
      if (entries.length === 0) {
        push(`${indent}${prefix}{}${suffix}`);
        return;
      }
      if (!push(`${indent}${prefix}{`)) return;
      const nested = [...seen, current as object];
      entries.forEach(([key, item], index) => {
        emit(item, joinPath(path, key), `${indent}  `, `${JSON.stringify(key)}: `, index === entries.length - 1 ? "" : ",", nested, hidden, key);
      });
      push(`${indent}}${suffix}`);
      return;
    }
    if (hidden) masked += 1;
    push(`${indent}${prefix}${hidden ? JSON.stringify(MASK) : encodeScalar(current)}${suffix}`);
  };

  emit(value, mask?.path ?? "$", "", "", "", [], mask?.hidden ?? false);
  return { lines, lineForPath, truncated, masked };
}
