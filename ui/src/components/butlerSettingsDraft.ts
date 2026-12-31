import type { ChatAssistantConfig, PendingRuntimeSwitch } from "../api/types";
import type { HarnessSubagentChoice } from "./chat-subagents";

/**
 * The Butler settings form's editable values apart from the model. Choosing
 * a model only changes this draft; Butler keeps answering with what Core
 * saved until the operator presses Save.
 */
export interface ButlerSettingsDraft {
  effort: string;
  cyber: ChatAssistantConfig["harnessCyberAccessProgram"];
  subagents: boolean;
  subagentLimit?: number;
  harnessSubagent: HarnessSubagentChoice;
}

/** The form values that match ``config``, as Core saved it. */
export function butlerSettingsDraft(config: ChatAssistantConfig | undefined, providerButler: boolean): ButlerSettingsDraft {
  return {
    effort: config?.backend === "provider" ? config.reasoningEffort ?? "" : config?.harnessReasoningEffort ?? "",
    cyber: config?.harnessCyberAccessProgram ?? "automatic",
    // Before Butler's first conversation, mirror Core's default: a provider
    // Butler delegates until the operator saves otherwise.
    subagents: config ? config.allowSubagents : providerButler,
    subagentLimit: config?.maxActiveSubagents ?? undefined,
    harnessSubagent: {
      enabled: Boolean(config?.allowSubagents && (config.subagentProviderId || config.subagentHarnessProfileId)),
      providerId: config?.subagentProviderId ?? "",
      harnessId: config?.subagentHarnessProfileId,
      model: config?.subagentModel ?? "",
      limit: config?.maxActiveSubagents ?? undefined,
      reasoningEffort: config?.subagentReasoningEffort,
    },
  };
}

/**
 * What Core will use next: a model saved while Butler works waits for that
 * work to end, so the settings show it rather than the model still answering.
 */
export function butlerNextConfig(config: ChatAssistantConfig | undefined, pending: PendingRuntimeSwitch | undefined): ChatAssistantConfig | undefined {
  if (!config || pending?.status !== "waiting_for_idle") return config;
  return { ...config, ...pending.settings, backend: pending.backend, profileId: pending.profileId, model: pending.model } as ChatAssistantConfig;
}

/**
 * The fields Save sends. Core keeps every setting a request does not name, so
 * only the operator's changes go: a choice saved elsewhere meanwhile stays.
 * ``runtime`` is set when the model is (re)chosen; its options then go with it.
 */
export function butlerSettingsPatch(saved: ButlerSettingsDraft, current: ButlerSettingsDraft, target: {
  kind: "provider" | "harness";
  cyberAccess: boolean;
  runtime?: { kind: "provider" | "harness"; id: string; model: string };
}): Record<string, unknown> {
  const { runtime } = target;
  const all = Boolean(runtime);
  const patch: Record<string, unknown> = runtime ? { backend: runtime.kind, profileId: runtime.id, model: runtime.model } : {};
  if (target.kind === "provider") {
    if (all || saved.effort !== current.effort) patch.reasoningEffort = current.effort || null;
    if (all || saved.subagents !== current.subagents || (current.subagents && (saved.subagentLimit ?? null) !== (current.subagentLimit ?? null))) {
      patch.allowSubagents = current.subagents;
      patch.maxActiveSubagents = current.subagents ? current.subagentLimit ?? null : null;
    }
    return patch;
  }
  if (all || saved.effort !== current.effort) patch.harnessReasoningEffort = current.effort || null;
  if (target.cyberAccess && (all || saved.cyber !== current.cyber)) patch.harnessCyberAccessProgram = current.cyber;
  const choice = current.harnessSubagent;
  if (all || JSON.stringify(choiceKey(saved.harnessSubagent)) !== JSON.stringify(choiceKey(choice))) {
    // A harness Butler delegates to one provider model or one harness
    // (Butler-mode children); Core clears the runtime that was not chosen.
    Object.assign(patch, choice.enabled
      ? { allowSubagents: true, ...(choice.harnessId ? { subagentHarnessProfileId: choice.harnessId } : { subagentProviderId: choice.providerId }),
        subagentModel: choice.model, maxActiveSubagents: choice.limit ?? null, subagentReasoningEffort: choice.reasoningEffort ?? null }
      : { allowSubagents: false });
  }
  return patch;
}

const choiceKey = (choice: HarnessSubagentChoice) => [
  choice.enabled,
  choice.enabled ? choice.providerId || "" : "",
  choice.enabled ? choice.harnessId || "" : "",
  choice.enabled ? choice.model || "" : "",
  choice.enabled ? choice.limit ?? null : null,
  choice.enabled ? choice.reasoningEffort ?? null : null,
];

/** Whether the form holds a change that Save has not sent to Core. */
export function butlerSettingsUnsaved(saved: ButlerSettingsDraft, current: ButlerSettingsDraft, runtimeChanged: boolean): boolean {
  if (runtimeChanged) return true;
  if (saved.effort !== current.effort || saved.cyber !== current.cyber) return true;
  if (saved.subagents !== current.subagents) return true;
  if (current.subagents && (saved.subagentLimit ?? null) !== (current.subagentLimit ?? null)) return true;
  return JSON.stringify(choiceKey(saved.harnessSubagent)) !== JSON.stringify(choiceKey(current.harnessSubagent));
}

/** What a send says while the settings hold an unsaved change. */
export function butlerUnsavedSettingsMessage(savedModel: string | undefined): string {
  return `Butler settings aren't saved${savedModel ? `, so Butler would still answer with ${savedModel}` : ""}. Save or discard them in Butler settings, then send.`;
}
