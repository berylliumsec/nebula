import { expect, it } from "vitest";
import { settingCatalog, settingOpensInButler } from "./settingsCatalog";

it("finds Butler's own settings when a save there did not take", () => {
  const matches = settingCatalog.filter((entry) => [entry.label, entry.description, ...entry.keywords].join(" ").toLowerCase().includes("settings not saving"));
  expect(matches.map((entry) => entry.id)).toEqual(["settings.butler-effort"]);
  expect(settingOpensInButler(matches[0])).toBe(true);
});
