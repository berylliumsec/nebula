import { describe, expect, it } from "vitest";
import type { ChatAssistantConfig } from "../api/types";
import { butlerSettingsDraft, butlerSettingsUnsaved } from "./butlerSettingsDraft";

describe("butlerSettingsUnsaved", () => {
  const config = {backend: "harness", profileId: "codex", model: "gpt-6-sol", harnessReasoningEffort: "max",
    harnessCyberAccessProgram: "daybreakBlue", allowSubagents: true, subagentHarnessProfileId: "codex",
    subagentModel: "gpt-6-sol", maxActiveSubagents: 3} as unknown as ChatAssistantConfig;

  it("treats the saved values as saved and any picked change as unsaved", () => {
    const saved = butlerSettingsDraft(config, false);
    expect(butlerSettingsUnsaved(saved, butlerSettingsDraft(config, false), false)).toBe(false);
    expect(butlerSettingsUnsaved(saved, saved, true)).toBe(true);
    expect(butlerSettingsUnsaved(saved, {...saved, effort: "high"}, false)).toBe(true);
    expect(butlerSettingsUnsaved(saved, {...saved, harnessSubagent: {...saved.harnessSubagent, limit: 5}}, false)).toBe(true);
  });
});
