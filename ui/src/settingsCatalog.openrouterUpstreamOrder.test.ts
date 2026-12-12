import { describe, expect, it } from "vitest";
import { settingNavigationCandidates } from "./components/nebulaAssistantActions";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";

describe("OpenRouter upstream preference discovery", () => {
  it("routes a preferred upstream order request to Model providers", () => {
    const entry = settingCatalogEntry("settings.providers");
    expect(entry.target).toBe("provider-settings");
    expect(settingCatalogText(entry)).toContain("openrouter_provider_order");
    expect(settingNavigationCandidates("Where do I set the preferred OpenRouter upstream order?")[0]?.id).toBe("settings.providers");
  });
});
