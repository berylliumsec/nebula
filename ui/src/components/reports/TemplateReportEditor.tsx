import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Check, CircleAlert, CheckCircle2, Clipboard, Link2, LoaderCircle, MessageSquareText, Pencil, Plus, Save, Sparkles, X } from "lucide-react";
import type { ChatSessionSummary, ReportFieldValue, ReportLimitEnforcement, ReportProposedEdit, ReportSectionContent, ReportSummary, ReportTemplateField, ReportTemplateSpec } from "../../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../../diagnostics";
import { Link } from "react-router-dom";
import { resourcePath } from "../../resourceRoutes";
import { useWorkspace } from "../../state/WorkspaceContext";
import { REPORT_SELECTION_EVENT, REPORT_SELECTION_KIND, parseReportSelectionId, reportSelectionId, type ReportSelectionRequest } from "../selection/reportSelection";
import { assembleReport, browserLength, effectiveEnforcement, fieldOptions, groupedOptions, LIMIT_ENFORCEMENT_HELP, LIMIT_ENFORCEMENT_LABELS, lockedOrValue, orderedSections, overMaximum, reportReadiness } from "./reportTemplate";
import { useReportButler, type ReportButlerTarget } from "./useReportButler";
import styles from "./TemplateReportEditor.module.css";

interface Draft {
  title: string;
  status: string;
  fieldValues: Record<string, ReportFieldValue>;
  sections: ReportSectionContent[];
  goalSessionIds: string[];
  /** null follows the template's choice. */
  limitEnforcement: ReportLimitEnforcement | null;
}

const draftOf = (report: ReportSummary): Draft => ({
  title: report.title,
  status: report.status,
  fieldValues: report.fieldValues,
  sections: orderedSections(report),
  goalSessionIds: report.goalSessionIds,
  limitEnforcement: report.limitEnforcement ?? null,
});

/** The editable content of a record, to tell an agent's proposal from a change to the content itself. */
const contentKey = (report: ReportSummary): string => JSON.stringify(draftOf(report));

function Meter({ length, min, max }: { length: number; min?: number; max?: number }) {
  const over = max !== undefined && length > max;
  const under = min !== undefined && length > 0 && length < min;
  const ratio = max ? Math.min(1, length / max) : 0;
  return <span className={styles.meter} data-state={over || under ? "bad" : "ok"}>
    {max !== undefined && <span className={styles.meterTrack} aria-hidden="true"><span style={{ width: `${ratio * 100}%` }} /></span>}
    <span>{length.toLocaleString()}{max !== undefined ? ` / ${max.toLocaleString()}` : ""}{under ? ` · min ${min}` : ""}</span>
  </span>;
}

function CopyButton({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return <button className="icon-button subtle" type="button" aria-label={`Copy ${label}`} title={`Copy ${label}`} disabled={!value} onClick={() => {
    void navigator.clipboard?.writeText(value).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }).catch((caught: unknown) => {
      void logCaughtDiagnostic("interface.reports.copy_failed", "A report value could not be copied.", caught, "reports");
    });
  }}>{copied ? <Check size={14} /> : <Clipboard size={14} />}</button>;
}

