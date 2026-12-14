import { describe, expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";

describe("Network scope document import", () => {
  it("routes brief and SOW import requests to Network scope", () => {
    const entry = settingCatalogEntry("settings.network-scope");
    expect(entry.target).toBe("engagement-policy-settings");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["import from document", "bug bounty brief", "statement of work", "rules of engagement"]) expect(text).toContain(term);
    for (const prompt of [
      "where do I import scope from a bug bounty brief?",
      "where do I upload the program brief to fill in targets?",
      "open import from document",
      "where do I review targets from a scope document import?",
      "where can I import targets from a statement of work?",
    ]) expect(settingToOpen(prompt)?.id, prompt).toBe("settings.network-scope");
  });
});
