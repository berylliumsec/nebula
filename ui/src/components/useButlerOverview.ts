import { useCallback, useEffect, useRef, useState } from "react";
import type { ApiClient } from "../api/client";
import { butlerResourceKey, getButlerOverview, type ButlerOverview } from "../api/butlerOverview";
import { logCaughtDiagnostic } from "../diagnostics";
import { isProjectRuntimeUnavailable, readWhenProjectReady } from "../api/projectRuntime";

type OverviewList = "watch" | "incident" | "action" | "recovery" | "resource";

type OverviewState = {
  projectId: string;
  overview?: ButlerOverview;
  loading: boolean;
  loadingMore?: OverviewList;
  error?: string;
};

const NEXT_OFFSET = {
  watch: "nextWatchOffset", incident: "nextIncidentOffset", action: "nextActionOffset", recovery: "nextRecoveryOffset", resource: "nextResourceOffset",
} as const;

function joined<T>(before: T[], next: T[], key: (item: T) => string): T[] {
  return [...new Map([...before, ...next].map((item) => [key(item), item])).values()];
}

/** The newest snapshot, with the lists `next` read a further page of extended and the others kept. */
function withNextPages(before: ButlerOverview, next: ButlerOverview, lists: OverviewList[]): ButlerOverview {
  const more = (list: OverviewList) => lists.includes(list);
  return {
    ...next,
    watchedGoals: more("watch") ? joined(before.watchedGoals, next.watchedGoals, (goal) => goal.goalId) : before.watchedGoals,
    incidents: more("incident") ? joined(before.incidents, next.incidents, (incident) => incident.id) : before.incidents,
    actions: more("action") ? joined(before.actions, next.actions, (action) => action.id) : before.actions,
    recoveryCases: more("recovery") ? joined(before.recoveryCases, next.recoveryCases, (item) => item.id) : before.recoveryCases,
    resources: more("resource") ? joined(before.resources, next.resources, butlerResourceKey) : before.resources,
    nextWatchOffset: (more("watch") ? next : before).nextWatchOffset,
    nextIncidentOffset: (more("incident") ? next : before).nextIncidentOffset,
    nextActionOffset: (more("action") ? next : before).nextActionOffset,
    nextRecoveryOffset: (more("recovery") ? next : before).nextRecoveryOffset,
    nextResourceOffset: (more("resource") ? next : before).nextResourceOffset,
  };
}

/** Polls leave a read in progress alone, so one that Core never answers has to end by itself. */
export const OVERVIEW_READ_TIMEOUT_MS = 60_000;

async function readOverview(api: ApiClient, projectId: string, signal: AbortSignal, offsets?: Partial<Record<OverviewList, number>>): Promise<ButlerOverview> {
  const request = new AbortController();
  const cancel = () => request.abort();
  let unanswered = false;
  const timer = setTimeout(() => { unanswered = true; cancel(); }, OVERVIEW_READ_TIMEOUT_MS);
  signal.addEventListener("abort", cancel, { once: true });
  try {
    return await getButlerOverview(api, projectId, request.signal, offsets);
  } catch (caught) {
    if (unanswered && !signal.aborted) throw new Error("Core did not answer in time.", { cause: caught });
    throw caught;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", cancel);
  }
}

/**
 * Core owns oversight; this hook retains only the last snapshot for one project.
 * A shown overview (`waitForProject`) waits while the project's worker starts
 * and reads again when it answers; a background read (the closed dialog's
 * attention count) just keeps its last snapshot, since a starting worker is not
 * an oversight failure.
 */
