import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Independent reviewer discovery", () => {
  it("names the per-stage reviewer setting and its no-restart fallback", () => {
    const entry = settingCatalogEntry("settings.butler-reviewer-models");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["independent review", "work stage", "usage limit", "no restart", "nebula_butler_review"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-reviewer-models-settings");
    expect(entry.scope).toBe("Workspace");
  });

  it("opens from an explicit request", () => {
    expect(settingToOpen("Open the independent reviewer settings")?.id).toBe("settings.butler-reviewer-models");
    expect(settingToOpen("take me to the reviewers by stage")?.id).toBe("settings.butler-reviewer-models");
  });
});
