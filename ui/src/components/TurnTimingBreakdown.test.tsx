import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { mapTurnTiming, type TurnTiming } from "../api/turnTiming";
import { TurnTimingBreakdown, TurnTimingRows } from "./TurnTimingBreakdown";

const provider: TurnTiming = mapTurnTiming({
  turn_id: "turn-1",
  backend: "provider",
  status: "complete",
  complete: true,
  total_ms: 18_400,
  parts: { queued: 900, model: 8_600, tools: 5_100, approval: 3_200, nebula: 600 },
  model_calls: 3,
  first_token_ms: 1_100,
  tool_calls: 5,
  slowest_tool: { name: "shell.run", ms: 3_400 },
  approvals: 1,
});

describe("TurnTimingRows", () => {
  it("lists each part with its duration and detail", () => {
    render(<TurnTimingRows timing={provider} />);
    expect(screen.getByText("18.4s elapsed")).toBeInTheDocument();
    const rows = within(screen.getByRole("list", { name: "Where the time went" })).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Model8.6s3 calls · first token 1.1s",
      "Tools5.1s5 calls · slowest shell.run 3.4s",
      "Approval3.2s1 approval",
      "Queued0.9swaiting for capacity",
      "Nebula0.6spreparing, saving, routing",
    ]);
  });

  it("names a harness turn's parts and leaves out empty ones", () => {
    const harness = mapTurnTiming({
      turn_id: "turn-2", backend: "harness", status: "complete", complete: true, total_ms: 134_000,
      parts: { queued: 2_000, model: 61_000, tools: 70_000, approval: 0, nebula: 1_000 },
      tool_calls: 12, slowest_tool: { name: "nmap", ms: 48_000 }, harness_kind: "codex",
    });
    render(<TurnTimingRows timing={harness} />);
    const rows = within(screen.getByRole("list", { name: "Where the time went" })).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Harness1m 01sCodex",
      "Commands1m 10s12 commands · slowest nmap 48.0s",
      "Queued2.0swaiting for capacity",
      "Nebula1.0spreparing, saving, routing",
    ]);
  });
});

it("shows parts under a tenth of a second in milliseconds", () => {
  const quick = mapTurnTiming({
    turn_id: "turn-3", backend: "provider", status: "complete", complete: true, total_ms: 3_502,
    parts: { queued: 199, model: 2_934, tools: 11, approval: 0, nebula: 358 },
    model_calls: 2, tool_calls: 1, slowest_tool: { name: "workspace.find", ms: 11 },
  });
  render(<TurnTimingRows timing={quick} />);
  expect(screen.getByText("1 call · slowest workspace.find 11ms")).toBeInTheDocument();
  expect(screen.getByText("11ms")).toBeInTheDocument();
});

describe("TurnTimingBreakdown", () => {
  it("loads the answer's breakdown, keeping the elapsed line until it arrives", async () => {
    const chatMessageTiming = vi.fn().mockResolvedValue(provider);
    render(<TurnTimingBreakdown api={{ chatMessageTiming } as unknown as ApiClient} sessionId="s1" messageId="m1" fallback="18.4s elapsed" />);
    expect(screen.getByText("18.4s elapsed")).toHaveAttribute("aria-busy", "true");
    expect(await screen.findByRole("list", { name: "Where the time went" })).toBeInTheDocument();
    expect(chatMessageTiming).toHaveBeenCalledWith("s1", "m1", expect.any(AbortSignal));
  });

  it("keeps the elapsed line when the breakdown is unavailable", async () => {
    const chatMessageTiming = vi.fn().mockRejectedValue(new Error("not found"));
    render(<TurnTimingBreakdown api={{ chatMessageTiming } as unknown as ApiClient} sessionId="s1" messageId="m1" fallback="8.2s elapsed" />);
    await waitFor(() => expect(screen.getByText("8.2s elapsed")).toHaveAttribute("aria-busy", "false"));
    expect(screen.queryByRole("list", { name: "Where the time went" })).not.toBeInTheDocument();
  });
});
