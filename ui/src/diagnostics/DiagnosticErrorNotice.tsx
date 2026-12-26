import { useEffect, useRef, useState } from "react";
import { ShieldAlert, X } from "lucide-react";
import { diagnosticErrorPresentation } from "./logger";

// Core names the record and both revisions; an operator needs to know what to do.
const revisionConflict = /^revision conflict\b/i;
const conflictMessage = "This was changed elsewhere after you opened it, so nothing was saved. Your edits are still here; open it again to see the saved version.";

const referencePattern = /\s*Reference:\s*((?:err|req)_[A-Za-z0-9._:-]+?)\.?\s*$/i;

function stringField(value: Record<string, unknown> | undefined, ...names: string[]): string | undefined {
  for (const name of names) {
    const candidate = value?.[name];
    if (typeof candidate === "string" && candidate.trim()) return candidate.trim();
  }
  return undefined;
}

function boundedReason(value: string, fallback: string, limit = 500): string {
  const bounded = value
    .replaceAll("\0", "�")
    .replace(referencePattern, "")
    .trim();
  const result = bounded || fallback;
  return result.length <= limit ? result : `${result.slice(0, Math.max(0, limit - 1))}…`;
}

export interface DiagnosticErrorNoticeProps {
  error: unknown;
  fallback?: string;
  title?: string;
  className?: string;
  compact?: boolean;
}

export function DiagnosticErrorNotice({
  error,
  fallback = "The operation could not be completed.",
  title,
  className,
  compact = false,
}: DiagnosticErrorNoticeProps) {
  const [dismissed, setDismissed] = useState(false);
  useEffect(() => setDismissed(false), [error]);
  // A dialog or inspector scrolls inside itself: its answer to a button in the fixed footer
  // must not stay below the visible part.
  const root = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (!dismissed && root.current?.closest("[role=dialog], [role=alertdialog], aside")) root.current.scrollIntoView?.({ block: "nearest" });
  }, [error, dismissed]);
  const value = error && typeof error === "object" ? error as Record<string, unknown> : undefined;
  const rawMessage = error instanceof Error
    ? error.message
    : typeof error === "string"
      ? error
      : stringField(value, "message", "detail") ?? fallback;
  const messageReference = rawMessage.match(referencePattern)?.[1];
  const errorReference = stringField(value, "errorId", "error_id");
  const requestReference = stringField(value, "requestId", "request_id");
  const reference = errorReference ?? messageReference ?? requestReference;
  const remembered = diagnosticErrorPresentation(reference);
  const retryable = typeof value?.retryable === "boolean" ? value.retryable : remembered?.retryable;
  const code = stringField(value, "code") ?? remembered?.code;
  const conflict = revisionConflict.test(rawMessage);
  const operatorDetail = stringField(value, "operatorDetail", "operator_detail") ?? remembered?.operatorDetail
    ?? (conflict ? rawMessage.replace(referencePattern, "") : undefined);
  const impact = stringField(value, "impact") ?? remembered?.impact;
  const reasonCode = stringField(value, "reasonCode", "reason_code") ?? remembered?.reasonCode;
  const recoveryAction = stringField(value, "recoveryAction", "recovery_action");
  const recoveryDestination = stringField(value, "recoveryDestination", "recovery_destination");
  const href = recoveryDestination ?? (reference
    ? `/settings?diagnostic=${encodeURIComponent(reference)}#diagnostics-settings`
    : "/settings#diagnostics-settings");
  const classes = ["diagnostic-error-notice", compact ? "compact" : undefined, className]
    .filter(Boolean)
    .join(" ");
  const Root = compact ? "span" : "div";
  const headlineLimit = compact ? 180 : 500;
  const detailLimit = compact ? 240 : 500;

  if (dismissed) return null;

  function dismissFromNotice(event: React.MouseEvent) {
    if ((event.target as HTMLElement).closest("a, button") || window.getSelection()?.toString()) return;
    setDismissed(true);
  }

  return (
    <Root ref={(node: HTMLElement | null) => { root.current = node; }} className={classes} role="alert" data-error-reference={reference} onClick={dismissFromNotice}>
      <ShieldAlert size={16} />
      <span>
        <strong>{title ?? (conflict ? conflictMessage : boundedReason(rawMessage, fallback, headlineLimit))}</strong>
        {title && <small>{conflict ? conflictMessage : boundedReason(rawMessage, fallback, detailLimit)}</small>}
        {operatorDetail && <small><b>Cause:</b> {boundedReason(operatorDetail, fallback, detailLimit)}</small>}
        {impact && <small><b>Impact:</b> {boundedReason(impact, "Impact was not classified.", detailLimit)}</small>}
        <small>
          {retryable === true
            ? "This operation can be retried."
            : retryable === false
              ? "No verified retry procedure is available."
              : "Review Diagnostics for the recorded cause and recovery guidance."}
        </small>
        <small>Reference: {reference ?? "pending local diagnostic"}{reasonCode ? ` · ${humanize(reasonCode)}` : code ? ` · ${code}` : ""}</small>
      </span>
      <a href={href}>{recoveryAction ?? "View diagnostics"}</a>
      <button className="diagnostic-error-dismiss" type="button" aria-label="Dismiss error" title="Dismiss error" onClick={() => setDismissed(true)}><X size={16} aria-hidden="true" /></button>
    </Root>
  );
}

function humanize(value: string): string {
  return value.replaceAll("_", " ").replaceAll("-", " ");
}