export function useButlerOverview(api: ApiClient | undefined, projectId: string, coreState: "checking" | "online" | "offline", waitForProject = true) {
  const [state, setState] = useState<OverviewState>({ projectId, loading: true });
  const request = useRef<AbortController | undefined>(undefined);
  // Further pages the operator asked for in each list; a refresh reads them again.
  const pages = useRef<{ projectId: string; more: Partial<Record<OverviewList, number>> }>({ projectId, more: {} });

  const refresh = useCallback(async () => {
    request.current?.abort();
    request.current = undefined;
    if (pages.current.projectId !== projectId) pages.current = { projectId, more: {} };
    if (!api || coreState !== "online") {
      setState((current) => ({
        projectId,
        overview: current.projectId === projectId ? current.overview : undefined,
        loading: false,
        error: api ? undefined : "Core is unavailable. Reconnect and retry.",
      }));
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    setState((current) => ({
      projectId,
      overview: current.projectId === projectId ? current.overview : undefined,
      loading: true,
      loadingMore: current.projectId === projectId ? current.loadingMore : undefined,
    }));
    try {
      let overview = waitForProject
        ? await readWhenProjectReady(api.projectRuntime, () => readOverview(api, projectId, controller.signal), controller.signal)
        : await readOverview(api, projectId, controller.signal);
      // Counted per list: a page asked for meanwhile may be the first of its list.
      const read: Partial<Record<OverviewList, number>> = {};
      while (!controller.signal.aborted) {
        const lists = (Object.keys(NEXT_OFFSET) as OverviewList[])
          .filter((list) => (read[list] ?? 0) < (pages.current.more[list] ?? 0) && overview[NEXT_OFFSET[list]] !== undefined);
        if (!lists.length) break;
        const offsets = Object.fromEntries(lists.map((list) => [list, overview[NEXT_OFFSET[list]]]));
        overview = withNextPages(overview, await readOverview(api, projectId, controller.signal, offsets), lists);
        for (const list of lists) read[list] = (read[list] ?? 0) + 1;
      }
      if (!controller.signal.aborted) setState({ projectId, overview, loading: false });
    } catch (caught) {
      if (controller.signal.aborted) return;
      if (isProjectRuntimeUnavailable(caught)) {
        // diagnostic-expected: not shown, and the project's worker is starting; the shown dialog reads again.
        setState((current) => ({ projectId, overview: current.projectId === projectId ? current.overview : undefined, loading: false }));
        return;
      }
      void logCaughtDiagnostic("interface.butler_oversight.load_failed", "Butler oversight could not be loaded.", caught, "butler_oversight");
      setState((current) => ({
        projectId,
        overview: current.projectId === projectId ? current.overview : undefined,
        loading: false,
        error: caught instanceof Error ? caught.message : "Could not load Butler oversight.",
      }));
    } finally {
      if (request.current === controller) request.current = undefined;
    }
  }, [api, projectId, coreState, waitForProject]);

  useEffect(() => {
    void refresh();
    return () => { request.current?.abort(); };
  }, [refresh]);

  useEffect(() => {
    // Restarting a read in progress would never finish one on a slow Core.
    const resume = () => { if (document.visibilityState === "visible" && !request.current) void refresh(); };
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("online", resume);
    return () => {
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("online", resume);
    };
  }, [refresh]);

  // Core owns Watch and its event stream. Until live project events are exposed,
  // refresh the visible panel at a bounded interval so other agents' work appears.
  useEffect(() => {
    if (!api || coreState !== "online") return;
    const interval = window.setInterval(() => {
      if (document.visibilityState === "visible" && !request.current) void refresh();
    }, 15_000);
    return () => window.clearInterval(interval);
  }, [api, coreState, refresh]);

  const loadMore = useCallback(async (list: OverviewList) => {
    const current = state.projectId === projectId ? state.overview : undefined;
    const offset = current?.[NEXT_OFFSET[list]];
    if (!api || coreState !== "online" || !current || offset === undefined || state.loadingMore) return;
    const more = pages.current.more;
    more[list] = (more[list] ?? 0) + 1;
    setState((previous) => ({ ...previous, loadingMore: list, error: undefined }));
    // A refresh already under way reads the page just asked for as well.
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    try {
      const next = await readOverview(api, projectId, controller.signal, { [list]: offset });
      if (!controller.signal.aborted) setState((previous) => previous.projectId === projectId && previous.overview
        ? { projectId, loading: false, overview: withNextPages(previous.overview, next, [list]) }
        : previous);
    } catch (caught) {
      if (controller.signal.aborted) return;
      more[list] = (more[list] ?? 1) - 1;
      void logCaughtDiagnostic("interface.butler_oversight.more_failed", "More Butler oversight records could not be loaded.", caught, "butler_oversight");
      setState((previous) => previous.projectId === projectId ? {
        ...previous, loadingMore: undefined,
        error: caught instanceof Error ? caught.message : "Could not load more oversight records.",
      } : previous);
    } finally {
      if (request.current === controller) request.current = undefined;
    }
  }, [api, projectId, coreState, state]);

  const current: OverviewState = state.projectId === projectId ? state : { projectId, loading: coreState === "online" };
  return { overview: current.overview, loading: current.loading, loadingMore: current.loadingMore, error: current.error, refresh, loadMore };
}
