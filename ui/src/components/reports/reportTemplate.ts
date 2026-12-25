import type { ReportSelectionContext } from "../selection/reportSelection";
import type {
  ReportFieldValue,
  ReportLimitEnforcement,
  ReportReadinessItem,
  ReportSectionContent,
  ReportSummary,
  ReportTemplateField,
  ReportTemplateOption,
  ReportTemplateSpec,
} from "../../api/types";

/** Characters as an HTML maxlength counts them (UTF-16 code units), like Core. */
export function browserLength(value: string): number {
  return value.length;
}

export function lockedOrValue(field: ReportTemplateField, values: Record<string, ReportFieldValue>): ReportFieldValue | undefined {
  if (field.locked) return field.default;
  return values[field.key] ?? field.default;
}

/** The choices a select or radio offers, following a dependent field's value. */
export function fieldOptions(spec: ReportTemplateSpec, field: ReportTemplateField, values: Record<string, ReportFieldValue>): ReportTemplateOption[] {
  if (field.optionsBy) {
    const parent = spec.fields.find((item) => item.key === field.optionsBy?.field);
    const parentValue = parent ? lockedOrValue(parent, values) : undefined;
    return typeof parentValue === "string" ? field.optionsBy.map[parentValue] ?? [] : [];
  }
  return field.options;
}

/** Options split into their groups, in first-seen order; ungrouped options come first. */
export function groupedOptions(options: readonly ReportTemplateOption[]): { group?: string; options: ReportTemplateOption[] }[] {
  const groups: { group?: string; options: ReportTemplateOption[] }[] = [];
  for (const option of options) {
    let group = groups.find((item) => item.group === option.group);
    if (!group) {
      group = { group: option.group, options: [] };
      if (option.group) groups.push(group);
      else groups.unshift(group);
    }
    group.options.push(option);
  }
  return groups;
}

