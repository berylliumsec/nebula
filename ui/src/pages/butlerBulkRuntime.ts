import type { ApiClient } from "../api/client";
import type { ButlerBoardItem } from "../api/butlerBoard";
import { REASONING_EFFORTS, type ChatSessionSummary, type HarnessProfile, type ProviderHealth, type ReasoningEffort } from "../api/types";

/**
 * Bulk runtime switching on the Butler board: plan what each selected goal
 * chat moves to, then apply it one chat at a time through the same Assistant
 * settings write the chat itself uses. Core validates every switch and keeps
 * a busy chat's switch pending until its turn ends.
 */

export type RuntimeKind = "provider" | "harness";

export interface RuntimeCatalog {
  providers: ProviderHealth[];
  harnesses: HarnessProfile[];
}

/** Where the chats' subagents run: off, on the chat's own provider model, or on a chosen runtime. */
export type SubagentTarget =
  | { mode: "off" }
  | { mode: "same" }
  | { mode: RuntimeKind; profileId: string; model: string };

/** What the operator chose. A field left undefined keeps each chat's own value. */
export interface BulkRuntimeTarget {
  backend?: RuntimeKind;
  profileId?: string;
  model?: string;
  effort?: string;
  subagents?: SubagentTarget;
  /** Every new subagent's effort; null lets the delegating model choose. */
  subagentEffort?: ReasoningEffort | null;
}

/** The subagent fields of one Assistant settings write. */
export interface SubagentPatch {
  allowSubagents?: boolean;
  subagentProviderId?: string | null;
  subagentHarnessProfileId?: string | null;
  subagentModel?: string | null;
  subagentReasoningEffort?: ReasoningEffort | null;
}

export interface ChatRuntime {
  backend: RuntimeKind;
  profileId?: string;
  model?: string;
}

export type EffortField = "reasoningEffort" | "harnessReasoningEffort";

export interface BulkRuntimePlan {
  item: ButlerBoardItem;
  from: ChatRuntime;
  /** Set when the runtime itself changes. */
  to?: ChatRuntime;
  effort?: { field: EffortField; value: string | null };
  subagents?: SubagentPatch;
  /** When the switch takes effect: now, or after the chat's current turn. */
  when: "now" | "after_turn";
  /** Why this chat is not switched. */
  skip?: string;
}

export interface BulkRuntimeOutcome {
  sessionId: string;
  /** The chat's runtime and effort before the switch, for Undo. */
  previous?: { runtime: ChatRuntime; effort?: { field: EffortField; value: string | null }; subagents?: SubagentPatch };
  /** Core saved the switch and applies it after the current turn. */
  queued?: boolean;
  error?: string;
}

export function enabledProviders(catalog: RuntimeCatalog): ProviderHealth[] {
  return catalog.providers.filter((provider) => provider.enabled && !provider.hold && provider.models.length > 0);
}

export function enabledHarnesses(catalog: RuntimeCatalog): HarnessProfile[] {
  return catalog.harnesses.filter((harness) => harness.enabled && !harness.hold && harness.models.length > 0);
}

export type RuntimeListState = "loading" | "ready" | "empty" | "failed";

/**
 * Why the runtime choices are unavailable, if they are. Empty lists alone do
 * not mean nothing is set up: the workspace may still be loading them, or the
 * read may have failed.
 */
export function runtimeCatalogNotice(catalog: RuntimeCatalog, status: { providers: RuntimeListState; harnesses: RuntimeListState }):
  { kind: "loading" | "failed" | "empty"; message: string } | undefined {
  if (catalog.providers.length || catalog.harnesses.length) return undefined;
  if (status.providers === "failed" || status.harnesses === "failed") return { kind: "failed", message: "Couldn't load providers and harnesses." };
  if (status.providers === "loading" || status.harnesses === "loading") return { kind: "loading", message: "Loading providers and harnesses…" };
  return { kind: "empty", message: "No provider or harness is set up yet. Add one in Settings." };
}

