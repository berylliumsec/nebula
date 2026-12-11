import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";
import { destinationToOpen } from "./assistantDestinations";
import destinationData from "../../src/nebula/v3/assistant_destinations.json" with { type: "json" };

describe("asking Butler about several goals", () => {
  it("names the multi-goal question in Butler mode and opens the board", () => {
    const entry = settingCatalogEntry("settings.butler-ask-goals");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["select all active across projects", "ask butler about this", "several goals", "one thread in each project", "combined answer", "clear all goals"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-board");
    expect(settingToOpen("Open Ask Butler about several goals")?.id).toBe("settings.butler-ask-goals");
  });

  it("explains the tray in Butler mode's destination guide", () => {
    expect(destinationToOpen("show me ask butler about selected goals")?.id).toBe("butler-mode");
    const guide = destinationData.find((entry) => entry.id === "butler-mode")?.guide;
    expect(guide).toContain("Select all active across projects");
    expect(guide).toContain("Choose Ask Butler in Selected goal chats");
    expect(guide).toContain("one thread per project");
    expect(guide).toContain("Combined answer with sections for every project");
  });
});

it("opens the Butler Board for goal coordination", () => {
  const entry = settingToOpen("Open Coordinate goal chats");
  expect(entry?.id).toBe("settings.butler-goal-coordination");
  expect(entry?.target).toBe("butler-board");
  expect(destinationToOpen("show me goal coordination")?.id).toBe("butler-mode");
});