/** Each assembled field's text: its sections joined in template order. */
export function assembleReport(spec: ReportTemplateSpec, sections: readonly ReportSectionContent[]): Record<string, string> {
  const bodies = new Map(sections.map((section) => [section.key, section.body.trim()]));
  const headings = new Map(spec.sections.map((section) => [section.key, section.heading]));
  const assembled: Record<string, string> = {};
  for (const [target, plan] of Object.entries(spec.assembly)) {
    const parts: string[] = [];
    for (const key of plan.sections) {
      const body = bodies.get(key) ?? "";
      if (!body) continue;
      const heading = headings.get(key) ?? key;
      parts.push(`${plan.headingStyle === "markdown" ? `# ${heading}` : heading}\n\n${body}`);
    }
    assembled[target] = parts.join(plan.separator);
  }
  return assembled;
}

/** The same checks Core runs before sign-off; drafts may fail them freely. */
export function reportReadiness(spec: ReportTemplateSpec, values: Record<string, ReportFieldValue>, sections: readonly ReportSectionContent[]): ReportReadinessItem[] {
  const items: ReportReadinessItem[] = [];
  const assembled = assembleReport(spec, sections);
  for (const field of spec.fields) {
    const value = field.assembledFromSections || field.key in assembled ? assembled[field.key] ?? "" : lockedOrValue(field, values);
    const { label } = field;
    if (field.kind === "file") {
      const count = Array.isArray(value) ? value.length : 0;
      const ok = count > 0 || !field.required;
      items.push({ key: field.key, target: "field", ok, message: ok ? `${label}: ${count} file(s)` : `${label} is required` });
      continue;
    }
    if (field.kind === "checkbox") {
      const ok = value === true || !field.required;
      items.push({ key: field.key, target: "field", ok, message: ok ? label : `${label} must be checked` });
      continue;
    }
    const text = typeof value === "string" ? value : "";
    if (!text.trim()) {
      items.push({ key: field.key, target: "field", ok: !field.required, message: field.required ? `${label} is required` : `${label} is empty` });
      continue;
    }
    if (field.kind === "select" || field.kind === "radio") {
      const allowed = fieldOptions(spec, field, values);
      if (allowed.length || field.optionsBy) {
        const ok = allowed.some((option) => option.value === text);
        items.push({ key: field.key, target: "field", ok, message: ok ? `${label} is a valid choice` : `${label} is not an allowed choice for this form` });
        continue;
      }
    }
    const length = browserLength(text);
    const low = field.minLength ?? 0;
    const high = field.maxLength;
    const ok = length >= low && (high === undefined || length <= high);
    const bounds = high !== undefined ? `${low}–${high.toLocaleString()}` : `at least ${low}`;
    items.push({ key: field.key, target: "field", ok, message: `${label} ${bounds} characters (${length.toLocaleString()})` });
  }
  const bodies = new Map(sections.map((section) => [section.key, section.body]));
  for (const section of spec.sections) {
    const body = bodies.get(section.key) ?? "";
    if (section.required && !body.trim()) items.push({ key: section.key, target: "section", ok: false, message: `${section.heading} is empty` });
    else if (section.maxLength !== undefined && browserLength(body) > section.maxLength) {
      items.push({ key: section.key, target: "section", ok: false, message: `${section.heading} exceeds ${section.maxLength.toLocaleString()} characters` });
    }
  }
  return items;
}

/** Every template section in order, with the report's saved body where it has one. */
export function orderedSections(report: Pick<ReportSummary, "template" | "sections">): ReportSectionContent[] {
  const spec = report.template;
  if (!spec) return report.sections;
  const saved = new Map(report.sections.map((section) => [section.key, section]));
  return spec.sections.map((section) => saved.get(section.key) ?? { key: section.key, heading: section.heading, body: "" });
}

export type ParsedTemplate = { ok: true; spec: Record<string, unknown>; name: string; fieldCount: number; sectionCount: number } | { ok: false; error: string };

/** A first check of an imported template file; Core validates it fully on save. */
export function parseTemplateFile(text: string): ParsedTemplate {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    // diagnostic-expected: an operator-chosen file that is not JSON is shown inline.
    return { ok: false, error: "This file is not valid JSON." };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return { ok: false, error: "A template file holds one JSON object." };
  const spec = value as Record<string, unknown>;
  if (spec.format !== "nebula-report-template/v1") return { ok: false, error: "Not a Nebula report template (format nebula-report-template/v1)." };
  if (typeof spec.name !== "string" || !spec.name.trim()) return { ok: false, error: "The template needs a name." };
  const fields = Array.isArray(spec.fields) ? spec.fields.length : 0;
  const sections = Array.isArray(spec.sections) ? spec.sections.length : 0;
  if (!fields && !sections) return { ok: false, error: "The template has no fields or sections." };
  return { ok: true, spec, name: spec.name, fieldCount: fields, sectionCount: sections };
}

/**
 * What a report's Butler thread receives when the operator asks for a change:
 * the report and the part to change, the selected text, and the rules for
 * answering with a proposed edit instead of rewriting the report.
 */
export function butlerReportRequest(report: Pick<ReportSummary, "id" | "title" | "revision" | "goalSessionIds">, target: { sectionKey?: string; fieldKey?: string; heading?: string; selection?: string; selectionContext?: ReportSelectionContext }, request: string): string {
  const part = target.sectionKey ? `section "${target.heading ?? target.sectionKey}" (section_key ${target.sectionKey})`
    : target.fieldKey ? `form value "${target.heading ?? target.fieldKey}" (field_key ${target.fieldKey})`
      : "the whole report";
  const goals = report.goalSessionIds.length
    ? `It is linked to ${report.goalSessionIds.length} goal chat(s); read them with nebula.reports.goal_context first.`
    : "It has no linked goal; work from the report and project records you can read.";
  const selection = target.selection ? `\nSelected text:\n"""\n${target.selection}\n"""` : "";
  const place = target.selection && target.selectionContext
    ? `\nText just before the selection:\n"""\n${target.selectionContext.before}\n"""\nText just after the selection:\n"""\n${target.selectionContext.after}\n"""`
    : "";
  return [
    `About the report "${report.title}" (report ${report.id}, revision ${report.revision}). ${goals}`,
    `Change requested for ${part}:${selection}${place}`,
    request.trim(),
    "Answer with nebula.reports.propose_edit for each change (original = the exact text replaced, or empty for the whole part); original must match only one place, so when the text appears more than once in that part, include the text around it in original and repeat it in proposed. Do not edit the report directly. Cite where each fact comes from, keep the template's length limits, and write [Not provided] for facts you cannot find.",
  ].join("\n\n");
}

export const LIMIT_ENFORCEMENT_LABELS: Record<ReportLimitEnforcement, string> = {
  advisory: "Advisory",
  sign_off: "Before sign-off",
  strict: "Strict",
};

export const LIMIT_ENFORCEMENT_HELP: Record<ReportLimitEnforcement, string> = {
  advisory: "Limits are shown; nothing is blocked.",
  sign_off: "Limits must pass before sign-off; drafts may exceed them.",
  strict: "Text can never exceed a maximum; minimums must pass before sign-off.",
};

/** The report's own choice, else its template's. */
export function effectiveEnforcement(report: Pick<ReportSummary, "limitEnforcement" | "template">, draft?: ReportLimitEnforcement | null): ReportLimitEnforcement {
  if (draft) return draft;
  if (draft === undefined && report.limitEnforcement) return report.limitEnforcement;
  return report.template?.limitEnforcement ?? "advisory";
}

/** Text values and sections longer than their maximum. */
export function overMaximum(spec: ReportTemplateSpec, values: Record<string, ReportFieldValue>, sections: readonly ReportSectionContent[]): string[] {
  const problems: string[] = [];
  const assembled = assembleReport(spec, sections);
  for (const field of spec.fields) {
    if (field.maxLength === undefined || (field.kind !== "text" && field.kind !== "textarea")) continue;
    const value = field.assembledFromSections || field.key in assembled ? assembled[field.key] ?? "" : lockedOrValue(field, values);
    if (typeof value === "string" && browserLength(value) > field.maxLength) problems.push(`${field.label} is over ${field.maxLength.toLocaleString()} characters`);
  }
  const bodies = new Map(sections.map((section) => [section.key, section.body]));
  for (const section of spec.sections) {
    if (section.maxLength !== undefined && browserLength(bodies.get(section.key) ?? "") > section.maxLength) problems.push(`${section.heading} is over ${section.maxLength.toLocaleString()} characters`);
  }
  return problems;
}
