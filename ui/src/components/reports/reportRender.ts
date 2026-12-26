import type { ApiClient } from "../../api/client";
import type { ReportRender } from "../../api/types";

/** Most PDFs are ready within seconds; a long render is then read once a second. */
const FAST_READS = 150;
const FAST_READ_MS = 200;
const SLOW_READ_MS = 1000;
/** Core restarts and worker handoffs interrupt a few reads, not this many in a row. */
const MAX_FAILED_READS = 30;

function answered(error: unknown): boolean {
  const status = typeof error === "object" && error !== null && "status" in error ? (error as { status?: unknown }).status : undefined;
  return typeof status === "number" && status >= 400 && status < 500;
}

/**
 * Follow a report PDF until Core ends it. Core stops a stuck render itself and
 * reports it as failed, so the browser never gives up on one still running.
 * Resolves early, with the render still active, once ``abandoned`` is true.
 */
export async function followReportRender(
  api: Pick<ApiClient, "getReportRender">,
  render: ReportRender,
  { onProgress, abandoned = () => false }: { onProgress?: (render: ReportRender) => void; abandoned?: () => boolean } = {},
): Promise<ReportRender> {
  let current = render;
  let failures = 0;
  for (let read = 0; (current.status === "queued" || current.status === "rendering") && !abandoned(); read += 1) {
    onProgress?.(current);
    await new Promise((resolve) => setTimeout(resolve, read < FAST_READS && !failures ? FAST_READ_MS : SLOW_READ_MS));
    try {
      current = await api.getReportRender(current.id);
      failures = 0;
    } catch (error) {
      // diagnostic-expected: a reconnecting Core is asked again; a refusal or a lasting outage is thrown and shown.
      failures += 1;
      if (answered(error) || failures >= MAX_FAILED_READS) throw error;
    }
  }
  return current;
}