function FieldControl({ spec, field, values, readOnly, onChange }: {
  spec: ReportTemplateSpec;
  field: ReportTemplateField;
  values: Record<string, ReportFieldValue>;
  readOnly: boolean;
  onChange: (value: ReportFieldValue) => void;
}) {
  const value = lockedOrValue(field, values);
  const disabled = readOnly || field.locked;
  const id = `report-field-${field.key}`;
  if (field.kind === "radio") {
    const options = fieldOptions(spec, field, values);
    return <div className={styles.segmented} role="radiogroup" aria-label={field.label}>
      {options.map((option) => <label key={option.value} className={value === option.value ? styles.segmentActive : undefined}>
        <input type="radio" name={id} value={option.value} checked={value === option.value} disabled={disabled} onChange={() => onChange(option.value)} />
        <span>{option.label}</span>
      </label>)}
    </div>;
  }
  if (field.kind === "select") {
    const options = fieldOptions(spec, field, values);
    const known = typeof value === "string" && options.some((option) => option.value === value);
    return <select id={id} value={typeof value === "string" ? value : ""} disabled={disabled || !options.length} onChange={(event) => onChange(event.target.value)}>
      <option value="">{options.length ? `Choose ${field.label.toLowerCase()}…` : "Choose the field it depends on first"}</option>
      {typeof value === "string" && value && !known && <option value={value}>{value} (not offered for this choice)</option>}
      {groupedOptions(options).map((group) => group.group
        ? <optgroup key={group.group} label={group.group}>{group.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}</optgroup>
        : group.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>))}
    </select>;
  }
  if (field.kind === "checkbox") {
    return <label className={styles.check}><input type="checkbox" checked={value === true} disabled={disabled} onChange={(event) => onChange(event.target.checked)} /><span>{field.help || field.label}</span></label>;
  }
  if (field.kind === "file") {
    const files = Array.isArray(value) ? value : [];
    return <FileList files={files} disabled={disabled} label={field.label} onChange={onChange} />;
  }
  const text = typeof value === "string" ? value : "";
  const input = field.kind === "textarea"
    ? <textarea id={id} rows={3} value={text} readOnly={disabled} onChange={(event) => onChange(event.target.value)} />
    : <input id={id} value={text} readOnly={disabled} onChange={(event) => onChange(event.target.value)} />;
  return <>{input}{!field.locked && <Meter length={browserLength(text)} min={field.minLength} max={field.maxLength} />}</>;
}

function FileList({ files, disabled, label, onChange }: { files: string[]; disabled: boolean; label: string; onChange: (value: string[]) => void }) {
  const [name, setName] = useState("");
  const add = () => {
    const next = name.trim();
    if (!next || files.includes(next)) return;
    onChange([...files, next]);
    setName("");
  };
  return <div className={styles.files}>
    {files.length ? <ul>{files.map((file) => <li key={file}><span>{file}</span>{!disabled && <button className="icon-button subtle" type="button" aria-label={`Remove ${file}`} onClick={() => onChange(files.filter((item) => item !== file))}><X size={13} /></button>}</li>)}</ul> : <small>No files listed.</small>}
    {!disabled && <div className={styles.fileAdd}>
      <input aria-label={`Add ${label}`} value={name} placeholder="File name or evidence path" onChange={(event) => setName(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); add(); } }} />
      <button className="icon-button subtle" type="button" aria-label={`Add to ${label}`} disabled={!name.trim()} onClick={add}><Plus size={14} /></button>
    </div>}
  </div>;
}

function ProposedEditCard({ edit, busy, onResolve }: { edit: ReportProposedEdit; busy: boolean; onResolve: (accept: boolean, proposed?: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(edit.proposed);
  return <article className={styles.proposal} aria-label="Butler's proposed edit">
    <header><Sparkles size={14} /><strong>Butler's proposal</strong>{edit.request && <small title={edit.request}>“{edit.request}”</small>}</header>
    {edit.original ? <del>{edit.original}</del> : <small className={styles.replaceAll}>Replaces the whole {edit.sectionKey ? "section" : "value"}</small>}
    {editing ? <textarea aria-label="Adjust the proposed text" rows={Math.min(14, Math.max(3, text.split("\n").length))} value={text} onChange={(event) => setText(event.target.value)} /> : <ins>{edit.proposed}</ins>}
    {edit.sources.length > 0 && <ul className={styles.sources}>{edit.sources.map((source) => <li key={source}>{source}</li>)}</ul>}
    <footer>
      <button className="button primary" type="button" disabled={busy} onClick={() => onResolve(true, editing ? text : undefined)}><Check size={14} /> Accept</button>
      {!editing && <button className="button secondary" type="button" disabled={busy} onClick={() => setEditing(true)}><Pencil size={14} /> Edit</button>}
      <button className="button quiet" type="button" disabled={busy} onClick={() => onResolve(false)}><X size={14} /> Reject</button>
    </footer>
  </article>;
}

/** The operator's change request for one part of the report, sent to Butler. */
function AskButlerForm({ target, onSubmit, onCancel }: { target: ReportButlerTarget; onSubmit: (request: string) => void; onCancel: () => void }) {
  const [request, setRequest] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (request.trim()) onSubmit(request.trim());
  };
  return <form className={styles.ask} onSubmit={submit}>
    {target.selection && <blockquote>{target.selection.length > 400 ? `${target.selection.slice(0, 399)}…` : target.selection}</blockquote>}
    <label className={styles.askInput}><span className="sr-only">What should Butler change?</span>
      <textarea autoFocus rows={2} maxLength={4000} value={request} placeholder={target.selection ? "e.g. add the exact build and device" : "e.g. draft this from the goal's evidence"} onChange={(event) => setRequest(event.target.value)} onKeyDown={(event) => {
        if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) submit(event);
        if (event.key === "Escape") onCancel();
      }} />
    </label>
    <footer><button className="button quiet" type="button" onClick={onCancel}>Cancel</button><button className="button primary" type="submit" disabled={!request.trim()}><Sparkles size={14} /> Ask Butler</button></footer>
  </form>;
}

