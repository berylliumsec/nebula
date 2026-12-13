import { describe, expect, it } from "vitest";
import { settingCatalog, settingCatalogEntry, settingCatalogText } from "./settingsCatalog";
import { settingToOpen } from "./components/nebulaAssistantActions";
import { assistantDestination, assistantDestinationPath, destinationToOpen } from "./assistantDestinations";

describe("Report templates and the shared Reports workspace", () => {
  it("names the project's template setting and Butler's template tool", () => {
    const entry = settingCatalogEntry("settings.report-templates");
    const text = settingCatalogText(entry).toLowerCase();
    for (const term of ["report templates", "import report template", "nebula-report-template", "nebula.reports.templates", "enforce limits", "strict"]) expect(text).toContain(term);
    expect(entry.target).toBe("report-template-settings");
    expect(entry.scope).toBe("Project");
    expect(settingCatalog.filter((item) => item.keywords.includes("report templates")).map((item) => item.id)).toEqual(["settings.report-templates"]);
    expect(settingToOpen("open report templates settings")?.id).toBe("settings.report-templates");
    expect(settingToOpen("take me to report format settings")?.id).toBe("settings.report-templates");
  });

  it("opens Reports in Butler mode and explains goals and proposed edits", () => {
    const butler = destinationToOpen("open reports in Butler");
    expect(butler?.id).toBe("butler-reports");
    expect(assistantDestinationPath(butler!)).toBe("/butler?section=reports");
    const reports = assistantDestination("reports")!;
    expect(destinationToOpen("open preview report")?.id).toBe("reports");
    expect(destinationToOpen("open the report preview")?.id).toBe("reports");
    expect(assistantDestinationPath(reports, "p1")).toBe("/projects/p1/reports");
    for (const term of ["Link goals", "Ask Butler to change", "nebula.reports.goal_context", "nebula.reports.propose_edit", "Accept", "Readiness", "Preview", "saved revision"]) {
      expect((reports as { guide?: string }).guide ?? "").toContain(term);
    }
  });
});
