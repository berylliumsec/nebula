import { useCallback, useEffect, useRef, useState } from "react";
import type { ReportSummary } from "../../api/types";
import { ApiError } from "../../api/client";
import { logCaughtDiagnostic } from "../../diagnostics";
import { butlerThreadRequest, butlerThreadReservation, butlerThreadRuntime } from "../../pages/butlerThreads";
import { useWorkspace } from "../../state/WorkspaceContext";
import type { ReportSelectionContext } from "../selection/reportSelection";
import { butlerReportRequest } from "./reportTemplate";

/** The report's own Butler thread, saved in report metadata so every device reuses it. */
export const REPORT_THREAD_KEY = "butler_thread_session_id";

export interface ReportButlerTarget {
  sectionKey?: string;
  fieldKey?: string;
  heading?: string;
  selection?: string;
  selectionContext?: ReportSelectionContext;
}

export type ReportButlerState =
  | { phase: "idle" }
  | { phase: "working"; target: ReportButlerTarget; text: string; threadId?: string }
  | { phase: "done"; target: ReportButlerTarget; text: string; threadId: string; proposals: number }
  | { phase: "failed"; target: ReportButlerTarget; error: string; threadId?: string };

/**
 * Sends a change request to the report's Butler thread and reads the report
 * back afterwards, so Butler's proposed edits appear in place. Butler uses
 * the project's saved Butler runtime; nothing changes until the operator
 * accepts a proposal.
 */
export function useReportButler(report: ReportSummary | undefined) {
  const { api, providers, harnesses, updateReport, adoptConfirmedReport } = useWorkspace();
  const [state, setState] = useState<ReportButlerState>({ phase: "idle" });
  const controller = useRef<AbortController | undefined>(undefined);
  const reportId = report?.id;

  useEffect(() => {
    setState({ phase: "idle" });
    return () => controller.current?.abort();
  }, [reportId]);

  const threadFor = useCallback(async (current: ReportSummary) => {
    if (!api) throw new Error("Core is not connected.");
    const projectSession = await api.getControlAssistantSession(current.engagementId);
    const config = projectSession ? (await api.getChatAssistantConfig(projectSession.id)).settings : undefined;
    const runtime = butlerThreadRuntime(config, providers, harnesses);
    if (!runtime.ok) throw new Error(runtime.error);
    const saved = typeof current.metadata[REPORT_THREAD_KEY] === "string" ? current.metadata[REPORT_THREAD_KEY] as string : undefined;
    if (saved) {
      try {
        const session = await api.getChatSession(saved);
        if (session.engagementId === current.engagementId) return { sessionId: saved, runtime, report: current };
      } catch (caught) {
        if (!(caught instanceof ApiError) || caught.status !== 404) throw caught;
      }
    }
    const title = `Report: ${current.title}`.slice(0, 200);
    const sessionId = (await api.getOrCreateControlAssistantSession(butlerThreadReservation(current.engagementId, runtime, title))).id;
    const linked = await updateReport(current.id, {
      expectedRevision: current.revision,
      metadata: { ...current.metadata, [REPORT_THREAD_KEY]: sessionId },
    });
    return { sessionId, runtime, report: linked };
  }, [api, harnesses, providers, updateReport]);

  const ask = useCallback(async (target: ReportButlerTarget, request: string) => {
    if (!api || !report || !request.trim()) return;
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    setState({ phase: "working", target, text: "" });
    let threadId: string | undefined;
    try {
      const thread = await threadFor(report);
      threadId = thread.sessionId;
      const before = thread.report.proposedEdits.length;
      setState({ phase: "working", target, text: "", threadId });
      const content = butlerReportRequest(thread.report, target, request);
      await api.streamChat(butlerThreadRequest(report.engagementId, thread.sessionId, thread.runtime, harnesses, content), (event) => {
        if (event.type === "delta" || event.type === "message_delta") {
          setState((current) => current.phase === "working" ? { ...current, text: current.text + event.delta } : current);
        }
      }, abort.signal);
      const after = await api.getReport(report.id);
      adoptConfirmedReport(after);
      setState((current) => ({ phase: "done", target, threadId: thread.sessionId, text: current.phase === "working" ? current.text : "", proposals: Math.max(0, after.proposedEdits.length - before) }));
    } catch (caught) {
      if (abort.signal.aborted) return;
      void logCaughtDiagnostic("interface.reports.butler_request_failed", "Butler could not finish a report change request.", caught, "reports");
      try {
        adoptConfirmedReport(await api.getReport(report.id));
      } catch {
        // diagnostic-expected: the failure above is already reported; the report list refreshes on its own.
      }
      setState({ phase: "failed", target, threadId, error: caught instanceof Error ? caught.message : "Butler could not finish the request." });
    }
  }, [adoptConfirmedReport, api, harnesses, report, threadFor]);

  const cancel = useCallback(() => {
    controller.current?.abort();
    setState({ phase: "idle" });
  }, []);

  return { state, ask, cancel, dismiss: () => setState({ phase: "idle" }) };
}
