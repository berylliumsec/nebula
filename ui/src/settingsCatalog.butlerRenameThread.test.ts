import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Butler thread rename discovery", () => {
  it("finds renaming a Butler thread and says Butler names new threads", () => {
    const entry = settingCatalogEntry("settings.butler-rename-thread");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["rename thread", "first message", "keeps your name"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-threads");
    expect(settingToOpen("Open rename Butler thread")?.id).toBe("settings.butler-rename-thread");
  });
});