export function chatRuntime(item: Pick<ButlerBoardItem, "backend" | "providerProfileId" | "harnessProfileId" | "model">): ChatRuntime {
  return {
    backend: item.backend,
    profileId: item.backend === "harness" ? item.harnessProfileId : item.providerProfileId,
    model: item.model,
  };
}

export function profileName(catalog: RuntimeCatalog, backend: RuntimeKind, profileId?: string): string {
  if (!profileId) return backend === "harness" ? "Harness" : "Provider";
  const profile = backend === "harness"
    ? catalog.harnesses.find((item) => item.id === profileId)
    : catalog.providers.find((item) => item.id === profileId);
  return profile?.name ?? profileId;
}

export function runtimeLabel(catalog: RuntimeCatalog, runtime: ChatRuntime, effort?: string | null): string {
  return [profileName(catalog, runtime.backend, runtime.profileId), runtime.model, effort || undefined].filter(Boolean).join(" · ");
}

/** Effort levels the target offers; for a mixed target, the levels every runtime understands. */
export function effortOptions(catalog: RuntimeCatalog, target: BulkRuntimeTarget): string[] {
  if (target.backend === "harness") {
    const harness = catalog.harnesses.find((item) => item.id === target.profileId);
    return harness?.modelOptions?.find((item) => item.model === target.model)?.reasoningEfforts.map((item) => item.id) ?? [];
  }
  if (target.backend === "provider") return REASONING_EFFORTS.filter((item) => item !== "minimal");
  return ["low", "medium", "high"];
}

function effortFor(catalog: RuntimeCatalog, runtime: ChatRuntime, effort: string): { field: EffortField; value: string } | undefined {
  if (runtime.backend === "provider") {
    return (REASONING_EFFORTS as string[]).includes(effort) ? { field: "reasoningEffort", value: effort } : undefined;
  }
  const harness = catalog.harnesses.find((item) => item.id === runtime.profileId);
  const options = harness?.modelOptions?.find((item) => item.model === runtime.model)?.reasoningEfforts ?? [];
  return options.some((item) => item.id === effort) ? { field: "harnessReasoningEffort", value: effort } : undefined;
}

function sameRuntime(a: ChatRuntime, b: ChatRuntime): boolean {
  return a.backend === b.backend && a.profileId === b.profileId && a.model === b.model;
}

/** The subagent fields to write for a chat on this runtime, or why they cannot apply. */
function subagentPatch(target: BulkRuntimeTarget, runtime: ChatRuntime): SubagentPatch | string | undefined {
  const patch: SubagentPatch = {};
  const choice = target.subagents;
  if (choice?.mode === "off") patch.allowSubagents = false;
  else if (choice?.mode === "same") {
    // A harness cannot hand work to "its own model"; Core needs a named runtime.
    if (runtime.backend === "harness") return "A harness chat's subagents need their own runtime";
    Object.assign(patch, { allowSubagents: true, subagentProviderId: null, subagentHarnessProfileId: null, subagentModel: null });
  } else if (choice) {
    Object.assign(patch, {
      allowSubagents: true,
      ...(choice.mode === "harness" ? { subagentHarnessProfileId: choice.profileId } : { subagentProviderId: choice.profileId }),
      subagentModel: choice.model,
    });
  }
  // A harness subagent runs at its own harness's effort.
  if (target.subagentEffort !== undefined && choice?.mode !== "off" && choice?.mode !== "harness") patch.subagentReasoningEffort = target.subagentEffort;
  return Object.keys(patch).length ? patch : undefined;
}

/** The chat's saved subagent settings, for Undo. */
function previousSubagents(session: ChatSessionSummary): SubagentPatch {
  const config = session.assistantConfig;
  if (config) {
    return {
      allowSubagents: config.allowSubagents,
      subagentProviderId: config.subagentProviderId ?? null,
      subagentHarnessProfileId: config.subagentHarnessProfileId ?? null,
      subagentModel: config.subagentModel ?? null,
      subagentReasoningEffort: config.subagentReasoningEffort ?? null,
    };
  }
  return {
    allowSubagents: session.allowSubagents === true,
    subagentProviderId: session.subagentProviderId ?? null,
    subagentHarnessProfileId: session.subagentHarnessId ?? null,
    subagentModel: session.subagentModel ?? null,
    subagentReasoningEffort: session.subagentReasoningEffort ?? null,
  };
}

