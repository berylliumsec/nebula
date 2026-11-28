import { expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";

it("discovers the timestamp time zone under Appearance", () => {
  const entry = settingCatalogEntry("settings.appearance");
  expect(entry.target).toBe("appearance-settings");
  const text = settingCatalogText(entry).toLowerCase();
  for (const phrase of ["time zone", "timezone", "timestamp", "eastern", "utc"]) expect(text).toContain(phrase);
});
