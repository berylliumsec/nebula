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

interface ReportButlerRun {
  abort: AbortController;
  /** The request reached Core, so stopping it means stopping Core's turn. */
  sent: boolean;
  stopped: boolean;
  turnId?: string;
}

/**
 * Sends a change request to the report's Butler thread and reads the report
 * back afterwards, so Butler's proposed edits appear in place. Butler uses
 * the project's saved Butler runtime; nothing changes until the operator
 * accepts a proposal.
 */
export function useReportButler(report: ReportSummary | undefined) {
  const { api, providers, harnesses, updateReport, adoptConfirmedReport } = useWorkspace();
  const [state, setState] = useState<ReportButlerState>({ phase: "idle" });
  const active = useRef<ReportButlerRun | undefined>(undefined);
  const reportId = report?.id;

  useEffect(() => {
    setState({ phase: "idle" });
    // Leaving only closes the view; Butler finishes in Core. A stop still
    // waiting for its turn's id keeps the stream until it can be sent.
    return () => {
      if (!active.current?.stopped) active.current?.abort.abort();
      active.current = undefined;
    };
  }, [reportId]);

  const stopTurn = useCallback(async (run: ReportButlerRun, target: ReportButlerTarget, threadId?: string) => {
    if (!api || !run.turnId) return;
    run.abort.abort();
    try {
      await api.cancelChatTurn(run.turnId);
    } catch (caught) {
      void logCaughtDiagnostic("interface.reports.butler_stop_failed", "Butler's report request could not be stopped.", caught, "reports");
      if (active.current === run) setState({ phase: "failed", target, threadId, error: `${caught instanceof Error ? caught.message : "Core could not stop Butler."} Butler may still be working; open its thread to stop it.` });
    }
  }, [api]);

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
    if (!active.current?.stopped) active.current?.abort.abort();
    const abort = new AbortController();
    const run: ReportButlerRun = { abort, sent: false, stopped: false };
    active.current = run;
    setState({ phase: "working", target, text: "" });
    let threadId: string | undefined;
    try {
      const thread = await threadFor(report);
      if (abort.signal.aborted) return;
      threadId = thread.sessionId;
      const before = thread.report.proposedEdits.length;
      setState({ phase: "working", target, text: "", threadId });
      const content = butlerReportRequest(thread.report, target, request);
      run.sent = true;
      await api.streamChat(butlerThreadRequest(report.engagementId, thread.sessionId, thread.runtime, harnesses, content), (event) => {
        if ((event.type === "queued" || event.type === "admitted" || event.type === "started") && event.turnId && !run.turnId) {
          run.turnId = event.turnId;
          if (run.stopped) void stopTurn(run, target, thread.sessionId);
        }
        if (run.stopped) return;
        if (event.type === "delta" || event.type === "message_delta") {
          setState((current) => current.phase === "working" ? { ...current, text: current.text + event.delta } : current);
        }
      }, abort.signal);
      if (run.stopped) return;
      const after = await api.getReport(report.id);
      adoptConfirmedReport(after);
      setState((current) => ({ phase: "done", target, threadId: thread.sessionId, text: current.phase === "working" ? current.text : "", proposals: Math.max(0, after.proposedEdits.length - before) }));
    } catch (caught) {
      if (abort.signal.aborted || run.stopped) return;
      void logCaughtDiagnostic("interface.reports.butler_request_failed", "Butler could not finish a report change request.", caught, "reports");
      try {
        adoptConfirmedReport(await api.getReport(report.id));
      } catch {
        // diagnostic-expected: the failure above is already reported; the report list refreshes on its own.
      }
      setState({ phase: "failed", target, threadId, error: caught instanceof Error ? caught.message : "Butler could not finish the request." });
    }
  }, [adoptConfirmedReport, api, harnesses, report, stopTurn, threadFor]);

  const cancel = useCallback(() => {
    const run = active.current;
    setState({ phase: "idle" });
    if (!run || run.stopped) return;
    run.stopped = true;
    if (!run.sent) run.abort.abort();
    else if (state.phase === "working") void stopTurn(run, state.target, state.threadId);
  }, [state, stopTurn]);

  return { state, ask, cancel, dismiss: () => setState({ phase: "idle" }) };
}
