import { useEffect, useSyncExternalStore } from "react";
import type { ApiClient } from "../api/client";
import type { EngagementExport } from "../api/types";
import { readStorage, writeStorage } from "./browserStorage";

/**
 * Engagement bundle exports are jobs Core runs, followed by the app.
 *
 * Core builds the bundle in the background and keeps the job through worker
 * handoffs and restarts. Leaving the page neither abandons the export nor
 * hides its outcome, and opening Reports later (even after a reload) shows the
 * export still running or ready to download. On the browser that started it, a
 * small bundle downloads as soon as it is ready; a large one waits for a
 * Download click so it can stream to a file instead of being held in memory.
 * Every other browser only shows the export: the bundle is sensitive, and
 * nobody asked for a copy there.
 */
export type BundleExportState =
  | { status: "exporting"; job?: EngagementExport }
  | { status: "ready"; job: EngagementExport; downloading?: boolean }
  | { status: "failed"; error: string; job?: EngagementExport };

type ExportApi = Pick<
  ApiClient,
  | "startEngagementExport"
  | "getEngagementExport"
  | "getLatestEngagementExport"
  | "cancelEngagementExport"
  | "downloadEngagementExport"
>;

/** Bundles up to this size download on their own when they are ready. */
export const AUTO_DOWNLOAD_BYTES = 512 * 1024 * 1024;
export const POLL_MS = 3000;

const states = new Map<string, BundleExportState>();
const following = new Map<string, Promise<void>>();
const refreshed = new Set<string>();
const listeners = new Set<() => void>();

function publish(projectId: string, state: BundleExportState | undefined): void {
  if (state) states.set(projectId, state);
  else states.delete(projectId);
  for (const listener of listeners) listener();
}

export function bundleFilename(projectName: string): string {
  const safe = projectName.trim().replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
  return `${safe || "nebula-project"}.nebula.zip`;
}

function active(job: EngagementExport): boolean {
  return job.status === "queued" || job.status === "exporting";
}

// The exports this browser asked for, so one still running after a reload is
// downloaded here and nowhere else. Only the last few are kept.
const STARTED_KEY = "nebula.bundle-exports.started";
const STARTED_LIMIT = 20;
// The same, for a page whose browser storage is blocked.
const startedInPage = new Set<string>();

function startedHere(): string[] {
  try {
    const saved: unknown = JSON.parse(readStorage(STARTED_KEY) ?? "[]");
    return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === "string") : [];
  } catch {
    // diagnostic-expected: a damaged list only means no automatic download after a reload.
    return [];
  }
}

function rememberStarted(jobId: string): void {
  const ids = startedHere().filter((id) => id !== jobId);
  writeStorage(STARTED_KEY, JSON.stringify([...ids, jobId].slice(-STARTED_LIMIT)));
  if (!startedHere().includes(jobId)) startedInPage.add(jobId);
}