export interface TemplateReportEditorProps {
  report: ReportSummary;
  readOnly: boolean;
  onDirtyChange: (dirty: boolean) => void;
  /** Opens the report's Butler thread wherever this workspace is mounted. */
  onOpenThread?: (threadId: string) => void;
  aside: ReactNode;
}

export function TemplateReportEditor({ report, readOnly, onDirtyChange, onOpenThread, aside }: TemplateReportEditorProps) {
  const { api, updateReport, adoptConfirmedReport } = useWorkspace();
  const spec = report.template as ReportTemplateSpec;
  const [draft, setDraft] = useState<Draft>(() => draftOf(report));
  const [dirty, setDirtyState] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [editingSection, setEditingSection] = useState<string>();
  const [askTarget, setAskTarget] = useState<ReportButlerTarget>();
  const [resolving, setResolving] = useState<string>();
  const [chats, setChats] = useState<ChatSessionSummary[]>();
  const [goalPicker, setGoalPicker] = useState(false);
  // The record the draft was built on. Save sends its revision, so a change
  // to the content by someone else is a conflict, never silently overwritten.
  const loaded = useRef({ id: report.id, revision: report.revision, content: contentKey(report) });
  // Counts edits so a save can tell whether anything was typed while it was in flight.
  const editSequence = useRef(0);
  const butler = useReportButler(report);

  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const setDirty = (value: boolean) => {
    setDirtyState(value);
    onDirtyChange(value);
  };

  useEffect(() => {
    if (loaded.current.id === report.id && loaded.current.revision === report.revision) return;
    const sameReport = loaded.current.id === report.id;
    const content = contentKey(report);
    if (sameReport && dirty) {
      // Unsaved typing stays. A newer record that only added proposals (or
      // other non-content changes) becomes the save's base; a content change
      // keeps the old base so the save reports the conflict.
      if (content === loaded.current.content) loaded.current = { id: report.id, revision: report.revision, content };
      return;
    }
    loaded.current = { id: report.id, revision: report.revision, content };
    setDraft(draftOf(report));
    setDirty(false);
    if (!sameReport) {
      setEditingSection(undefined);
      setAskTarget(undefined);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reload only when Core's record changes
  }, [report]);

  useEffect(() => {
    const listener = (event: Event) => {
      const detail = (event as CustomEvent<ReportSelectionRequest>).detail;
      const parsed = detail ? parseReportSelectionId(detail.sourceId) : undefined;
      if (!parsed || parsed.reportId !== report.id || readOnly) return;
      const section = spec.sections.find((item) => item.key === parsed.sectionKey);
      const field = section ? undefined : spec.fields.find((item) => item.key === parsed.sectionKey);
      if (!section && !field) return;
      setAskTarget(section
        ? { sectionKey: section.key, heading: section.heading, selection: detail.text, selectionContext: detail.context }
        : { fieldKey: field?.key, heading: field?.label, selection: detail.text, selectionContext: detail.context });
    };
    globalThis.addEventListener(REPORT_SELECTION_EVENT, listener);
    return () => globalThis.removeEventListener(REPORT_SELECTION_EVENT, listener);
  }, [readOnly, report.id, spec]);

  useEffect(() => {
    if ((!goalPicker && !draft.goalSessionIds.length) || chats || !api) return;
    void api.listChatSessions(report.engagementId).then((page) => setChats(page.items.filter((chat) => !chat.isButlerThread)))
      .catch((caught: unknown) => {
        void logCaughtDiagnostic("interface.reports.goal_chats_failed", "Project chats could not be listed for a report goal.", caught, "reports");
        setError("Could not list this project's chats. Try again when Core reconnects.");
      });
  }, [api, chats, draft.goalSessionIds.length, goalPicker, report.engagementId]);

  const change = (next: Partial<Draft>) => {
    if (readOnly) return;
    editSequence.current += 1;
    setDraft((current) => ({ ...current, ...next }));
    setDirty(true);
  };
  const setFieldValue = (field: ReportTemplateField, value: ReportFieldValue) => {
    const fieldValues = { ...draft.fieldValues, [field.key]: value };
    // A dependent choice that the new parent value no longer offers is cleared.
    for (const dependent of spec.fields) {
      if (dependent.optionsBy?.field !== field.key) continue;
      const current = fieldValues[dependent.key];
      if (typeof current === "string" && !fieldOptions(spec, dependent, fieldValues).some((option) => option.value === current)) delete fieldValues[dependent.key];
    }
    change({ fieldValues });
  };
  const setSectionBody = (key: string, body: string) => change({
    sections: draft.sections.map((section) => section.key === key ? { ...section, body } : section),
  });

  const save = async () => {
    if (readOnly || !draft.title.trim() || strictBlocks.length) return;
    const editsAtSave = editSequence.current;
    setSaving(true);
    setError(undefined);
    try {
      const saved = await updateReport(report.id, {
        expectedRevision: loaded.current.revision,
        title: draft.title.trim(),
        status: draft.status,
        fieldValues: Object.fromEntries(Object.entries(draft.fieldValues).filter(([key]) => !spec.fields.find((field) => field.key === key)?.locked)),
        sections: draft.sections,
        goalSessionIds: draft.goalSessionIds,
        limitEnforcement: draft.limitEnforcement,
      });
      // Another report may be open by now, with its own unsaved edits.
      if (!mounted.current) return;
      loaded.current = { id: saved.id, revision: saved.revision, content: contentKey(saved) };
      // Anything typed while the request was in flight stays and is still unsaved.
      if (editSequence.current === editsAtSave) {
        setDraft(draftOf(saved));
        setDirty(false);
      }
    } catch (caught) {
      void logCaughtDiagnostic("interface.reports.template_save_failed", "A template report could not be saved.", caught, "reports");
      setError(caught instanceof Error ? caught.message : "Could not save the report.");
    } finally {
      setSaving(false);
    }
  };

  const resolve = async (edit: ReportProposedEdit, accept: boolean, proposed?: string) => {
    if (!api || dirty) return;
    setResolving(edit.id);
    setError(undefined);
    try {
      const saved = await api.resolveReportEdit(report.id, edit.id, { accept, expectedRevision: report.revision, proposed });
      adoptConfirmedReport(saved);
    } catch (caught) {
      void logCaughtDiagnostic("interface.reports.resolve_edit_failed", "A proposed report edit could not be resolved.", caught, "reports");
      setError(caught instanceof Error ? caught.message : "Could not apply the proposed edit.");
      try { adoptConfirmedReport(await api.getReport(report.id)); } catch { /* diagnostic-expected: the failure above is already shown. */ }
    } finally {
      setResolving(undefined);
    }
  };

  const askButler = (request: string) => {
    if (!askTarget) return;
    const target = askTarget;
    setAskTarget(undefined);
    void butler.ask(target, request);
  };

  const readiness = useMemo(() => reportReadiness(spec, draft.fieldValues, draft.sections), [draft.fieldValues, draft.sections, spec]);
  const assembled = useMemo(() => assembleReport(spec, draft.sections), [draft.sections, spec]);
  const enforcement = effectiveEnforcement(report, draft.limitEnforcement);
  const strictBlocks = useMemo(() => enforcement === "strict" ? overMaximum(spec, draft.fieldValues, draft.sections) : [], [draft.fieldValues, draft.sections, enforcement, spec]);
  const failing = readiness.filter((item) => !item.ok);
  const edits = (key: { sectionKey?: string; fieldKey?: string }) => report.proposedEdits.filter((edit) =>
    (key.sectionKey !== undefined && edit.sectionKey === key.sectionKey) || (key.fieldKey !== undefined && edit.fieldKey === key.fieldKey));
  const goalTitle = (id: string) => chats?.find((chat) => chat.id === id)?.title ?? `Chat ${id.slice(0, 8)}`;
  const working = butler.state.phase === "working";
  const askOpenFor = (key: { sectionKey?: string; fieldKey?: string }) => askTarget
    && ((key.sectionKey && askTarget.sectionKey === key.sectionKey) || (key.fieldKey && askTarget.fieldKey === key.fieldKey));
  const statusFor = (key: { sectionKey?: string; fieldKey?: string }) => butler.state.phase !== "idle"
    && ((key.sectionKey && butler.state.target.sectionKey === key.sectionKey) || (key.fieldKey && butler.state.target.fieldKey === key.fieldKey))
    ? butler.state : undefined;

  const butlerStatus = (key: { sectionKey?: string; fieldKey?: string }) => {
    const state = statusFor(key);
    if (!state) return null;
    const thread = "threadId" in state && state.threadId && onOpenThread
      ? <button className="button quiet" type="button" onClick={() => onOpenThread(state.threadId as string)}><MessageSquareText size={13} /> Open thread</button> : null;
    if (state.phase === "working") return <div className={styles.butlerStatus} role="status"><LoaderCircle className="spin" size={14} /><span>Butler is reading the goal and drafting a proposal…</span><button className="button quiet" type="button" onClick={butler.cancel}>Stop</button></div>;
    if (state.phase === "failed") return <div className={styles.butlerStatus} data-state="failed" role="alert"><CircleAlert size={14} /><span>{state.error}</span>{thread}<button className="icon-button subtle" type="button" aria-label="Dismiss" onClick={butler.dismiss}><X size={13} /></button></div>;
    if (state.phase === "done") return <div className={styles.butlerStatus} role="status"><Sparkles size={14} /><span>{state.proposals ? `Butler proposed ${state.proposals} change${state.proposals === 1 ? "" : "s"}.` : "Butler answered without a proposal."}</span>{thread}<button className="icon-button subtle" type="button" aria-label="Dismiss" onClick={butler.dismiss}><X size={13} /></button></div>;
    return null;
  };

  const linkGoal = (id: string) => {
    if (!id || draft.goalSessionIds.includes(id)) return;
    change({ goalSessionIds: [...draft.goalSessionIds, id] });
    setGoalPicker(false);
  };

  const formFields = spec.fields.filter((field) => !field.assembledFromSections && !(field.key in spec.assembly));

  return <div className={styles.workspace}>
    <section className={`panel ${styles.document}`} aria-label={`${report.title} report`}>
      <header className={styles.toolbar}>
        <input className={styles.title} aria-label="Report title" value={draft.title} readOnly={readOnly} maxLength={500} onChange={(event) => change({ title: event.target.value })} />
        <select aria-label="Report status" value={draft.status} disabled={readOnly} onChange={(event) => change({ status: event.target.value })}>
          <option value="draft">Draft</option><option value="review">In review</option><option value="final" disabled>Final · signed</option>
        </select>
        <span className={styles.saveState}>{readOnly ? `Final · revision ${report.revision}` : saving ? "Saving…" : dirty ? "Unsaved changes" : `Saved · revision ${report.revision}`}</span>
        {!readOnly && <button className="button primary" type="button" disabled={!dirty || saving || !draft.title.trim() || strictBlocks.length > 0} onClick={() => void save()}><Save size={15} /> Save</button>}
      </header>
      {error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}
      {readOnly && <p className={`provider-dialog-note ${styles.signed}`} role="status">This final report is an immutable signed record. Create a new draft to make changes.</p>}
      {!readOnly && dirty && report.proposedEdits.length > 0 && <p className="provider-dialog-note" role="status">Save your edits before accepting Butler's proposals.</p>}

      <div className={styles.goals} aria-label="Linked goals">
        <span className={styles.goalsLabel}><Link2 size={14} /> Goals</span>
        {draft.goalSessionIds.map((id) => <span className={styles.goalChip} key={id}>
          <Link className={styles.goalLink} to={resourcePath(report.engagementId, "conversation", id)} title="Open this chat">{goalTitle(id)}</Link>
          {!readOnly && <button className="icon-button subtle" type="button" aria-label={`Unlink ${goalTitle(id)}`} onClick={() => change({ goalSessionIds: draft.goalSessionIds.filter((item) => item !== id) })}><X size={12} /></button>}
        </span>)}
        {!readOnly && (goalPicker
          ? <select autoFocus aria-label="Link a goal chat" value="" onBlur={() => setGoalPicker(false)} onChange={(event) => linkGoal(event.target.value)}>
            <option value="">{chats ? "Choose a chat…" : "Loading chats…"}</option>
            {chats?.filter((chat) => !draft.goalSessionIds.includes(chat.id)).map((chat) => <option key={chat.id} value={chat.id}>{chat.title}</option>)}
          </select>
          : <button className="button quiet" type="button" disabled={draft.goalSessionIds.length >= 20} onClick={() => setGoalPicker(true)}><Plus size={14} /> Link goal</button>)}
        {!readOnly && <button className="button secondary" type="button" disabled={working || dirty || !draft.goalSessionIds.length} title={dirty ? "Save first" : !draft.goalSessionIds.length ? "Link a goal first" : undefined}
          onClick={() => void butler.ask({ heading: "empty sections" }, "Draft every empty section and empty text value from the linked goals' context. Propose one edit per section.")}>
          <Sparkles size={14} /> Draft from goals
        </button>}
      </div>
      {butlerStatus({})}

      {formFields.length > 0 && <div className={styles.fields} aria-label={`${spec.name} form`}>
        {formFields.map((field) => {
          const text = field.kind === "text" || field.kind === "textarea";
          const fieldEdits = edits({ fieldKey: field.key });
          return <div key={field.key} className={styles.field} data-kind={field.kind} data-wide={field.kind === "textarea" || field.kind === "radio" || field.kind === "file" ? "true" : undefined}>
            <div className={styles.fieldHead}>
              <label htmlFor={`report-field-${field.key}`}>{field.label}{field.required && <span className={styles.required} aria-label="required">*</span>}{field.locked && <small> · fixed</small>}</label>
              {text && !field.locked && !readOnly && <button className="icon-button subtle" type="button" aria-label={`Ask Butler to change ${field.label}`} title="Ask Butler" disabled={working || dirty} onClick={() => setAskTarget({ fieldKey: field.key, heading: field.label })}><Sparkles size={14} /></button>}
            </div>
            <div data-selection-source-kind={text ? REPORT_SELECTION_KIND : undefined} data-selection-source-id={text ? reportSelectionId(report.id, field.key) : undefined} data-selection-source-label={text ? `${report.title} · ${field.label}` : undefined}>
              <FieldControl spec={spec} field={field} values={draft.fieldValues} readOnly={readOnly} onChange={(value) => setFieldValue(field, value)} />
            </div>
            {field.help && field.kind !== "checkbox" && <small className={styles.help}>{field.help}</small>}
            {askOpenFor({ fieldKey: field.key }) && askTarget && <AskButlerForm target={askTarget} onSubmit={askButler} onCancel={() => setAskTarget(undefined)} />}
            {butlerStatus({ fieldKey: field.key })}
            {fieldEdits.map((edit) => <ProposedEditCard key={edit.id} edit={edit} busy={resolving === edit.id || dirty} onResolve={(accept, proposed) => void resolve(edit, accept, proposed)} />)}
          </div>;
        })}
      </div>}

      <div className={styles.sections}>
        {spec.sections.map((templateSection) => {
          const body = draft.sections.find((section) => section.key === templateSection.key)?.body ?? "";
          const sectionEdits = edits({ sectionKey: templateSection.key });
          const editing = editingSection === templateSection.key && !readOnly;
          return <section key={templateSection.key} className={styles.section} aria-label={templateSection.heading}>
            <header>
              <h3>{templateSection.heading}{templateSection.required && <span className={styles.required} aria-label="required">*</span>}</h3>
              <Meter length={browserLength(body)} max={templateSection.maxLength} />
              {!readOnly && <>
                <button className="icon-button subtle" type="button" aria-label={`Ask Butler to change ${templateSection.heading}`} title="Ask Butler" disabled={working || dirty} onClick={() => setAskTarget({ sectionKey: templateSection.key, heading: templateSection.heading })}><Sparkles size={14} /></button>
                <button className="icon-button subtle" type="button" aria-label={editing ? `Done editing ${templateSection.heading}` : `Edit ${templateSection.heading}`} title={editing ? "Done" : "Edit"} onClick={() => setEditingSection(editing ? undefined : templateSection.key)}>{editing ? <Check size={14} /> : <Pencil size={14} />}</button>
              </>}
            </header>
            {editing
              ? <textarea aria-label={`${templateSection.heading} text`} autoFocus rows={Math.min(24, Math.max(5, body.split("\n").length + 1))} value={body} placeholder={templateSection.guidance} onChange={(event) => setSectionBody(templateSection.key, event.target.value)} />
              : body.trim()
                ? <div className={styles.prose} data-selection-source-kind={REPORT_SELECTION_KIND} data-selection-source-id={reportSelectionId(report.id, templateSection.key)} data-selection-source-label={`${report.title} · ${templateSection.heading}`} onDoubleClick={() => !readOnly && setEditingSection(templateSection.key)}>{body}</div>
                : <button className={styles.empty} type="button" disabled={readOnly} onClick={() => setEditingSection(templateSection.key)}>{templateSection.guidance || "Empty section"}</button>}
            {askOpenFor({ sectionKey: templateSection.key }) && askTarget && <AskButlerForm target={askTarget} onSubmit={askButler} onCancel={() => setAskTarget(undefined)} />}
            {butlerStatus({ sectionKey: templateSection.key })}
            {sectionEdits.map((edit) => <ProposedEditCard key={edit.id} edit={edit} busy={resolving === edit.id || dirty} onResolve={(accept, proposed) => void resolve(edit, accept, proposed)} />)}
          </section>;
        })}
      </div>
    </section>

    <aside className={`panel ${styles.rail}`} aria-label="Report readiness and export">
      <header><h2>Readiness</h2><p>{!failing.length ? "Meets the template's limits" : enforcement === "advisory" ? `${failing.length} item${failing.length === 1 ? "" : "s"} outside the template's limits` : `${failing.length} item${failing.length === 1 ? "" : "s"} to fix before sign-off`}</p></header>
      <label className={styles.enforcement}>
        <span>Limits</span>
        <select value={draft.limitEnforcement ?? ""} disabled={readOnly} onChange={(event) => change({ limitEnforcement: (event.target.value || null) as ReportLimitEnforcement | null })}>
          <option value="">Template default ({LIMIT_ENFORCEMENT_LABELS[report.template?.limitEnforcement ?? "advisory"]})</option>
          {(Object.keys(LIMIT_ENFORCEMENT_LABELS) as ReportLimitEnforcement[]).map((value) => <option key={value} value={value}>{LIMIT_ENFORCEMENT_LABELS[value]}</option>)}
        </select>
        <small>{LIMIT_ENFORCEMENT_HELP[enforcement]}</small>
      </label>
      {strictBlocks.length > 0 && <p className={styles.strictNotice} role="alert"><CircleAlert size={14} /> Strict limits: shorten before saving. {strictBlocks.join("; ")}.</p>}
      <ul className={styles.checks}>{readiness.map((item) => <li key={`${item.target}:${item.key}`} data-state={item.ok ? "ok" : "bad"}>{item.ok ? <CheckCircle2 size={14} /> : <CircleAlert size={14} />}<span>{item.message}</span></li>)}</ul>
      {Object.entries(assembled).map(([key, text]) => {
        const field = spec.fields.find((item) => item.key === key);
        return <details key={key} className={styles.assembled}>
          <summary><span>{field?.label ?? key}</span><Meter length={browserLength(text)} min={field?.minLength} max={field?.maxLength} /><CopyButton value={text} label={field?.label ?? key} /></summary>
          <pre>{text || "Nothing written yet."}</pre>
        </details>;
      })}
      {formFields.some((field) => field.kind === "text" || field.kind === "textarea" || field.locked) && <div className={styles.copyList}>
        <h3>Copy values</h3>
        {formFields.filter((field) => field.kind === "text" || field.kind === "textarea" || field.locked).map((field) => {
          const value = lockedOrValue(field, draft.fieldValues);
          return <div key={field.key}><span>{field.portalLabel ?? field.label}</span><CopyButton value={typeof value === "string" ? value : ""} label={field.label} /></div>;
        })}
      </div>}
      {aside}
    </aside>
  </div>;
}
