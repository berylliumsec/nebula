import { useSyncExternalStore } from "react";
import type { ApiClient } from "../api/client";

/**
 * Engagement bundle exports outlive the page that started them.
 *
 * A large project's bundle takes minutes to build. The export belongs to the
 * app, not to the Reports page: leaving the page neither abandons it nor hides
 * its outcome, the download starts when Core answers, and returning to Reports
 * shows it still running or the error it ended with.
 */
export type BundleExportState =
  | { status: "exporting" }
  | { status: "failed"; error: string };

const states = new Map<string, BundleExportState>();
const running = new Map<string, Promise<void>>();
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

function download(filename: string, content: Blob): void {
  const url = URL.createObjectURL(content);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/**
 * Export one project's bundle and download it on this device. A second call
 * while that project's export runs joins it instead of building another.
 * Resolves once the download started; rejects with the export's error.
 */
export function startBundleExport(
  api: Pick<ApiClient, "exportEngagementBundle">,
  projectId: string,
  projectName: string,
): Promise<void> {
  const existing = running.get(projectId);
  if (existing) return existing;
  publish(projectId, { status: "exporting" });
  const task = (async () => {
    try {
      download(bundleFilename(projectName), await api.exportEngagementBundle(projectId));
      publish(projectId, undefined);
    } catch (error) {
      publish(projectId, {
        status: "failed",
        error: error instanceof Error ? error.message : "Could not export the engagement bundle.",
      });
      throw error;
    } finally {
      running.delete(projectId);
    }
  })();
  running.set(projectId, task);
  return task;
}

export function dismissBundleExportError(projectId: string): void {
  if (states.get(projectId)?.status === "failed") publish(projectId, undefined);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useBundleExport(projectId: string | undefined): BundleExportState | undefined {
  return useSyncExternalStore(subscribe, () => (projectId ? states.get(projectId) : undefined));
}
