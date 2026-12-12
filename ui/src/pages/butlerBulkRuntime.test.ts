import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { ButlerBoardItem } from "../api/butlerBoard";
import type { HarnessProfile, ProviderHealth } from "../api/types";
import { applyBulkRuntime, bulkRuntimeTally, effortOptions, planBulkRuntime, runtimeCatalogNotice, undoPlans, type RuntimeCatalog } from "./butlerBulkRuntime";

const catalog: RuntimeCatalog = {
  providers: [{ id: "router", name: "OpenRouter", enabled: true, models: ["flash", "pro"], defaultModel: "flash" } as unknown as ProviderHealth],
  harnesses: [{
    id: "claude", name: "Claude Code", enabled: true, models: ["opus"], defaultModel: "opus",
    modelOptions: [{ model: "opus", reasoningEfforts: [{ id: "low", label: "Low" }, { id: "high", label: "High" }], serviceTiers: [] }],
  } as unknown as HarnessProfile],
};

function item(sessionId: string, over: Partial<ButlerBoardItem> = {}): ButlerBoardItem {
  return {
    sessionId, title: sessionId, project: { id: "p", name: "P" }, section: "active", state: "idle",
    backend: "provider", providerProfileId: "router", model: "flash", isSubagent: false, updatedAt: "2026-12-06T00:00:00Z",
    ...over,
  };
}

describe("planBulkRuntime", () => {
  it("changes nothing while every field keeps each chat's value", () => {
    const plans = planBulkRuntime([item("a"), item("b", { backend: "harness", harnessProfileId: "claude", model: "opus" })], {}, catalog);
    expect(plans.every((plan) => plan.skip === "Nothing to change")).toBe(true);
  });

  it("switches busy chats after their turn, idle chats now, and skips chats already there", () => {
    const plans = planBulkRuntime([
      item("busy", { turnId: "t1", state: "working" }),
      item("idle"),
      item("there", { backend: "harness", harnessProfileId: "claude", model: "opus" }),
    ], { backend: "harness", profileId: "claude", model: "opus" }, catalog);
    expect(plans.map((plan) => [plan.item.sessionId, plan.when, plan.skip])).toEqual([
      ["busy", "after_turn", undefined],
      ["idle", "now", undefined],
      ["there", "now", "Already on this runtime"],
    ]);
  });

  it("applies a same-provider model change at once even while the chat works", () => {
    const [plan] = planBulkRuntime([item("busy", { turnId: "t1" })], { backend: "provider", profileId: "router", model: "pro" }, catalog);
    expect(plan.when).toBe("now");
  });

  it("applies effort alone where the model offers it and says why elsewhere", () => {
    const plans = planBulkRuntime([
      item("provider"),
      item("harness", { backend: "harness", harnessProfileId: "claude", model: "opus" }),
    ], { effort: "medium" }, catalog);
    expect(plans[0].effort).toEqual({ field: "reasoningEffort", value: "medium" });
    expect(plans[1].skip).toBe("opus has no medium effort");
    expect(effortOptions(catalog, { backend: "harness", profileId: "claude", model: "opus" })).toEqual(["low", "high"]);
  });
});

