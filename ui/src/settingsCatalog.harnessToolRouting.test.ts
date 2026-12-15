import { describe, expect, it } from "vitest";
import { settingNavigationCandidates } from "./components/nebulaAssistantActions";

describe("harness tool routing discovery", () => {
  it("routes tool-routing requests to the harness settings", () => {
    expect(settingNavigationCandidates("Where do I route harness tool calls through Nebula?")[0]?.id).toBe("settings.harnesses");
    expect(settingNavigationCandidates("Where do I turn off a harness's built-in vendor tools?")[0]?.id).toBe("settings.harnesses");
  });
});
