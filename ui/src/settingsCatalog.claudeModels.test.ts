import { expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";

it("finds Assistant harnesses when a Claude model is missing", () => {
  const text = settingCatalogText(settingCatalogEntry("settings.harnesses")).toLowerCase();
  for (const phrase of ["claude models", "missing model", "refresh models"]) expect(text).toContain(phrase);
});