describe("applyBulkRuntime", () => {
  it("writes each chat's runtime, reports queued and refused switches, and plans Undo", async () => {
    const sessions: Record<string, unknown> = {
      a: { id: "a", revision: 3, backend: "harness", harnessProfileId: "claude", model: "opus", assistantConfig: { harnessReasoningEffort: "high" } },
      b: { id: "b", revision: 5, backend: "provider", providerId: "router", model: "flash", reasoningEffort: "low" },
      c: { id: "c", revision: 1, backend: "provider", providerId: "router", model: "flash" },
    };
    const getChatSession = vi.fn(async (id: string) => sessions[id]);
    const conflict = Object.assign(new Error("conversation changed"), { status: 409 });
    let conflicted = false;
    const updateChatAssistantConfig = vi.fn(async (id: string, revision: number) => {
      if (id === "b" && !conflicted) { conflicted = true; throw conflict; }
      if (id === "c") throw new Error("this provider model is not verified for command tools");
      return { sessionId: id, revision: revision + 1, settings: {}, session: id === "b" ? { pendingRuntimeSwitch: { status: "waiting_for_idle" } } : {} };
    });
    const api = { getChatSession, updateChatAssistantConfig } as unknown as ApiClient;
    const items = [item("a", { backend: "harness", harnessProfileId: "claude", model: "opus" }), item("b"), item("c")];
    const plans = planBulkRuntime(items, { backend: "provider", profileId: "router", model: "pro", effort: "high" }, catalog);
    const outcomes = await applyBulkRuntime(api, plans, undefined, undefined, 1);

    // Harness → provider: Core clears provider effort, so it follows in a second write.
    expect(updateChatAssistantConfig).toHaveBeenNthCalledWith(1, "a", 3, { backend: "provider", profileId: "router", model: "pro" });
    expect(updateChatAssistantConfig).toHaveBeenNthCalledWith(2, "a", 4, { reasoningEffort: "high" });
    // A revision conflict is read again and retried once.
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("b", 5, { backend: "provider", profileId: "router", model: "pro", reasoningEffort: "high" });
    expect(bulkRuntimeTally(outcomes)).toEqual({ switched: 1, queued: 1, failed: 1 });
    expect(outcomes.find((outcome) => outcome.sessionId === "c")?.error).toBe("this provider model is not verified for command tools");

    const undo = undoPlans(items, outcomes);
    expect(undo.map((plan) => [plan.item.sessionId, plan.to, plan.effort])).toEqual([
      ["a", { backend: "harness", profileId: "claude", model: "opus" }, { field: "harnessReasoningEffort", value: "high" }],
      ["b", { backend: "provider", profileId: "router", model: "flash" }, { field: "reasoningEffort", value: "low" }],
    ]);
  });

  it("names the current runtime again to withdraw a switch still pending (Undo)", async () => {
    const getChatSession = vi.fn(async () => ({ id: "b", revision: 6, backend: "provider", providerId: "router", model: "flash", pendingRuntimeSwitch: { status: "waiting_for_idle" } }));
    const updateChatAssistantConfig = vi.fn(async () => ({ sessionId: "b", revision: 7, settings: {}, session: {} }));
    const api = { getChatSession, updateChatAssistantConfig } as unknown as ApiClient;
    const back = { item: item("b"), from: { backend: "provider" as const, profileId: "router", model: "flash" }, to: { backend: "provider" as const, profileId: "router", model: "flash" }, when: "now" as const };
    await applyBulkRuntime(api, [back]);
    expect(updateChatAssistantConfig).toHaveBeenCalledWith("b", 6, { backend: "provider", profileId: "router", model: "flash" });
  });

  it("stops starting new chats once asked to stop", async () => {
    let stop = false;
    const getChatSession = vi.fn(async (id: string) => ({ id, revision: 1, backend: "provider", providerId: "router", model: "flash" }));
    const updateChatAssistantConfig = vi.fn(async (id: string) => { stop = true; return { sessionId: id, revision: 2, settings: {}, session: {} }; });
    const api = { getChatSession, updateChatAssistantConfig } as unknown as ApiClient;
    const plans = planBulkRuntime([item("a"), item("b"), item("c")], { backend: "provider", profileId: "router", model: "pro" }, catalog);
    const outcomes = await applyBulkRuntime(api, plans, undefined, () => stop, 1);
    expect(outcomes.map((outcome) => outcome.sessionId)).toEqual(["a"]);
  });
});

describe("runtimeCatalogNotice", () => {
  const none = { providers: [], harnesses: [] };
  it("tells loading and failed reads apart from a Core with nothing set up", () => {
    expect(runtimeCatalogNotice(none, { providers: "failed", harnesses: "ready" })?.kind).toBe("failed");
    expect(runtimeCatalogNotice(none, { providers: "loading", harnesses: "empty" })?.kind).toBe("loading");
    expect(runtimeCatalogNotice(none, { providers: "empty", harnesses: "empty" })?.message).toMatch(/set up yet/);
    expect(runtimeCatalogNotice({ providers: [{} as ProviderHealth], harnesses: [] }, { providers: "ready", harnesses: "failed" })).toBeUndefined();
  });
});
