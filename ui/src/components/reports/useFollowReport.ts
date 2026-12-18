import { useEffect } from "react";
import type { ReportSummary } from "../../api/types";
import type { ApiClient } from "../../api/client";
import { logCaughtDiagnostic } from "../../diagnostics";

/** How often the open report is read again while the page is visible. */
export const REPORT_FOLLOW_INTERVAL_MS = 5_000;

/**
 * Keeps the open report current while it is on screen. Agents (Butler
 * threads, goals, subagents) write proposed edits and values through Core,
 * and nothing pushes those writes to the page, so the report is read again
 * on an interval while visible and as soon as the page is shown again.
 * The workspace adopts only a newer revision; the editors keep unsaved
 * typing over a newer record.
 */
export function useFollowReport(
  api: ApiClient | undefined,
  reportId: string | undefined,
  adoptConfirmedReport: (report: ReportSummary) => void,
): void {
  useEffect(() => {
    if (!api || !reportId) return undefined;
    const controller = new AbortController();
    let reading = false;
    const read = async () => {
      if (reading || document.visibilityState === "hidden") return;
      reading = true;
      try {
        adoptConfirmedReport(await api.getReport(reportId, controller.signal));
      } catch (caught) {
        if (!controller.signal.aborted) void logCaughtDiagnostic("interface.reports.follow_failed", "The open report could not be read again.", caught, "reports");
      } finally {
        reading = false;
      }
    };
    const timer = window.setInterval(() => void read(), REPORT_FOLLOW_INTERVAL_MS);
    const shown = () => { if (document.visibilityState === "visible") void read(); };
    document.addEventListener("visibilitychange", shown);
    window.addEventListener("focus", shown);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", shown);
      window.removeEventListener("focus", shown);
    };
  }, [adoptConfirmedReport, api, reportId]);
}
