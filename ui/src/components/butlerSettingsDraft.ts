import type { ChatAssistantConfig } from "../api/types";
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
