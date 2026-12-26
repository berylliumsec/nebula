import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ReportRender } from "../../api/types";
import { followReportRender } from "./reportRender";

const render = (status: ReportRender["status"]) => ({ id: "render-1", status, warnings: [] }) as unknown as ReportRender;

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

it("keeps waiting for a render that runs for minutes, through a Core outage", async () => {
  const started = Date.now();
  const api = { getReportRender: vi.fn(async () => {
    const elapsed = Date.now() - started;
    if (elapsed > 60_000 && elapsed < 70_000) throw new Error("Core is reconnecting");
    return render(elapsed < 280_000 ? "queued" : "completed");
  }) };
  const done = followReportRender(api, render("queued"));
  await vi.advanceTimersByTimeAsync(285_000);
  await expect(done).resolves.toMatchObject({ status: "completed" });
});

it("stops on a refusal, and when nobody waits for it any more", async () => {
  const refusal = Object.assign(new Error("not found"), { status: 404 });
  const refused = followReportRender({ getReportRender: vi.fn().mockRejectedValue(refusal) }, render("queued"));
  const expectation = expect(refused).rejects.toBe(refusal);
  await vi.advanceTimersByTimeAsync(1000);
  await expectation;

  const api = { getReportRender: vi.fn(async () => render("queued")) };
  let left = false;
  const abandoned = followReportRender(api, render("queued"), { abandoned: () => left });
  await vi.advanceTimersByTimeAsync(1000);
  left = true;
  await vi.advanceTimersByTimeAsync(1000);
  await expect(abandoned).resolves.toMatchObject({ status: "queued" });
});
