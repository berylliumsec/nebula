import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Goal models discovery", () => {
  it("names the per-stage goal model setting and its BUTLER.md template", () => {
    const entry = settingCatalogEntry("settings.butler-goal-models");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["goal models", "work stage", "fallback", "pin goal", "nebula.goal_models", "check-in"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-goal-models-settings");
    expect(entry.scope).toBe("Workspace");
  });

  it("opens from an explicit request", () => {
    expect(settingToOpen("Open goal models")?.id).toBe("settings.butler-goal-models");
    expect(settingToOpen("take me to the goal models by stage")?.id).toBe("settings.butler-goal-models");
  });
});
