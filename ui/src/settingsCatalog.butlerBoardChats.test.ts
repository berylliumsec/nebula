import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Butler board goal chat actions discovery", () => {
  it("finds archive and delete for goal chats on the Butler board", () => {
    const entry = settingCatalogEntry("settings.butler-board-chats");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["archive", "delete", "held", "release"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-board");
    expect(settingToOpen("Open Butler board goal chats")?.id).toBe("settings.butler-board-chats");
  });
});
