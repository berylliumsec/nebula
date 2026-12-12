import { describe, expect, it } from "vitest";
import { settingCatalog, settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";
import { assistantDestination, assistantDestinationPath, destinationToOpen } from "./assistantDestinations";

describe("Butler check-ins discovery", () => {
  it("names the cross-project check-ins list in Butler mode", () => {
    const entry = settingCatalogEntry("settings.butler-checkins");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["check-ins", "check results", "goal coverage", "held excluded", "missing assessment", "needs you", "open check chat"]) expect(text).toContain(term);
    for (const term of ["high priority", "prioritized goals", "skipped"]) expect(text).toContain(term);
    expect(settingToOpen("Open Butler check-ins for prioritized goals")?.id).toBe("settings.butler-checkins");
    expect(entry.target).toBe("butler-checkins");
    expect(settingCatalog.filter((item) => item.keywords.includes("check-ins")).map((item) => item.id)).toEqual(["settings.butler-checkins"]);
  });

  it("opens Butler mode's Check-ins section from an explicit request", () => {
    expect(settingToOpen("Open Butler check-ins")?.id).toBe("settings.butler-checkins");
    const destination = destinationToOpen("show me butler check-ins");
    expect(destination?.id).toBe("butler-checkins");
    expect(assistantDestinationPath(assistantDestination("butler-checkins")!)).toBe("/butler?section=checkins");
  });
});
