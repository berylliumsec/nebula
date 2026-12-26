import { logCaughtDiagnostic } from "../diagnostics";
import { useCallback, useEffect, useRef, useState } from "react";
import { chatRequestBody, type ApiClient } from "../api/client";
import { sameJson, startVisiblePoll, type PollOutcome, type VisiblePoll } from "../api/visiblePoll";
import type { ChatCompletionRequest } from "../api/types";
import { isProjectRuntimeUnavailable } from "../api/projectRuntime";
import { useProjectRuntimeRecovery } from "../hooks/useProjectRuntime";

/** What went wrong, as a sentence. The browser's own words for a lost connection ("Failed to fetch") say nothing useful. */
function queueProblem(error: unknown, what: string): string {
  if (error instanceof TypeError) return `${what} because Core did not answer.`;
  const said = error instanceof Error ? error.message.trim() : "";
  if (!said) return `${what}.`;
  return /[.!?…]$/.test(said) ? said : `${said}.`;
}

export interface QueueItem {
  id: string; key: string; status: string; detail?: string; turn_id?: string;
  /** Core drops the request of a settled (complete or cancelled) follow-up. */
  request?: { messages: {role: string; content: string; content_blocks?: {type: string; [key: string]: unknown}[]}[]; context_attachments?: unknown[]; [key: string]: unknown };
}
export interface ChatQueue {
  revision: number;
  paused: boolean;
  /** The follow-up Core prioritized on an explicit Send now. */
  send_now_item_id?: string | null;
  items: QueueItem[];
}
/** How often a queue with undispatched or sending work is read back. */
const QUEUE_POLL_MS = 2_000;
/** An idle, unchanged queue backs off to this. */
const QUEUE_IDLE_POLL_MS = 10_000;
/** Core dispatches (or is dispatching) this queue without any operator action. */
function queueIsMoving(queue: ChatQueue | undefined): boolean {
  return Boolean(queue?.items.some(item => item.status === "claiming" || item.status === "sending"
    || (!queue.paused && item.status === "queued")));
}
function validateQueue(value: ChatQueue): ChatQueue {
  if (!value || !Array.isArray(value.items) || typeof value.revision !== "number" || typeof value.paused !== "boolean") throw new Error("Core returned an unsupported queue response");
  return value;
}
export function useChatQueue(api: ApiClient | undefined, sessionId: string, readReady = true) {
  const [queue, setQueue] = useState<ChatQueue>();
  const current = useRef<ChatQueue | undefined>(undefined);
  // A failed edit stays until the operator acts; a failed read clears when a later read succeeds.
  const [error, setError] = useState<string>();
  const [readError, setReadErrorState] = useState<string>();
  // Clearing an absent error on every idle poll would still re-render the page.
  const readErrorRef = useRef<string | undefined>(undefined);
  const setReadError = useCallback((value: string | undefined) => {
    if (readErrorRef.current === value) return;
    readErrorRef.current = value;
    setReadErrorState(value);
  }, []);
  const [runtimeWait, setRuntimeWait] = useState(0);
  const [busy, setBusy] = useState(false);
  const locked = useRef(false);
  const pending = useRef<{content: string; key: string} | undefined>(undefined);
  const path = `chat/sessions/${encodeURIComponent(sessionId)}/queue`;
  const activePath = useRef(path); activePath.current = path;
  const reload = useCallback(async () => {
    if (!api || !sessionId) return;
    const saved = validateQueue(await api.request<ChatQueue>(path));
    if (activePath.current === path) {
      if (!sameJson(current.current, saved)) {current.current = saved; setQueue(saved);}
      // New or edited work moves soon; read it at the base cadence again.
      pollRef.current?.reset();
    }
    return saved;
  }, [api, sessionId, path]);
  const pollRef = useRef<VisiblePoll | undefined>(undefined);
  useProjectRuntimeRecovery(api, runtimeWait, () => { setRuntimeWait(0); pollRef.current?.poke(); });
  useEffect(() => {
    current.current = undefined; setQueue(undefined); setError(undefined); setReadError(undefined); setRuntimeWait(0); pending.current = undefined;
  }, [api, sessionId, setReadError]);
  useEffect(() => {
    if (!api || !sessionId || !readReady) return;
    let disposed = false;
    const controller = new AbortController();
    // Core answers 304 while the queue is unchanged, and an unchanged queue
    // keeps its identity, so an idle poll re-renders nothing.
    let etag: string | undefined;
    pollRef.current = startVisiblePoll({
      intervalMs: QUEUE_POLL_MS,
      maxIntervalMs: QUEUE_IDLE_POLL_MS,
      signal: controller.signal,
      read: async (signal): Promise<PollOutcome> => {
        try {
          const answer = await api.requestIfChanged<ChatQueue>(path, etag, {signal});
          if (disposed) return "stop";
          setReadError(undefined);
          if (!answer) return queueIsMoving(current.current) ? "active" : "idle";
          const saved = validateQueue(answer.value);
          // A poll that began before a mutation can finish after its write.
          if (locked.current || (current.current && saved.revision < current.current.revision)) return "active";
          etag = answer.etag;
          const changed = !sameJson(current.current, saved);
          if (changed) {current.current = saved; setQueue(saved);}
          return changed || queueIsMoving(saved) ? "active" : "idle";
        } catch (e) {
          if (disposed) return "stop";
          // diagnostic-expected: the client recorded this read; the queue backs off and reads again when the runtime answers.
          if (isProjectRuntimeUnavailable(e)) { setRuntimeWait(value => value || 1); return "idle"; }
          void logCaughtDiagnostic("interface.assistant_chat.operation_failed", "An assistant chat operation failed.", e, "assistant_chat");
          setReadError(queueProblem(e, "The queue could not be read"));
          return "active";
        }
      },
    });
    return () => {disposed = true; controller.abort(); pollRef.current = undefined;};
  }, [api, sessionId, path, readReady, setReadError]);
  const mutate = async (body: Record<string, unknown>) => {
    if (!api || !sessionId || locked.current) return false;
    locked.current = true; setBusy(true); setError(undefined);
    try {
      const before = current.current ?? await reload();
      if (!before) return false;
      const saved = validateQueue(await api.request<ChatQueue>(path, {method: "POST", body: JSON.stringify({...body, expected_revision: before.revision})}));
      if (activePath.current === path) {current.current = saved; setQueue(saved);}
      // Core accepted the change: neither a failed read nor another chat being
      // opened meanwhile may report it as refused, or the message is sent twice.
      try { await reload(); } catch {
        // diagnostic-expected: the client recorded this read; the queue poll reads it again.
      }
      return true;
    } catch (e) { void logCaughtDiagnostic("interface.assistant_chat.operation_failed", "An assistant chat operation failed.", e, "assistant_chat");
      // Another chat may be open by now; the change is not its own.
      if (activePath.current === path) setError(`${queueProblem(e, "The queue was not changed")} Reload the queue and reapply your edit; your draft is retained.`);
      return false;
    } finally {locked.current = false; setBusy(false);}
  };
  const enqueue = async (request: ChatCompletionRequest, options: {paused?: boolean; first?: boolean; interrupt?: boolean; key?: string; uncertain?: boolean} = {}) => {
    const wire = chatRequestBody(request, true);
    const content = JSON.stringify(wire);
    if (pending.current?.content !== content) pending.current = {content, key: `queue-${Date.now()}-${Math.random().toString(36).slice(2)}`};
    const accepted = await mutate({action: "enqueue", request: wire, idempotency_key: options.key ?? pending.current.key, paused: options.paused, first: options.first, interrupt: options.interrupt, imported_uncertain: options.uncertain});
    if (accepted) pending.current = undefined;
    return accepted;
  };
  return {queue, error: error ?? readError, busy, mutate, enqueue, reload: async () => {try {await reload(); if (activePath.current !== path) return; setError(undefined); setReadError(undefined);} catch (e) {
    if (activePath.current !== path) {
      // diagnostic-expected: the client recorded this read, and the chat it was for is no longer open.
      return;
    }
    // diagnostic-expected: the client recorded this read; the shared reconnecting notice explains the wait.
    if (isProjectRuntimeUnavailable(e)) { setRuntimeWait(value => value || 1); return; }
    void logCaughtDiagnostic("interface.assistant_chat.operation_failed", "An assistant chat operation failed.", e, "assistant_chat");setError(queueProblem(e, "The queue could not be read"));}}};
}
