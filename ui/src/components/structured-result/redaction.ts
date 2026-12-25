/**
 * Fields a presentation hint asked to mask.
 *
 * A masked value is hidden, not removed: it stays one explicit reveal or copy
 * away. A hint names a field or a path, and covers everything beneath it, so
 * masking a container masks what the container holds.
 */

import type { PresentationPlan } from "./hints";
import { isScalar, joinPath, typeLabel, type ResultNode } from "./normalize";

export const MASK = "••••••••";
/** Stands in for a hidden value where a control or a marker needs a name. */
export const HIDDEN_VALUE = "Hidden value";

export function isRedacted(plan: Pick<PresentationPlan, "redacted">, node: ResultNode): boolean {
  const { redacted } = plan;
  if (redacted.size === 0) return false;
  let path = "$";
  if (redacted.has(path)) return true;
  for (const segment of node.segments) {
    path = joinPath(path, segment);
    if (redacted.has(String(segment)) || redacted.has(path)) return true;
  }
  return false;
}

/** The type line, without the length of a value that is still hidden. */
export function shownType(plan: PresentationPlan, node: ResultNode): string {
  return node.type === "string" && isRedacted(plan, node) ? "string" : typeLabel(node);
}

/** Copying is explicit and exact, so its name says when hidden values go along. */
export function copyLabel(plan: PresentationPlan, node: ResultNode, label: string): string {
  if (plan.redacted.size === 0) return label;
  if (!isScalar(node.type)) return `${label}, including any hidden values`;
  return isRedacted(plan, node) ? `${label} (hidden)` : label;
}
