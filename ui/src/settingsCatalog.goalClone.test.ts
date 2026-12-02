import { describe, expect, it } from "vitest";
import { guideCatalog } from "./guides/catalog";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";

describe("Goal clone discovery", () => {
  it("leads an operator who wants to rerun a goal to Clone goal", () => {
    const text = settingCatalogText(settingCatalogEntry("settings.harnesses")).toLowerCase();
    for (const term of ["clone goal", "copy goal to a new chat", "rerun a goal in a new chat"]) expect(text).toContain(term);
    const guide = guideCatalog.find(item => item.steps.some(step => step.target === "goal-panel"));
    expect(guide?.keywords).toContain("clone");
    expect(guide?.steps.flatMap(step => step.body).join(" ")).toContain("Clone goal copies a goal");
  });
});