/** "Subagents off", "Subagents · OpenRouter · flash · high effort". */
export function subagentLabel(catalog: RuntimeCatalog, patch: SubagentPatch): string {
  if (patch.allowSubagents === false) return "Subagents off";
  const effort = patch.subagentReasoningEffort === undefined ? undefined
    : patch.subagentReasoningEffort === null ? "model picks effort" : `${patch.subagentReasoningEffort} effort`;
  let runtime: string | undefined;
  if (patch.allowSubagents) {
    runtime = patch.subagentHarnessProfileId
      ? `${profileName(catalog, "harness", patch.subagentHarnessProfileId)} · ${patch.subagentModel ?? ""}`
      : patch.subagentProviderId
        ? `${profileName(catalog, "provider", patch.subagentProviderId)} · ${patch.subagentModel ?? ""}`
        : "chat's model";
  }
  return [runtime ? `Subagents on ${runtime}` : "Subagents", effort].filter(Boolean).join(" · ");
}

/** Plan one row per selected chat: old → new, when it applies, or why it is skipped. */
export function planBulkRuntime(items: ReadonlyArray<ButlerBoardItem>, target: BulkRuntimeTarget, catalog: RuntimeCatalog): BulkRuntimePlan[] {
  const wanted: ChatRuntime | undefined = target.backend && target.profileId && target.model
    ? { backend: target.backend, profileId: target.profileId, model: target.model }
    : undefined;
  return items.map((item) => {
    const from = chatRuntime(item);
    const to = wanted && !sameRuntime(from, wanted) ? wanted : undefined;
    const runtime = to ?? from;
    // Core applies a same-provider change at once; any other switch waits for the turn.
    const sameProvider = Boolean(to) && from.backend === "provider" && to!.backend === "provider" && from.profileId === to!.profileId;
    // The board also names a failed last turn, which is no longer running.
    const when = item.turnId && item.state !== "failed" && to && !sameProvider ? "after_turn" : "now";
    let effort: BulkRuntimePlan["effort"];
    let unavailable: string | undefined;
    if (target.effort) {
      effort = effortFor(catalog, runtime, target.effort);
      if (!effort) unavailable = `${runtime.model ?? "This model"} has no ${target.effort} effort`;
    }
    const subagents = subagentPatch(target, runtime);
    const subagentChange = typeof subagents === "string" ? undefined : subagents;
    if (typeof subagents === "string") unavailable ??= subagents;
    if (!to && !effort && !subagentChange) {
      return { item, from, when, skip: unavailable ?? (wanted ? "Already on this runtime" : "Nothing to change") };
    }
    return { item, from, to, effort, subagents: subagentChange, when };
  });
}

function caughtMessage(caught: unknown, fallback: string): string {
  return caught instanceof Error && caught.message ? caught.message : fallback;
}

function isRevisionConflict(caught: unknown): boolean {
  return (caught as { status?: unknown })?.status === 409;
}

function previousEffort(session: ChatSessionSummary, field: EffortField): string | null {
  const config = session.assistantConfig;
  const value = field === "reasoningEffort" ? config?.reasoningEffort ?? session.reasoningEffort : config?.harnessReasoningEffort;
  return value ?? null;
}

