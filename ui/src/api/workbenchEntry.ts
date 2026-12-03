import {ApiError, type ApiClient} from "./client";
import type {PersistedChatMessage} from "./types";

export const CHAT_HISTORY_PAGE_SIZE = 60;

export async function readRecentChatHistory(api: ApiClient, sessionId: string, signal?: AbortSignal) {
  const page = await api.listChatMessages(sessionId, signal, {
    includeReplaced: true, limit: CHAT_HISTORY_PAGE_SIZE + 1,
  });
  return splitRecentChatHistory(page);
}

function splitRecentChatHistory(page: PersistedChatMessage[]) {
  const hasOlder = page.length > CHAT_HISTORY_PAGE_SIZE;
  const history = hasOlder ? page.slice(1) : page;
  return {
    active: history.filter(message => !message.replacedAt),
    replaced: history.filter(message => message.replacedAt),
    beforeId: history[0]?.id,
    hasOlder,
  };
}

export function isMissingWorkbenchChat(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.code === "workbench_chat_not_found";
}

export function startWorkbenchEntry(api: ApiClient, projectId: string, sessionId: string, signal: AbortSignal) {
  let ready: {revision: number; history: ReturnType<typeof splitRecentChatHistory> | undefined} | undefined;
  const read = api.getWorkbenchChat(projectId, sessionId, signal).then(({session, messages}) => {
    if (session.id !== sessionId || session.engagementId !== projectId) {
      throw new ApiError("Conversation is not in this project", 404, undefined, {code: "workbench_chat_not_found"});
    }
    ready = {
      revision: session.revision,
      history: session.isSideChat ? undefined : splitRecentChatHistory(messages),
    };
    return {session, ...ready};
  });
  const summary = read.then(entry => entry.session);
  void summary.catch(() => {
    // diagnostic-expected: the mounted Workbench handles lookup errors on the original promise.
  });
  let available = true;
  return {
    api, projectId, sessionId, summary,
    takeHistory(revision: number | undefined) {
      if (!available || signal.aborted) return undefined;
      available = false;
      if (ready) {
        if (revision !== ready.revision || !ready.history) return undefined;
        return {ready: ready.history, result: Promise.resolve(ready.history)};
      }
      const result = read.then(entry => revision === entry.revision ? entry.history : undefined, (error: unknown) => {
        if (isMissingWorkbenchChat(error)) throw error;
        return undefined;
      });
      return {ready: undefined, result};
    },
  };
}

export type WorkbenchEntryRead = ReturnType<typeof startWorkbenchEntry>;
