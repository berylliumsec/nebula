import { useCallback, useEffect, useRef, useState } from "react";
import { Bookmark, FileUp, LoaderCircle, Trash2 } from "lucide-react";
import { readWhenProjectReady } from "../../api/projectRuntime";
import type { ReportLimitEnforcement, ReportTemplate } from "../../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../../diagnostics";
import { useConfirmation } from "../DialogSystem";
import { useWorkspace } from "../../state/WorkspaceContext";
import { LIMIT_ENFORCEMENT_HELP, LIMIT_ENFORCEMENT_LABELS, parseTemplateFile } from "./reportTemplate";

/**
 * A project's report templates. Operators import a template file
 * (nebula-report-template/v1); reports copy the template when created, so
 * changing or removing one never rewrites existing reports.
 */
export function ReportTemplateSettings() {
  const { engagement } = useWorkspace();
  // Each project gets its own list, so a late answer or status never lands under another project.
  return <ProjectReportTemplates key={engagement?.id} />;
}

function ProjectReportTemplates() {
  const { api, engagement } = useWorkspace();
  const confirm = useConfirmation();
  const projectId = engagement?.id;
  const [templates, setTemplates] = useState<ReportTemplate[]>();
  const [busy, setBusy] = useState<string>();
  const [error, setError] = useState<string>();
  const [status, setStatus] = useState<string>();
  const [open, setOpen] = useState<string>();
  const fileRef = useRef<HTMLInputElement | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    if (!api || !projectId) return;
    try {
      // An idle project's worker is still starting: keep saying "Loading" until it answers.
      const listed = await readWhenProjectReady(api.projectRuntime, () => api.listReportTemplates(projectId), signal);
      if (!signal?.aborted) setTemplates(listed);
    } catch (caught) {
      // diagnostic-expected: the section closed or changed project while it waited.
      if (signal?.aborted) return;
      void logCaughtDiagnostic("interface.report_templates.list_failed", "Report templates could not be listed.", caught, "report_templates");
      setError(caught instanceof Error ? caught.message : "Could not load report templates.");
    }
  }, [api, projectId]);

  useEffect(() => {
    const controller = new AbortController();
    setTemplates(undefined);
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const importFile = async (file: File) => {
    if (!api || !projectId) return;
    setError(undefined);
    setStatus(undefined);
    if (file.size > 4 * 1024 * 1024) {
      setError("Template files are at most 4 MB.");
      return;
    }
    const parsed = parseTemplateFile(await file.text());
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    setBusy("import");
    try {
      // The first template becomes the default; an unread list may already hold one.
      const existing = templates ?? await readWhenProjectReady(api.projectRuntime, () => api.listReportTemplates(projectId));
      const saved = await api.createReportTemplate(projectId, parsed.spec, !existing.length);
      await load();
      setOpen(saved.id);
      setStatus(`Imported ${saved.spec.name}: ${saved.spec.fields.length} fields, ${saved.spec.sections.length} sections.`);
    } catch (caught) {
      void logCaughtDiagnostic("interface.report_templates.import_failed", "A report template could not be imported.", caught, "report_templates");
      setError(caught instanceof Error ? caught.message : "Core did not accept this template.");
    } finally {
      setBusy(undefined);
    }
  };

  const setEnforcement = async (template: ReportTemplate, value: ReportLimitEnforcement) => {
    if (!api) return;
    setBusy(template.id);
    setError(undefined);
    try {
      await api.updateReportTemplate(template.id, template.revision, { spec: { ...template.rawSpec, limit_enforcement: value } });
      await load();
      setStatus(`${template.spec.name}: limits are now ${LIMIT_ENFORCEMENT_LABELS[value].toLowerCase()}.`);
    } catch (caught) {
      void logCaughtDiagnostic("interface.report_templates.enforcement_failed", "A report template's limit setting could not be changed.", caught, "report_templates");
      setError(caught instanceof Error ? caught.message : "Could not change how limits apply.");
      await load();
    } finally {
      setBusy(undefined);
    }
  };

  const makeDefault = async (template: ReportTemplate) => {
    if (!api) return;
    setBusy(template.id);
    setError(undefined);
    try {
      // Core takes the mark from the previous default in the same save.
      await api.updateReportTemplate(template.id, template.revision, { isDefault: true });
      await load();
    } catch (caught) {
      void logCaughtDiagnostic("interface.report_templates.default_failed", "The default report template could not be changed.", caught, "report_templates");
      setError(caught instanceof Error ? caught.message : "Could not change the default template.");
      await load();
    } finally {
      setBusy(undefined);
    }
  };

  const remove = async (template: ReportTemplate) => {
    if (!api) return;
    const approved = await confirm({
      title: `Remove ${template.spec.name}?`,
      message: "New reports can no longer use it. Reports already made from it keep their own copy and are unchanged.",
      confirmLabel: "Remove template",
      tone: "danger",
    });
    if (!approved) return;
    setBusy(template.id);
    setError(undefined);
    try {
      await api.deleteReportTemplate(template.id, template.revision);
      await load();
    } catch (caught) {
      void logCaughtDiagnostic("interface.report_templates.delete_failed", "A report template could not be removed.", caught, "report_templates");
      setError(caught instanceof Error ? caught.message : "Could not remove the template.");
    } finally {
      setBusy(undefined);
    }
  };

  return <section className="settings-section" id="report-template-settings" aria-labelledby="report-template-settings-title">
    <div className="section-heading">
      <div><h2 id="report-template-settings-title">Report templates</h2><p>Formats this project's reports follow: form fields, choices and prose sections with their limits.</p></div>
      <button className="button secondary" type="button" disabled={!api || !projectId || busy === "import"} onClick={() => fileRef.current?.click()}>
        {busy === "import" ? <LoaderCircle className="spin" size={15} /> : <FileUp size={15} />} Import template
      </button>
      <input ref={fileRef} type="file" accept="application/json,.json" hidden aria-label="Template file" onChange={(event) => {
        const file = event.target.files?.[0];
        event.target.value = "";
        if (file) void importFile(file);
      }} />
    </div>
    {!projectId && <p className="provider-dialog-note">Select a project to manage its report templates.</p>}
    {error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}
    {status && <p className="provider-dialog-note" role="status">{status}</p>}
    {projectId && !templates && !error && <p className="provider-dialog-note" role="status">Loading templates…</p>}
    {templates && !templates.length && <p className="provider-dialog-note">No templates yet. Import a nebula-report-template/v1 JSON file; reports without one use the findings format.</p>}
    {templates?.map((template) => <details key={template.id} className="report-template-row" open={open === template.id} onToggle={(event) => setOpen((event.target as HTMLDetailsElement).open ? template.id : open === template.id ? undefined : open)}>
      <summary>
        <span><strong>{template.spec.name}</strong><small>v{template.spec.version} · {template.spec.fields.length} fields · {template.spec.sections.length} sections{template.isDefault ? " · default" : ""}</small></span>
        <button className="icon-button subtle" type="button" aria-label={template.isDefault ? `${template.spec.name} is the default` : `Make ${template.spec.name} the default`} title={template.isDefault ? "Default for new reports" : "Make default"} aria-pressed={template.isDefault} disabled={busy !== undefined || template.isDefault} onClick={(event) => { event.preventDefault(); void makeDefault(template); }}><Bookmark size={15} /></button>
        <button className="icon-button subtle" type="button" aria-label={`Remove ${template.spec.name}`} title="Remove" disabled={busy !== undefined} onClick={(event) => { event.preventDefault(); void remove(template); }}><Trash2 size={15} /></button>
      </summary>
      {template.spec.description && <p>{template.spec.description}</p>}
      <label className="report-template-enforcement">
        <span>Enforce limits</span>
        <select value={template.spec.limitEnforcement} disabled={busy !== undefined} onChange={(event) => void setEnforcement(template, event.target.value as ReportLimitEnforcement)}>
          {(Object.keys(LIMIT_ENFORCEMENT_LABELS) as ReportLimitEnforcement[]).map((value) => <option key={value} value={value}>{LIMIT_ENFORCEMENT_LABELS[value]}</option>)}
        </select>
        <small>{LIMIT_ENFORCEMENT_HELP[template.spec.limitEnforcement]} New reports follow this; a report can choose its own.</small>
      </label>
      <h4>Fields</h4>
      <ul>{template.spec.fields.map((field) => {
        const optionCount = field.optionsBy ? Object.values(field.optionsBy.map).reduce((total, options) => total + options.length, 0) : field.options.length;
        const limits = field.maxLength ? ` · ${field.minLength ?? 0}–${field.maxLength.toLocaleString()} chars` : "";
        return <li key={field.key}><strong>{field.label}</strong><small>{field.kind}{field.required ? " · required" : ""}{field.locked ? " · fixed" : ""}{optionCount ? ` · ${optionCount} options${field.optionsBy ? ` by ${field.optionsBy.field}` : ""}` : ""}{limits}{field.assembledFromSections ? " · assembled from sections" : ""}</small></li>;
      })}</ul>
      <h4>Sections</h4>
      <ol>{template.spec.sections.map((section) => <li key={section.key}><strong>{section.heading}</strong>{section.required && <small> · required</small>}{section.guidance && <small> · {section.guidance}</small>}</li>)}</ol>
    </details>)}
  </section>;
}
