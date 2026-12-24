import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Butler side chats and excerpt notes discovery", () => {
  it("finds Butler side chats and how to start one", () => {
    const entry = settingCatalogEntry("settings.butler-side-chats");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["start a side chat", "branch from here", "tools"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-threads");
    expect(settingToOpen("Open Butler side chats")?.id).toBe("settings.butler-side-chats");
  });
  it("finds adding highlighted text to Butler with a note", () => {
    const entry = settingCatalogEntry("settings.butler-excerpt-notes");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["add to butler", "note", "annotate", "folded in one row"]) expect(text).toContain(term);
    expect(settingToOpen("Open add text to Butler with a note")?.id).toBe("settings.butler-excerpt-notes");
  });
});
