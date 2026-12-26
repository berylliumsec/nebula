import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { useButlerOverview } from "./useButlerOverview";

vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));

const incident = (id: number) => ({ id: `incident-${id}`, incident_key: `key-${id}`, revision: 1, status: "open", summary: `Incident ${id}` });
const base = { project_id: "project-a", authority: "watch", summary: { watched_goals: 0, open_incidents: 3, acknowledged_incidents: 0, resolved_incidents: 0 } };

/** Core's paging: two incidents a page, newest first; `hold` keeps the reads it matches open. */
function core(incidents: () => number[]) {
  const held: Array<() => void> = [];
  const state = { hold: undefined as RegExp | undefined };
  const request = vi.fn(async (path: string, options?: { signal?: AbortSignal }) => {
    if (state.hold?.test(path)) {
      await new Promise<void>((resolve, reject) => {
        held.push(resolve);
        options?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
      });
    }
    const offset = Number(/incident_offset=(\d+)/.exec(path)?.[1] ?? 0);
    const all = incidents();
    return { ...base, incidents: all.slice(offset, offset + 2).map(incident), next_incident_offset: offset + 2 < all.length ? offset + 2 : null };
  });
  return { api: { request } as unknown as ApiClient, request, state, release: () => { state.hold = undefined; held.splice(0).forEach((resolve) => resolve()); } };
}
const poll = () => act(async () => { document.dispatchEvent(new Event("visibilitychange")); });

describe("useButlerOverview", () => {
  const open = async (server: ReturnType<typeof core>) => {
    const { result } = renderHook(() => useButlerOverview(server.api, "project-a", "online"));
    await waitFor(() => expect(result.current.overview).toBeDefined());
    return { result, shown: () => result.current.overview?.incidents.map((item) => item.id) };
  };

  it("reads the shown pages again on a refresh, so later records stay and settled ones leave", async () => {
    let incidents = [5, 4, 3, 2, 1];
    const { result, shown } = await open(core(() => incidents));
    await act(async () => { await result.current.loadMore("incident"); });
    expect(shown()).toEqual(["incident-5", "incident-4", "incident-3", "incident-2"]);
    incidents = [6, 5, 4, 2, 1];
    await poll();
    await waitFor(() => expect(shown()).toEqual(["incident-6", "incident-5", "incident-4", "incident-2"]));
    expect(result.current.overview?.nextIncidentOffset).toBe(4);
    expect(result.current.loading).toBe(false);
  });

  it("does not let a poll abort a page being read", async () => {
    const server = core(() => [3, 2, 1]);
    const { result, shown } = await open(server);
    server.state.hold = /incident_offset=2/;
    act(() => { void result.current.loadMore("incident"); });
    await waitFor(() => expect(result.current.loadingMore).toBe("incident"));
    await poll();
    await act(async () => { server.release(); });
    await waitFor(() => expect(shown()).toEqual(["incident-3", "incident-2", "incident-1"]));
    expect(result.current.loadingMore).toBeUndefined();
  });

  it("answers a page asked for while a poll is reading", async () => {
    const server = core(() => [3, 2, 1]);
    const { result, shown } = await open(server);
    server.state.hold = /overview$/;
    await poll();
    expect(result.current.loading).toBe(true);
    act(() => { void result.current.loadMore("incident"); });
    expect(result.current.loadingMore).toBe("incident");
    await act(async () => { server.release(); });
    await waitFor(() => expect(shown()).toEqual(["incident-3", "incident-2", "incident-1"]));
    expect(result.current.loadingMore).toBeUndefined();
  });
});
