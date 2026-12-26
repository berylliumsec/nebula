import type { ApiClient } from "./api/client";

export interface ProjectWorkItem {
  id: string;
  engagement_id: string;
  title: string;
  status: string;
  priority: string;
  assignee_session_id: string | null;
  source_kind: string;
  source_id: string | null;
  last_update_at: string | null;
}

export interface ProjectWorkUpdate {
  id: string;
  engagement_id: string;
  item_id: string;
  summary: string;
  next_step: string | null;
  blocker: string | null;
  created_at: string;
  source_session_id: string | null;
  source_engagement_id: string | null;
}

/** Core returns at most this many items in one answer, newest first. */
const workPageSize = 500;

/** Every item of a Work listing, read in pages; an item that moves to the next page meanwhile counts once. */
async function readWorkItemPages<T extends { id: string }>(api: Pick<ApiClient, "request">, resource: string, signal?: AbortSignal): Promise<T[]> {
  const items = new Map<string, T>();
  for (let offset = 0; ; offset += workPageSize) {
    const page = await api.request<T[]>(`${resource}?offset=${offset}&limit=${workPageSize}`, { signal });
    for (const item of page) if (!items.has(item.id)) items.set(item.id, item);
    if (page.length < workPageSize) return [...items.values()];
  }
}

export function readProjectWorkItems<T extends { id: string }>(api: Pick<ApiClient, "request">, projectId: string, signal?: AbortSignal): Promise<T[]> {
  return readWorkItemPages<T>(api, `engagements/${encodeURIComponent(projectId)}/work`, signal);
}

/** Core's shared listing of every project's items, which wakes no project worker. */
export function readAllWorkItems<T extends { id: string }>(api: Pick<ApiClient, "request">, signal?: AbortSignal): Promise<T[]> {
  return readWorkItemPages<T>(api, "work/items", signal);
}

export function activeProjectWorkItems<T extends ProjectWorkItem>(items: T[]): T[] {
  return items.filter((item) => item.status !== "done").sort((left, right) => {
    const recent = Date.parse(right.last_update_at ?? "") - Date.parse(left.last_update_at ?? "");
    if (Number.isFinite(recent) && recent !== 0) return recent;
    if (left.last_update_at && !right.last_update_at) return -1;
    if (right.last_update_at && !left.last_update_at) return 1;
    return left.id.localeCompare(right.id);
  });
}

/** The current summary must come from a saved check-in on an unfinished item. */
export function currentProjectWorkItem<T extends ProjectWorkItem>(items: T[], sessionId?: string): T | undefined {
  const active = activeProjectWorkItems(items).filter((item) => item.last_update_at);
  if (!sessionId) return active[0];
  return active.find((item) => item.assignee_session_id === sessionId
    || (item.source_kind === "chat" && item.source_id === sessionId)) ?? active[0];
}
