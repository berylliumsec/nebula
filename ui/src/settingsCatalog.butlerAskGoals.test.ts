import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";
import { destinationToOpen } from "./assistantDestinations";
import destinationData from "../../src/nebula/v3/assistant_destinations.json" with { type: "json" };

describe("asking Butler about several goals", () => {
  it("names the multi-goal question in Butler mode and opens the board", () => {
    const entry = settingCatalogEntry("settings.butler-ask-goals");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["ask butler about this", "several goals", "one thread in each project", "clear all goals"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-board");
    expect(settingToOpen("Open Ask Butler about several goals")?.id).toBe("settings.butler-ask-goals");
  });

  it("explains the tray in Butler mode's destination guide", () => {
    expect(destinationToOpen("show me ask butler about several goals")?.id).toBe("butler-mode");
    expect(destinationData.find((entry) => entry.id === "butler-mode")?.guide).toContain("one thread per project");
  });
});
