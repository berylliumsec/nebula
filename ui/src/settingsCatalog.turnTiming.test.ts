import { expect, it } from "vitest";
import { settingCatalogEntry, settingCatalogText } from "./settingsCatalog";

it("discovers chat turn timing and Core performance from diagnostics", () => {
  const entry = settingCatalogEntry("settings.diagnostics");
  const text = settingCatalogText(entry).toLowerCase();
  for (const term of ["turn timing", "time to first token", "slow chat", "slowest operations", "performance"]) expect(text).toContain(term);
  expect(entry.target).toBe("diagnostics-settings");
});