async function applyOne(api: ApiClient, plan: BulkRuntimePlan): Promise<BulkRuntimeOutcome> {
  const sessionId = plan.item.sessionId;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const session = await api.getChatSession(sessionId);
      const from: ChatRuntime = {
        backend: session.backend,
        profileId: session.backend === "harness" ? session.harnessProfileId : session.providerId,
        model: session.model,
      };
      // Undo restores the effort of the runtime the chat had.
      const field: EffortField = from.backend === "harness" ? "harnessReasoningEffort" : "reasoningEffort";
      const previous: BulkRuntimeOutcome["previous"] = {
        runtime: from,
        effort: { field, value: previousEffort(session, field) },
        ...(plan.subagents ? { subagents: previousSubagents(session) } : {}),
      };
      // Naming the current runtime again also cancels a switch still pending on it (Undo).
      const to = plan.to && (!sameRuntime(from, plan.to) || session.pendingRuntimeSwitch) ? plan.to : undefined;
      // Core clears provider effort when a harness chat moves to a provider,
      // so the effort follows in a second write once the switch has applied.
      const effortAfter = Boolean(to && from.backend === "harness" && to.backend === "provider" && plan.effort);
      const patch: Record<string, unknown> = {};
      if (to) Object.assign(patch, { backend: to.backend, profileId: to.profileId, model: to.model });
      if (plan.effort && !effortAfter) patch[plan.effort.field] = plan.effort.value;
      if (plan.subagents) Object.assign(patch, plan.subagents);
      if (!Object.keys(patch).length && !effortAfter) return { sessionId, previous };
      const result = await api.updateChatAssistantConfig(sessionId, session.revision, patch);
      const queued = Boolean(result.session?.pendingRuntimeSwitch);
      if (effortAfter && plan.effort && !queued) {
        await api.updateChatAssistantConfig(sessionId, result.revision, { [plan.effort.field]: plan.effort.value });
      }
      return { sessionId, previous, queued };
    } catch (caught) { // diagnostic-expected: a refused switch returns Core's reason to its card; the board logs the batch's refusals
      if (attempt === 0 && isRevisionConflict(caught)) continue;
      return { sessionId, error: caughtMessage(caught, "Core did not switch the runtime.") };
    }
  }
  return { sessionId, error: "The chat kept changing; open it to switch its runtime." };
}

/** Apply every plan that is not skipped, a few chats at a time, reporting each outcome. */
export async function applyBulkRuntime(
  api: ApiClient,
  plans: ReadonlyArray<BulkRuntimePlan>,
  onProgress?: (done: number, outcome: BulkRuntimeOutcome) => void,
  shouldStop?: () => boolean,
  concurrency = 4,
): Promise<BulkRuntimeOutcome[]> {
  const work = plans.filter((plan) => !plan.skip);
  const outcomes: BulkRuntimeOutcome[] = [];
  let next = 0;
  const worker = async () => {
    while (next < work.length && !shouldStop?.()) {
      const plan = work[next];
      next += 1;
      const outcome = await applyOne(api, plan);
      outcomes.push(outcome);
      onProgress?.(outcomes.length, outcome);
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, work.length) }, worker));
  return outcomes;
}

/** Plans that put each switched chat back on the runtime and effort it had before. */
export function undoPlans(items: ReadonlyArray<ButlerBoardItem>, outcomes: ReadonlyArray<BulkRuntimeOutcome>): BulkRuntimePlan[] {
  const byId = new Map(items.map((item) => [item.sessionId, item]));
  return outcomes.flatMap((outcome) => {
    const item = byId.get(outcome.sessionId);
    if (!item || outcome.error || !outcome.previous) return [];
    return [{ item, from: outcome.previous.runtime, to: outcome.previous.runtime, effort: outcome.previous.effort, subagents: outcome.previous.subagents, when: "now" as const }];
  });
}

/** One line for the bar: "2 switched · 1 after its turn · 1 failed". */
export function bulkRuntimeTally(outcomes: ReadonlyArray<BulkRuntimeOutcome>): { switched: number; queued: number; failed: number } {
  return {
    switched: outcomes.filter((item) => !item.error && !item.queued).length,
    queued: outcomes.filter((item) => !item.error && item.queued).length,
    failed: outcomes.filter((item) => item.error).length,
  };
}
