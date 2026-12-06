import { describe, expect, it } from "vitest";
import type { ButlerBoardItem } from "../api/butlerBoard";
import { cardRuntime } from "./ButlerModePage";

function item(over: Partial<ButlerBoardItem> = {}): ButlerBoardItem {
  return {
    sessionId: "s", title: "Parked fuzzing", project: { id: "p", name: "Apple Bug Bounty" }, section: "active", state: "idle",
    backend: "harness", harnessProfileId: "claude", model: "claude-opus-5-5", isSubagent: false, updatedAt: "2026-12-06T00:00:00Z",
    hold: { id: "h", reason: "Priorities changed", createdAt: "2026-12-06T00:00:00Z" },
    ...over,
  } as ButlerBoardItem;
}
const PROFILES: Record<string, string> = { "harness:claude": "Claude Code", "provider:router": "OpenRouter" };
const names = (kind: "provider" | "harness", id?: string) => PROFILES[`${kind}:${id}`];

describe("cardRuntime", () => {
  it("names the model a held chat's last turn ran on", () => {
    const ran = cardRuntime(item({ lastTurn: { backend: "harness", model: "claude-opus-5-5", at: "2026-12-06T00:00:00Z" } }), names);
    expect(ran).toEqual({ kind: "harness", label: "claude-opus-5-5", title: "Last turn ran on Harness · Claude Code · claude-opus-5-5" });
  });

  it("shows the model the next turn moves to when the setting changed since", () => {
    const ran = cardRuntime(item({ backend: "provider", harnessProfileId: undefined, providerProfileId: "router", model: "flash", lastTurn: { backend: "harness", model: "claude-opus-5-5", at: "2026-12-06T00:00:00Z" } }), names);
    expect(ran.kind).toBe("harness");
    expect(ran.label).toBe("claude-opus-5-5 → flash");
    expect(ran.title).toBe("Last turn ran on Harness · claude-opus-5-5; the next turn runs on flash");
  });

  it("falls back to the configured runtime before a chat's first turn", () => {
    expect(cardRuntime(item(), names)).toEqual({ kind: "harness", label: "claude-opus-5-5", title: "Runs on Harness · Claude Code · claude-opus-5-5" });
  });
});
