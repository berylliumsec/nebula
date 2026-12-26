import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { OVERVIEW_READ_TIMEOUT_MS, useButlerOverview } from "./useButlerOverview";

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

  describe("on a slow Core", () => {
    /** Two incidents and two actions a page; every read takes `delay` ms and carries a newer version. */
    function slowCore() {
      const state = { delay: 0, version: 0 };
      const request = vi.fn((path: string, options?: { signal?: AbortSignal }) => new Promise((resolve, reject) => {
        options?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        const page = (list: string) => {
          const offset = Number(new RegExp(`${list}_offset=(\\d+)`).exec(path)?.[1] ?? 0);
          return { ids: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9].slice(offset, offset + 2), next: offset + 2 < 10 ? offset + 2 : null };
        };
        const [incidents, actions] = [page("incident"), page("action")];
        if (!Number.isFinite(state.delay)) return;
        setTimeout(() => resolve({
          ...base, summary: { ...base.summary, open_incidents: ++state.version },
          incidents: incidents.ids.map(incident), next_incident_offset: incidents.next,
          actions: actions.ids.map((id) => ({ id: `action-${id}`, action_type: "x", status: "applied", summary: `Action ${id}` })), next_action_offset: actions.next,
        }), state.delay);
      }));
      return { api: { request } as unknown as ApiClient, request, state };
    }
    const step = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    beforeEach(() => { vi.useFakeTimers(); });
    afterEach(() => { vi.useRealTimers(); });

    it("finishes a refresh of several pages that takes longer than the poll interval", async () => {
      const server = slowCore();
      const { result } = renderHook(() => useButlerOverview(server.api, "project-a", "online"));
      await step(100);
      for (let page = 0; page < 3; page += 1) { act(() => { void result.current.loadMore("incident"); }); await step(100); }
      const before = result.current.overview!.summary.openIncidents;
      server.state.delay = 4_000;
      await step(32_000); // The poll at 15 s starts a refresh of 16 s.
      expect(result.current.overview!.summary.openIncidents).toBeGreaterThan(before);
      expect(result.current.overview!.incidents).toHaveLength(8);
    });

    it("reads a page asked for while a refresh is on a later page of another list", async () => {
      const server = slowCore();
      const { result } = renderHook(() => useButlerOverview(server.api, "project-a", "online"));
      await step(100);
      act(() => { void result.current.loadMore("incident"); }); await step(100);
      server.state.delay = 1_000;
      await poll(); await step(1_500);
      act(() => { void result.current.loadMore("action"); });
      expect(result.current.loadingMore).toBe("action");
      await step(3_000);
      expect(result.current.overview!.actions).toHaveLength(4);
      expect(result.current.overview!.incidents).toHaveLength(4);
      expect(result.current.loadingMore).toBeUndefined();
    });

    it("ends a read Core never answers, says so, and polls again", async () => {
      const server = slowCore();
      const { result } = renderHook(() => useButlerOverview(server.api, "project-a", "online"));
      await step(100);
      server.state.delay = Number.POSITIVE_INFINITY;
      await poll();
      const reads = server.request.mock.calls.length;
      await step(OVERVIEW_READ_TIMEOUT_MS - 1_000);
      expect(server.request).toHaveBeenCalledTimes(reads);
      server.state.delay = 0;
      await step(1_000);
      expect(result.current).toMatchObject({ loading: false, error: "Core did not answer in time." });
      await step(15_100);
      expect(result.current).toMatchObject({ loading: false, error: undefined });
      expect(server.request).toHaveBeenCalledTimes(reads + 1);
    });
  });
});
