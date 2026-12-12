import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Butler bulk runtime discovery", () => {
  it("finds the board's bulk runtime change for harness, provider, model and effort", () => {
    const entry = settingCatalogEntry("settings.butler-bulk-runtime");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["harness", "provider", "model", "effort", "runtime"]) expect(text).toContain(term);
    expect(entry.target).toBe("butler-board");
    expect(settingToOpen("Open Change runtime of several goal chats")?.id).toBe("settings.butler-bulk-runtime");
    for (const term of ["subagent runtime", "subagent effort"]) expect(text).toContain(term);
  });
});
