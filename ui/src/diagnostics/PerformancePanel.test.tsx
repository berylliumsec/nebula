import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { mapPerformanceSnapshot, mapTurnTimingSummary } from "../api/turnTiming";
import { formatOperationMs, PerformancePanel } from "./PerformancePanel";

const row = (p50: number, p95: number, max: number, share: number | null, count = 2) => ({ p50_ms: p50, p95_ms: p95, max_ms: max, share, count });
const summary = mapTurnTimingSummary({
  turns: 2, provider_turns: 2, harness_turns: 0,
  rows: {
    total: row(14_200, 108_000, 362_000, null), first_token: row(900, 3_800, 11_200, null, 0),
    model: row(6_100, 41_000, 150_000, 0.48), tools: row(4_000, 52_000, 250_000, 0.31),
    approval: row(0, 12_000, 220_000, 0.09), queued: row(300, 4_100, 22_000, 0.04), nebula: row(400, 1_900, 6_000, 0.08),
  },
});
const snapshot = mapPerformanceSnapshot({
  uptime_seconds: 11_520,
  limits: { slow_ms: 250 },
  operations: Array.from({ length: 7 }, (_, index) => ({ operation: `op.${index}`, count: 10 + index, errors: 0, total_ms: 9_000 - index, p50_ms: 20, p95_ms: 410, max_ms: 2_100 })),
  recent_slow: [{ operation: "db.commit", duration_ms: 812, uptime_seconds: 11_500, outcome: "ok" }],
});

describe("PerformancePanel", () => {
  it("shows recent turn percentiles, the slowest operations and slow records", async () => {
    const api = { turnTimingSummary: vi.fn().mockResolvedValue(summary), performanceSnapshot: vi.fn().mockResolvedValue(snapshot) } as unknown as ApiClient;
    render(<PerformancePanel api={api} />);
    expect(await screen.findByText("Operations measured over the last 3h 12m by this Core process · reset on restart")).toBeInTheDocument();
    const turns = screen.getByRole("heading", { name: "Chat turns · last 2" }).closest("article")!;
    expect(within(turns).getByRole("row", { name: /Model/ })).toHaveTextContent("Model6.1s41.0s2m 30s48%");
    // No streamed answer measured a first token, so the row stays out.
    expect(within(turns).queryByRole("row", { name: /First token/ })).not.toBeInTheDocument();

    const operations = screen.getByRole("heading", { name: "Slowest Core operations" }).closest("article")!;
    expect(within(operations).getAllByRole("row")).toHaveLength(6);
    fireEvent.click(within(operations).getByRole("button", { name: "Show all 7 operations" }));
    expect(within(operations).getAllByRole("row")).toHaveLength(8);

    expect(screen.getByText("Recent slow operations · 1 over 250ms")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh performance" })).toBeEnabled();
  });

  it("says which part could not load and keeps the rest", async () => {
    const api = { turnTimingSummary: vi.fn().mockRejectedValue(new Error("503")), performanceSnapshot: vi.fn().mockResolvedValue(snapshot) } as unknown as ApiClient;
    render(<PerformancePanel api={api} />);
    expect(await screen.findByRole("status")).toHaveTextContent("Could not load chat turns.");
    expect(screen.getByRole("heading", { name: "Slowest Core operations" })).toBeInTheDocument();
  });

  it("formats sub-second operations in milliseconds", () => {
    expect(formatOperationMs(412.6)).toBe("413ms");
    expect(formatOperationMs(2_100)).toBe("2.1s");
  });
});
