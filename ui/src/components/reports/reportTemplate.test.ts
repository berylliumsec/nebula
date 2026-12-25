import { describe, expect, it } from "vitest";
import type { ReportTemplateSpec } from "../../api/types";
import { assembleReport, butlerReportRequest, fieldOptions, groupedOptions, parseTemplateFile, reportReadiness } from "./reportTemplate";

// A made-up program; Nebula ships no real program's form.
const spec: ReportTemplateSpec = {
  format: "nebula-report-template/v1",
  name: "Example Bounty",
  version: "1",
  description: "",
  source: {},
  limitEnforcement: "sign_off",
  fields: [
    { key: "surface", label: "Surface", kind: "radio", required: true, options: [{ value: "app", label: "Application" }, { value: "web", label: "Web" }], locked: false, help: "", multiple: false, assembledFromSections: false },
    { key: "area", label: "Area", kind: "select", required: true, options: [], optionsBy: { field: "surface", map: { app: [{ value: "a1", label: "Parser" }], web: [{ value: "w2", label: "Session", group: "Auth" }, { value: "w1", label: "Misc" }, { value: "w3", label: "Login", group: "Auth" }] } }, locked: false, help: "", multiple: false, assembledFromSections: false },
    { key: "headline", label: "Headline", kind: "text", required: true, minLength: 6, maxLength: 40, options: [], locked: false, help: "", multiple: false, assembledFromSections: false },
    { key: "signature", label: "Signature", kind: "text", required: false, options: [], default: "Example Team", locked: true, help: "", multiple: false, assembledFromSections: false },
    { key: "body", label: "Body", kind: "textarea", required: true, minLength: 20, maxLength: 60, options: [], locked: false, help: "", multiple: false, assembledFromSections: true },
  ],
  sections: [
    { key: "summary", heading: "Summary", guidance: "", required: true, scaffold: "", targetField: "body" },
    { key: "steps", heading: "Steps", guidance: "", required: false, scaffold: "", targetField: "body" },
  ],
  assembly: { body: { sections: ["summary", "steps"], headingStyle: "markdown", separator: "\n\n" } },
};

describe("report templates", () => {
  it("offers the dependent options of the chosen parent value, grouped", () => {
    expect(fieldOptions(spec, spec.fields[1], {})).toEqual([]);
    const web = fieldOptions(spec, spec.fields[1], { surface: "web" });
    expect(groupedOptions(web).map((group) => [group.group, group.options.map((option) => option.value)]))
      .toEqual([[undefined, ["w1"]], ["Auth", ["w2", "w3"]]]);
  });

  it("assembles sections and checks the same limits Core checks", () => {
    const sections = [
      { key: "summary", heading: "Summary", body: "  A bug.  " },
      { key: "steps", heading: "Steps", body: "" },
    ];
    expect(assembleReport(spec, sections)).toEqual({ body: "# Summary\n\nA bug." });
    const items = reportReadiness(spec, { surface: "app", area: "w2", headline: "Short" }, sections);
    const failing = items.filter((item) => !item.ok).map((item) => item.key);
    expect(failing).toEqual(["area", "headline", "body"]);
    const ready = reportReadiness(spec, { surface: "web", area: "w2", headline: "Session fixation" }, [
      { key: "summary", heading: "Summary", body: "Session fixation on login." },
      { key: "steps", heading: "Steps", body: "" },
    ]);
    expect(ready.every((item) => item.ok)).toBe(true);
  });

  it("checks an imported file is a template before sending it to Core", () => {
    expect(parseTemplateFile("{")).toEqual({ ok: false, error: "This file is not valid JSON." });
    expect(parseTemplateFile(JSON.stringify({ format: "other", name: "x" })).ok).toBe(false);
    const parsed = parseTemplateFile(JSON.stringify({ format: "nebula-report-template/v1", name: "Example", fields: [{}], sections: [] }));
    expect(parsed).toMatchObject({ ok: true, name: "Example", fieldCount: 1, sectionCount: 0 });
  });

  it("asks Butler for a proposed edit of the selected text", () => {
    const content = butlerReportRequest({ id: "r1", title: "Bypass", revision: 4, goalSessionIds: ["c1"] },
      { sectionKey: "steps", heading: "Steps", selection: "2. Submit", selectionContext: { before: "1. Open\n", after: "\n3. Wait" } }, "  add the exact build  ");
    expect(content).toContain("report r1, revision 4");
    expect(content).toContain("nebula.reports.goal_context");
    expect(content).toContain("section_key steps");
    expect(content).toContain('"""\n2. Submit\n"""');
    expect(content).toContain('before the selection:\n"""\n1. Open\n\n"""');
    expect(content).toContain('after the selection:\n"""\n\n3. Wait\n"""');
    expect(content).toContain("original must match only one place");
    expect(content).toContain("add the exact build");
    expect(content).toContain("nebula.reports.propose_edit");
  });
});
