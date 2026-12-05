import { describe, expect, it } from "vitest";
import { settingNavigationCandidates } from "./components/nebulaAssistantActions";

describe("runtime hold discovery", () => {
  it("routes hold requests to the provider and harness settings", () => {
    expect(settingNavigationCandidates("Where do I put a hold on a model provider?")[0]?.id).toBe("settings.providers");
    expect(settingNavigationCandidates("Where do I put a hold on an agent harness?")[0]?.id).toBe("settings.harnesses");
  });
});
