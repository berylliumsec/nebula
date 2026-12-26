import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import type { EngagementExport } from "../api/types";
import {
  cancelBundleExport,
  POLL_MS,
  resetBundleExportsForTest,
  startBundleExport,
  useBundleExport,
} from "./bundleExports";

function job(overrides: Partial<EngagementExport> = {}): EngagementExport {
  return {
    id: "export-1",
    engagementId: "project",
    status: "exporting",
    includeArtifactFiles: true,
    attempts: 1,
    recordsWritten: 0,
    filesWritten: 0,
    excludedEntityKinds: [],
    revision: 1,
    ...overrides,
  };
}

function exportApi(reads: EngagementExport[]) {
  return {
    startEngagementExport: vi.fn(async () => job({ status: "queued" })),
    getEngagementExport: vi.fn(async () => reads.shift() ?? job({ status: "ready", sizeBytes: 2 })),
    getLatestEngagementExport: vi.fn(async (): Promise<EngagementExport | undefined> => undefined),
    cancelEngagementExport: vi.fn(async () => job({ status: "cancelled" })),
    downloadEngagementExport: vi.fn(async () => ({ body: null, blob: async () => new Blob(["PK"]) }) as unknown as Response),
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  resetBundleExportsForTest();
  localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("bundle exports are Core jobs the app follows", () => {
  it("follows the saved export past the starting page and downloads it when ready", async () => {
    const api = exportApi([job({ recordsWritten: 1200 })]);
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    URL.createObjectURL = vi.fn(() => "blob:bundle");
    URL.revokeObjectURL = vi.fn();

    const started = renderHook(() => useBundleExport("project"));
    await act(async () => { await startBundleExport(api, "project", "Apple Bug Bounty", { includeArtifactFiles: false }); });
    expect(api.startEngagementExport).toHaveBeenCalledWith("project", { includeArtifactFiles: false });
    started.unmount();

    const returned = renderHook(() => useBundleExport("project"));
    expect(returned.result.current).toMatchObject({ status: "exporting", job: { status: "queued" } });

    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS); });
    expect(returned.result.current).toMatchObject({ status: "exporting", job: { recordsWritten: 1200 } });

    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS); });
    expect(api.downloadEngagementExport).toHaveBeenCalledWith("project", "export-1");
    await act(async () => { await vi.waitFor(() => expect(click).toHaveBeenCalledTimes(1)); });
    expect(returned.result.current).toEqual({ status: "ready", job: expect.objectContaining({ status: "ready" }) });
  });

  it("keeps following through a Core outage instead of failing the export", async () => {
    const api = exportApi([]);
    api.getEngagementExport
      .mockRejectedValueOnce(new Error("Core is reconnecting"))
      .mockResolvedValueOnce(job({ status: "failed", errorDetail: "The Core host is running out of disk space" }));
    const { result } = renderHook(() => useBundleExport("project"));
    await act(async () => { await startBundleExport(api, "project", "Project"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS * 2); });
    expect(result.current).toMatchObject({ status: "failed", error: "The Core host is running out of disk space" });
  });

  it("shows a running export to a page opened after a reload", async () => {
    const api = exportApi([job({ status: "exporting", recordsWritten: 5 })]);
    api.getLatestEngagementExport.mockResolvedValueOnce(job({ status: "exporting" }));
    const { result } = renderHook(() => useBundleExport("project", { api, projectName: "Project" }));
    await act(async () => { await Promise.resolve(); });
    expect(result.current).toMatchObject({ status: "exporting", job: { id: "export-1" } });
    expect(api.startEngagementExport).not.toHaveBeenCalled();
  });

  it("downloads a running export after a reload only on the browser that started it", async () => {
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    URL.createObjectURL = vi.fn(() => "blob:bundle");
    URL.revokeObjectURL = vi.fn();
    const openReports = async () => {
      const api = exportApi([]);
      api.getLatestEngagementExport.mockResolvedValueOnce(job({ status: "exporting" }));
      const page = renderHook(() => useBundleExport("project", { api, projectName: "Project" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS); });
      expect(page.result.current).toMatchObject({ status: "ready" });
      page.unmount();
      resetBundleExportsForTest(); // the page is closed; browser storage stays
      return api.downloadEngagementExport.mock.calls.length;
    };

    // Another browser follows the export and offers it, without a copy landing there.
    expect(await openReports()).toBe(0);

    const closedPage = exportApi([]);
    closedPage.getEngagementExport.mockReturnValue(new Promise(() => {}));
    await act(async () => { await startBundleExport(closedPage, "project", "Project"); });
    resetBundleExportsForTest();
    expect(await openReports()).toBe(1);
    // A second tab or a later visit does not download it again.
    expect(await openReports()).toBe(0);
  });

  it("follows a new export started just after cancelling the previous one", async () => {
    const jobs = new Map<string, EngagementExport>();
    const api = {
      ...exportApi([]),
      startEngagementExport: vi.fn(async () => { const id = `export-${jobs.size + 1}`; const next = job({ id, status: "exporting" }); jobs.set(id, next); return next; }),
      getEngagementExport: vi.fn(async (_p: string, id: string) => jobs.get(id)!),
      cancelEngagementExport: vi.fn(async (_p: string, id: string) => { const next = job({ id, status: "cancelled" }); jobs.set(id, next); return next; }),
    };
    const { result } = renderHook(() => useBundleExport("project"));
    await act(async () => { await startBundleExport(api, "project", "P"); });
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    await act(async () => { await cancelBundleExport(api, "project"); });
    expect(result.current).toBeUndefined();
    await act(async () => { await startBundleExport(api, "project", "P", { includeArtifactFiles: false }); });
    expect(result.current).toMatchObject({ status: "exporting", job: { id: "export-2" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(POLL_MS * 5); });
    expect(jobs.get("export-2")!.status).toBe("exporting"); // Core is still building it
    expect(result.current).toMatchObject({ status: "exporting", job: { id: "export-2" } });
  });
});