/** Whether this browser owes the operator this download; only one of its tabs gets it. */
function claimDownload(jobId: string): boolean {
  if (startedInPage.delete(jobId)) return true;
  const ids = startedHere();
  if (!ids.includes(jobId)) return false;
  writeStorage(STARTED_KEY, JSON.stringify(ids.filter((id) => id !== jobId)));
  return true;
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function notFound(error: unknown): boolean {
  return typeof error === "object" && error !== null && "status" in error && (error as { status?: unknown }).status === 404;
}

/** The export the project shows now; a cancelled or replaced one is not. */
function isCurrent(projectId: string, jobId: string): boolean {
  return activeJob(projectId)?.id === jobId;
}

/** Follow one export until it ends or another replaces it; the app keeps one follower per export. */
function follow(api: ExportApi, projectId: string, projectName: string, job: EngagementExport): void {
  if (following.has(job.id)) return;
  const task = (async () => {
    let current = job;
    while (active(current)) {
      await sleep(POLL_MS);
      if (!isCurrent(projectId, job.id)) return;
      try {
        current = await api.getEngagementExport(projectId, current.id);
      } catch (error) {
        // diagnostic-expected: a reconnecting Core or worker handoff is retried; a 404 ends the follow with a shown error.
        if (!isCurrent(projectId, job.id)) return;
        if (notFound(error)) {
          publish(projectId, { status: "failed", error: "Core no longer has this export. Export the bundle again." });
          return;
        }
        continue;
      }
      if (!isCurrent(projectId, job.id)) return;
      if (active(current)) publish(projectId, { status: "exporting", job: current });
    }
    settle(api, projectId, projectName, current);
  })().finally(() => following.delete(job.id));
  following.set(job.id, task);
}

function settle(api: ExportApi, projectId: string, projectName: string, job: EngagementExport): void {
  if (job.status === "ready") {
    publish(projectId, { status: "ready", job });
    if (claimDownload(job.id) && (job.sizeBytes ?? Infinity) <= AUTO_DOWNLOAD_BYTES) {
      void downloadBundleExport(api, projectId, projectName).catch(() => {
        // diagnostic-expected: a failed download is published on the export and shown beside its button.
      });
    }
  } else if (job.status === "failed") {
    publish(projectId, { status: "failed", job, error: job.errorDetail ?? "Core could not build the bundle." });
  } else {
    publish(projectId, undefined);
  }
}

function activeJob(projectId: string): EngagementExport | undefined {
  const state = states.get(projectId);
  return state?.status === "exporting" ? state.job : undefined;
}

/**
 * Start one project's bundle export, or join its export already running.
 * Resolves once Core saved the export; the app then follows it and downloads
 * the bundle on this device when it is ready. Rejects if Core refused it.
 */
export async function startBundleExport(
  api: ExportApi,
  projectId: string,
  projectName: string,
  options: { includeArtifactFiles: boolean } = { includeArtifactFiles: true },
): Promise<EngagementExport> {
  publish(projectId, { status: "exporting", job: activeJob(projectId) });
  try {
    const job = await api.startEngagementExport(projectId, options);
    rememberStarted(job.id);
    if (active(job)) {
      publish(projectId, { status: "exporting", job });
      follow(api, projectId, projectName, job);
    } else {
      settle(api, projectId, projectName, job);
    }
    return job;
  } catch (error) {
    publish(projectId, {
      status: "failed",
      error: error instanceof Error ? error.message : "Could not export the engagement bundle.",
    });
    throw error;
  }
}

/** Read the project's saved export once, so a reload shows it running or ready. */
export async function refreshBundleExport(api: ExportApi, projectId: string, projectName: string): Promise<void> {
  if (refreshed.has(projectId) || states.has(projectId)) return;
  refreshed.add(projectId);
  const job = await api.getLatestEngagementExport(projectId);
  if (!job || states.has(projectId)) return;
  if (active(job)) {
    publish(projectId, { status: "exporting", job });
    follow(api, projectId, projectName, job);
  } else if (job.status === "ready") {
    publish(projectId, { status: "ready", job });
  }
}

/** Stop the running export; Core removes its partial file. */
export async function cancelBundleExport(api: ExportApi, projectId: string): Promise<void> {
  const job = activeJob(projectId);
  if (!job) return;
  const cancelled = await api.cancelEngagementExport(projectId, job.id);
  if (!active(cancelled)) publish(projectId, cancelled.status === "ready" ? { status: "ready", job: cancelled } : undefined);
}

interface SaveFilePicker {
  showSaveFilePicker?: (options: { suggestedName: string }) => Promise<{
    createWritable: () => Promise<WritableStream<Uint8Array>>;
  }>;
}

/**
 * Save the ready bundle on this device. A large bundle streams straight to a
 * chosen file where the browser can write one; otherwise the bundle downloads
 * through a Blob, which holds it in memory while it downloads.
 */
export async function downloadBundleExport(api: ExportApi, projectId: string, projectName: string): Promise<void> {
  const state = states.get(projectId);
  if (state?.status !== "ready" || state.downloading) return;
  const job = state.job;
  const filename = bundleFilename(projectName);
  publish(projectId, { status: "ready", job, downloading: true });
  try {
    const picker = (globalThis as unknown as SaveFilePicker).showSaveFilePicker;
    if (picker && (job.sizeBytes ?? 0) > AUTO_DOWNLOAD_BYTES) {
      const handle = await picker({ suggestedName: filename });
      const response = await api.downloadEngagementExport(projectId, job.id);
      if (!response.body) throw new Error("Core did not send the bundle.");
      await response.body.pipeTo(await handle.createWritable());
    } else {
      const response = await api.downloadEngagementExport(projectId, job.id);
      const url = URL.createObjectURL(await response.blob());
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    }
    publish(projectId, { status: "ready", job });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      // The operator closed the save dialog; the bundle stays ready.
      publish(projectId, { status: "ready", job });
      return;
    }
    publish(projectId, {
      status: "failed",
      job,
      error: error instanceof Error ? error.message : "Could not download the engagement bundle.",
    });
    throw error;
  }
}

export function dismissBundleExportError(projectId: string): void {
  if (states.get(projectId)?.status === "failed") publish(projectId, undefined);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * The project's export as this app follows it. With ``refresh``, the saved
 * export is read once, so a reloaded page shows it running or ready.
 */
export function useBundleExport(
  projectId: string | undefined,
  refresh?: { api: ExportApi | undefined; projectName: string | undefined },
): BundleExportState | undefined {
  const api = refresh?.api;
  const projectName = refresh?.projectName;
  useEffect(() => {
    if (!api || !projectId || projectName === undefined) return;
    void refreshBundleExport(api, projectId, projectName).catch(() => {
      // diagnostic-expected: the saved export is read again on the next visit; the export itself is unaffected.
      refreshed.delete(projectId);
    });
  }, [api, projectId, projectName]);
  return useSyncExternalStore(subscribe, () => (projectId ? states.get(projectId) : undefined));
}

/** Test seam: forget every export the app follows. */
export function resetBundleExportsForTest(): void {
  states.clear();
  following.clear();
  refreshed.clear();
  startedInPage.clear();
}
