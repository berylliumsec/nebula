import { useEffect, useRef, useState } from "react";
import { logCaughtDiagnostic } from "../diagnostics";

const INDEXING_REFRESH_MS = 2000;

/** Core indexes saved documents in the background: reread them until none is still "indexing". */
export function useIndexingProgress(records: { status: string }[], online: boolean, refresh: () => Promise<void>): void {
  const latest = useRef(refresh);
  useEffect(() => { latest.current = refresh; });
  const [reads, setReads] = useState(0);
  const indexing = online && records.some((record) => record.status === "indexing");
  useEffect(() => {
    if (!indexing) return;
    let active = true;
    const timer = window.setTimeout(() => {
      void latest.current().catch((error) => {
        void logCaughtDiagnostic("interface.indexing_progress.refresh_failed", "The indexing progress could not be read.", error, "indexing_progress");
      }).finally(() => { if (active) setReads((value) => value + 1); });
    }, INDEXING_REFRESH_MS);
    return () => { active = false; window.clearTimeout(timer); };
  }, [indexing, reads]);
}

/** What an answered upload or reindex means for the operator. */
export function indexedMessage(record: { name: string; status: string }, ready: string): string {
  if (record.status === "indexing") return `${record.name} is saved. Core is still indexing it.`;
  if (record.status === "error") return `${record.name} is saved but could not be indexed. Reindex it to try again.`;
  return ready;
}
