import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { startBundleExport, useBundleExport } from "./bundleExports";

afterEach(() => { vi.restoreAllMocks(); });

describe("bundle exports outlive the page that started them", () => {
  it("downloads after the starting page is gone and shows a later page it is running", async () => {
    let finish!: (bundle: Blob) => void;
    const api = { exportEngagementBundle: vi.fn(() => new Promise<Blob>((resolve) => { finish = resolve; })) };
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    URL.createObjectURL = vi.fn(() => "blob:bundle");
    URL.revokeObjectURL = vi.fn();

    const started = renderHook(() => useBundleExport("project"));
    let task!: Promise<void>;
    act(() => { task = startBundleExport(api, "project", "Apple Bug Bounty"); });
    started.unmount();

    const returned = renderHook(() => useBundleExport("project"));
    expect(returned.result.current).toEqual({ status: "exporting" });
    // A second click joins the running export instead of building another.
    void startBundleExport(api, "project", "Apple Bug Bounty");
    expect(api.exportEngagementBundle).toHaveBeenCalledTimes(1);

    await act(async () => { finish(new Blob(["PK"])); await task; });
    expect(click).toHaveBeenCalledTimes(1);
    expect(returned.result.current).toBeUndefined();
  });

  it("keeps the failure for the Reports page to show", async () => {
    const api = { exportEngagementBundle: vi.fn(async () => { throw new Error("Core could not build the bundle"); }) };
    await act(async () => { await startBundleExport(api, "failing", "Project").catch(() => {}); });
    const { result } = renderHook(() => useBundleExport("failing"));
    expect(result.current).toEqual({ status: "failed", error: "Core could not build the bundle" });
  });
});
