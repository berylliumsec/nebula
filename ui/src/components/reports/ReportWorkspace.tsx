import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Archive, BadgeCheck, Download, Eye, FileText, LoaderCircle, Plus, RotateCcw, Save, ShieldCheck, Sparkles, Trash2, X } from "lucide-react";
import type { AIWritingProvenance, ReportNoteTransform, ReportSummary, ReportTemplate } from "../../api/types";
import { AIWritingDialog } from "../AIWritingDialog";
import { aiRuntimeOptions } from "../aiRuntimes";
import { ModalSurface, useConfirmation } from "../DialogSystem";
import { PageHeader, PageHeaderAction } from "../PageHeader";
import { StandardEmptyState } from "../SurfacePrimitives";
import { UnreadCollection, unreadState } from "../UnreadCollection";
import { readWhenProjectReady } from "../../api/projectRuntime";
import { useWorkspace } from "../../state/WorkspaceContext";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../../diagnostics";
import { useLocation, useNavigate } from "react-router-dom";
import { ResourceRelationsPanel } from "../ResourceRelationsPanel";
import { TemplateReportEditor } from "./TemplateReportEditor";
import { followReportRender } from "./reportRender";
import { ReportPdfPreview } from "./ReportPdfPreview";
import { useFollowReport } from "./useFollowReport";
import { cancelBundleExport, downloadBundleExport, startBundleExport, useBundleExport, type BundleExportState } from "../../state/bundleExports";

const discardPrompt = {
  title: "Discard unsaved changes?",
  message: "Changes to this report have not been persisted and cannot be recovered.",
  confirmLabel: "Discard changes",
  tone: "danger" as const,
};

/** The editable content of a findings report, to tell an agent's other changes from a change to it. */
function contentKey(report: ReportSummary): string {
  return JSON.stringify([report.title, report.status, report.executiveSummary, report.findingIds, report.observationIds, report.noteTransforms, report.executiveSummaryProvenance ?? null]);
}

function safeFilename(value: string): string {
  return value.trim().replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "") || "nebula-report";
}

function downloadBlob(filename: string, content: Blob): void {
  const url = URL.createObjectURL(content);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

export interface ReportWorkspaceProps {
  /** The report the route or Butler mode selects. */
  resourceId?: string;
  /** Where the workspace is mounted: the address that shows a report, or the list. */
  routeFor: (reportId?: string) => string;
  /** Butler mode drops the page header and offers the report's Butler thread. */
  embedded?: boolean;
  onOpenThread?: (threadId: string) => void;
}

/**
 * One Reports workspace for both places it appears: the project's Reports
 * page and Butler mode's Reports section. Template reports open the template
 * editor; reports without a template keep the findings-and-notes editor.
 */
export function ReportWorkspace({ resourceId, routeFor, embedded = false, onOpenThread }: ReportWorkspaceProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const confirm = useConfirmation();
  const {
    activeOperator,
    adoptConfirmedReport,
    api,
    createOperatorProfile,
    createReport,
    deleteReport,
    engagement,
    findings,
    harnesses,
    observations,
    providers,
    reports,
    resourceStatus,
    signOffReport,
    updateReport,
  } = useWorkspace();
  const unread = engagement && unreadState(resourceStatus, "reports");
  const [selectedId, setSelectedId] = useState("");
  const selected = reports.find((report) => report.id === selectedId);
  // Agents propose edits through Core; read the open report again so they appear without a reload.
  useFollowReport(api, selected?.id, adoptConfirmedReport);
  const [title, setTitle] = useState("");
  const [status, setStatus] = useState("draft");
  const [summary, setSummary] = useState("");
  const [findingIds, setFindingIds] = useState<string[]>([]);
  const [observationIds, setObservationIds] = useState<string[]>([]);
  const [noteTransforms, setNoteTransforms] = useState<ReportNoteTransform[]>([]);
  const [summaryProvenance, setSummaryProvenance] = useState<AIWritingProvenance>();
  const [dirty, setDirty] = useState(false);
  // The reports being saved: a slow save holds only its own report's button.
  const [savingIds, setSavingIds] = useState<ReadonlySet<string>>(new Set());
  const saving = savingIds.has(selectedId);
  // Which persisted record the form currently presents, so a same-report
  // refresh (the save's own response, a poll) does not overwrite the fields.
  // Save sends its revision, so someone else's change to the content is a
  // conflict rather than silently overwritten.
  const loadedRef = useRef<{ id: string; revision: number; content: string } | undefined>(undefined);
  // Counts the times a record was loaded into the form. A save belongs to the
  // form it was sent from, and must not touch one loaded since.
  const formRef = useRef(0);
  const savingFormRef = useRef<number | undefined>(undefined);
  // Counts edits so a save can tell whether anything was typed while it was in flight.
  const editSequence = useRef(0);
  const routePromptRef = useRef<string | undefined>(undefined);
  const [error, setError] = useState<string>();
  const [creating, setCreating] = useState(false);
  const [newTitle, setNewTitle] = useState("");
  // undefined while loading; "" picks the findings report without a template.
  const [templates, setTemplates] = useState<ReportTemplate[]>();
  const [newTemplateId, setNewTemplateId] = useState("");
  const [createSaving, setCreateSaving] = useState(false);
  const [pdfState, setPdfState] = useState<"idle" | "queued" | "rendering" | "downloading">("idle");
  // Which control asked for the render, so only that one shows progress.
  const [pdfPurpose, setPdfPurpose] = useState<"export" | "preview">("export");
  // Shown beside Preview, Export and Delete: they sit far below the page's own notice.
  const [actionProblem, setActionProblem] = useState<{ reportId: string; message: string }>();
  const [preview, setPreview] = useState<{ reportId: string; revision: number; title: string; pdf: Blob }>();
  // The export is app-owned, so leaving this page neither cancels it nor
  // loses its result; coming back shows it running or how it ended.
  const bundleExport = useBundleExport(engagement?.id, { api, projectName: engagement?.name });
  const [signoffOpen, setSignoffOpen] = useState(false);
  const [signoffName, setSignoffName] = useState("");
  const [attestation, setAttestation] = useState("I reviewed this report and approve it as the final record.");
  const [signing, setSigning] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [writingTarget, setWritingTarget] = useState<{ kind: "summary" } | { kind: "note"; observationId: string }>();
  // What is on screen now, for a request that finishes after the operator moved on.
  const shownRef = useRef({ mounted: true, projectId: engagement?.id, selectedId });
  shownRef.current = { ...shownRef.current, projectId: engagement?.id, selectedId };
  useEffect(() => {
    shownRef.current.mounted = true;
    return () => { shownRef.current.mounted = false; };
  }, []);
  const projectIsShown = (projectId: string) => shownRef.current.mounted && shownRef.current.projectId === projectId;
  // Names the open New report dialog; Cancel retires it without stopping its request.
  const createDialogRef = useRef(0);
  const closeCreate = () => {
    createDialogRef.current += 1;
    setCreating(false);
    setError(undefined);
    // The pending request already carries this title; a new report needs its own.
    if (createSaving) setNewTitle("");
    setCreateSaving(false);
  };
  const readOnly = selected?.status === "final";
  const writingRuntimes = useMemo(
    () => aiRuntimeOptions(providers, harnesses),
    [harnesses, providers],
  );

  useEffect(() => {
    if (!resourceId) {
      if (reports.length) {
        const target = reports.find((report) => report.id === selectedId) ?? reports[0];
        setSelectedId(target.id);
        navigate(routeFor(target.id), { replace: true });
      } else if (selectedId) setSelectedId("");
      return;
    }
    if (!reports.some((report) => report.id === resourceId) || selectedId === resourceId) return;
    if (!dirty || !reports.some((report) => report.id === selectedId)) {
      setSelectedId(resourceId);
      return;
    }
    // A route-driven switch (Back/Forward, a link from another page) asks the
    // same question as the in-page list before unsaved edits are discarded.
    if (routePromptRef.current === resourceId) return;
    routePromptRef.current = resourceId;
    const previousId = selectedId;
    void confirm(discardPrompt).then((discard) => {
      if (routePromptRef.current !== resourceId) return;
      routePromptRef.current = undefined;
      if (discard) setSelectedId(resourceId);
      else navigate(routeFor(previousId), { replace: true });
    });
  }, [confirm, dirty, navigate, reports, resourceId, routeFor, selectedId]);
  const missingResourceId = resourceId && !reports.some((report) => report.id === resourceId) ? resourceId : undefined;

  useEffect(() => {
    if (!selected) {
      formRef.current += 1;
      loadedRef.current = undefined;
      setTitle("");
      setSummary("");
      setFindingIds([]);
      setObservationIds([]);
      setNoteTransforms([]);
      setSummaryProvenance(undefined);
      setDirty(false);
      return;
    }
    if (loadedRef.current?.id === selected.id) {
      if (loadedRef.current.revision === selected.revision) return;
      if (savingFormRef.current === formRef.current) {
        // The save's own refresh: keystrokes typed while it was in flight stay in the form.
        loadedRef.current = { id: selected.id, revision: selected.revision, content: contentKey(selected) };
        return;
      }
      if (dirty) {
        // A newer record while the operator types: the form keeps their
        // edits. Only a record whose content is unchanged becomes the base.
        const content = contentKey(selected);
        if (content === loadedRef.current.content) loadedRef.current = { id: selected.id, revision: selected.revision, content };
        return;
      }
    }
    formRef.current += 1;
    loadedRef.current = { id: selected.id, revision: selected.revision, content: contentKey(selected) };
    setTitle(selected.title);
    setStatus(selected.status);
    setSummary(selected.executiveSummary);
    setFindingIds(selected.findingIds);
    setObservationIds(selected.observationIds);
    setNoteTransforms(selected.noteTransforms);
    setSummaryProvenance(selected.executiveSummaryProvenance);
    setDirty(false);
    setError(undefined);
  }, [dirty, selected]);

  const linkedFindings = useMemo(() => findings.filter((finding) => findingIds.includes(finding.id)), [findingIds, findings]);
  const linkedObservations = useMemo(() => observations.filter((observation) => observationIds.includes(observation.id)), [observationIds, observations]);
  const writingObservation = writingTarget?.kind === "note"
    ? observations.find((observation) => observation.id === writingTarget.observationId)
    : undefined;
  const reportWritingSource = useMemo(() => {
    const noteSections = linkedObservations.map((observation) => {
      const transform = noteTransforms.find((item) => item.observationId === observation.id);
      return {
        title: transform?.title ?? observation.title,
        body: transform?.body ?? observation.body,
        source: observation.observationType,
      };
    });
    return JSON.stringify({
      engagement: engagement?.name,
      report_title: title,
      existing_executive_summary: summary,
      selected_findings: linkedFindings.map((finding) => ({
        title: finding.title,
        severity: finding.severity,
        status: finding.status,
        description: finding.description,
        evidence_count: finding.evidenceIds.length,
      })),
      selected_note_sections: noteSections,
    }, null, 2).slice(0, 100_000);
  }, [engagement?.name, linkedFindings, linkedObservations, noteTransforms, summary, title]);
  const create = async (event: FormEvent) => {
    event.preventDefault();
    if (!engagement) return;
    const dialog = createDialogRef.current;
    const dialogIsOpen = () => projectIsShown(engagement.id) && createDialogRef.current === dialog;
    setCreateSaving(true);
    setError(undefined);
    try {
      const report = await createReport(newTemplateId
        ? { engagementId: engagement.id, reportId: crypto.randomUUID(), title: newTitle.trim(), templateId: newTemplateId }
        : {
          engagementId: engagement.id,
          title: newTitle.trim(),
          findingIds: findings.filter((finding) => ["validated", "confirmed"].includes(finding.status)).map((finding) => finding.id),
        });
      // The report is saved either way and is in the list.
      if (!dialogIsOpen()) return;
      setSelectedId(report.id);
      navigate(routeFor(report.id));
      setNewTitle("");
      setCreating(false);
    } catch (createError) {
      void logCaughtDiagnostic("interface.reports_page.caught_failure_01", "A handled interface operation failed.", createError, "reports_page");
      if (dialogIsOpen()) setError(createError instanceof Error ? createError.message : "Could not create the report.");
    } finally {
      if (dialogIsOpen()) setCreateSaving(false);
    }
  };

  const markDirty = () => {
    editSequence.current += 1;
    setDirty(true);
  };

  const save = async () => {
    if (!selected || selected.status === "final" || !title.trim()) return;
    const editsAtSave = editSequence.current;
    const reportId = selected.id;
    const form = formRef.current;
    const formIsShown = () => shownRef.current.mounted && formRef.current === form;
    setSavingIds((current) => new Set(current).add(reportId));
    savingFormRef.current = form;
    setError(undefined);
    try {
      const updated = await updateReport(selected.id, {
        title: title.trim(),
        status,
        executiveSummary: summary,
        findingIds,
        observationIds,
        noteTransforms,
        executiveSummaryProvenance: summaryProvenance ?? null,
        expectedRevision: loadedRef.current?.id === selected.id ? loadedRef.current.revision : selected.revision,
      });
      if (!formIsShown()) return;
      loadedRef.current = { id: updated.id, revision: updated.revision, content: contentKey(updated) };
      // Anything typed while the request was in flight is still unsaved.
      setDirty(editSequence.current !== editsAtSave);
    } catch (saveError) {
      void logCaughtDiagnostic("interface.reports_page.caught_failure_02", "A handled interface operation failed.", saveError, "reports_page");
      const message = saveError instanceof Error ? saveError.message : "Could not save the report.";
      if (formIsShown()) setError(message);
      else if (projectIsShown(selected.engagementId)) setError(`${selected.title} was not saved: ${message}`);
    } finally {
      if (savingFormRef.current === form) savingFormRef.current = undefined;
      setSavingIds((current) => new Set([...current].filter((id) => id !== reportId)));
    }
  };

  const setField = <T,>(setter: (value: T) => void, value: T) => {
    if (readOnly) return;
    setter(value);
    markDirty();
  };

  const setIncludedObservation = (observationId: string, included: boolean) => {
    if (readOnly) return;
    setObservationIds(included
      ? [...observationIds, observationId]
      : observationIds.filter((id) => id !== observationId));
    if (!included) {
      setNoteTransforms((current) => current.filter((item) => item.observationId !== observationId));
    }
    markDirty();
  };

  const allowDiscard = async () => !dirty || confirm(discardPrompt);
  const selectReport = async (id: string) => {
    if (id !== selectedId && await allowDiscard()) {
      // The route selects the report. Selecting it here first, while the route
      // still named the old one, looked like a second switch and asked again.
      setDirty(false);
      navigate(routeFor(id));
    }
  };
  const openCreate = async () => {
    if (!await allowDiscard()) return;
    setError(undefined);
    createDialogRef.current += 1;
    const dialog = createDialogRef.current;
    setCreating(true);
    setTemplates(undefined);
    if (!api || !engagement) return;
    try {
      // An idle project's worker is still starting: "Loading templates…" until it answers.
      const listed = await readWhenProjectReady(api.projectRuntime, () => api.listReportTemplates(engagement.id));
      if (createDialogRef.current !== dialog) return;
      setTemplates(listed);
      setNewTemplateId((listed.find((template) => template.isDefault) ?? (listed.length === 1 ? listed[0] : undefined))?.id ?? "");
    } catch (caught) {
      void logCaughtDiagnostic("interface.reports_page.templates_failed", "Report templates could not be listed.", caught, "reports_page");
      if (createDialogRef.current !== dialog) return;
      setTemplates([]);
      setNewTemplateId("");
      setError("This project's report templates could not be read. Only the findings report is offered; close and open this dialog to read them again.");
    }
  };

  // Renders (or reuses Core's cached render of) the saved revision. Preview and
  // Export share it, so a preview is always the file Export downloads.
  const renderSavedPdf = async (purpose: "export" | "preview"): Promise<Blob | undefined> => {
    if (!api || !selected || dirty) return undefined;
    setActionProblem(undefined);
    setPdfPurpose(purpose);
    setPdfState("queued");
    try {
      // A preview nobody is looking at any more is dropped; an export still downloads.
      const abandoned = () => purpose === "preview" && (!shownRef.current.mounted || shownRef.current.selectedId !== selected.id);
      const render = await followReportRender(api, await api.renderReport(selected.id, selected.revision), {
        onProgress: (current) => setPdfState(current.status === "queued" ? "queued" : "rendering"),
        abandoned,
      });
      if (abandoned()) return undefined;
      if (render.status !== "completed") {
        throw new Error(render.errorDetail ?? `PDF render ended with status ${render.status}.`);
      }
      setPdfState("downloading");
      const pdf = await api.downloadReportPdf(render.id);
      if (render.warnings.length) setActionProblem({ reportId: selected.id, message: render.warnings.join(" ") });
      return pdf;
    } catch (pdfError) {
      void logCaughtDiagnostic("interface.reports_page.caught_failure_03", "A handled interface operation failed.", pdfError, "reports_page");
      setActionProblem({ reportId: selected.id, message: pdfError instanceof Error ? pdfError.message : purpose === "preview" ? "Could not preview the PDF." : "Could not export the PDF." });
      return undefined;
    } finally {
      setPdfState("idle");
    }
  };

  const exportPdf = async () => {
    if (!selected) return;
    const title = selected.title;
    const pdf = await renderSavedPdf("export");
    if (pdf) downloadBlob(`${safeFilename(title)}.pdf`, pdf);
  };

  const previewPdf = async () => {
    if (!selected) return;
    const target = { reportId: selected.id, revision: selected.revision, title: selected.title };
    const pdf = await renderSavedPdf("preview");
    if (pdf) setPreview({ ...target, pdf });
  };

  // A preview belongs to the report it was opened from.
  useEffect(() => {
    if (preview && preview.reportId !== selected?.id) setPreview(undefined);
  }, [preview, selected?.id]);

  const exportBundle = async () => {
    if (!api || !engagement) return;
    let withoutFiles = false;
    const approved = await confirm({
      title: "Export sensitive engagement bundle?",
      message: "The bundle contains unredacted evidence, raw execution output, retained results from selected terminal security tools, metadata-only terminal records, chat tool steps, project memory, already-rendered report PDFs, artifact files and audit records. Store and share it as sensitive data. Scratch workspace files, internal telemetry and model request snapshots are left out. Core builds it in the background; a large project can take a long time, and you can leave this page.",
      confirmLabel: "Export bundle",
      tone: "danger",
      remember: {
        label: "Leave out artifact files",
        hint: "Keeps every record, including artifact records, but not the stored files. Much smaller for large projects.",
        onConfirm: (value) => { withoutFiles = value; },
      },
    });
    if (!approved) return;
    setError(undefined);
    try {
      await startBundleExport(api, engagement.id, engagement.name, { includeArtifactFiles: !withoutFiles });
    } catch (bundleError) {
      // The error stays on the export, shown beside its button.
      void logCaughtDiagnostic("interface.reports_page.caught_failure_04", "A handled interface operation failed.", bundleError, "reports_page");
    }
  };

  const bundleAction = async (action: () => Promise<void>) => {
    try {
      await action();
    } catch (bundleError) {
      // The error stays on the export, shown beside its button.
      void logCaughtDiagnostic("interface.reports_page.bundle_action_failed", "A bundle export action failed.", bundleError, "reports_page");
    }
  };

  const openSignoff = () => {
    if (!selected || selected.status !== "review" || dirty) return;
    setSignoffName(activeOperator?.displayName ?? "");
    setAttestation("I reviewed this report and approve it as the final record.");
    setError(undefined);
    setSignoffOpen(true);
  };

  const remove = async () => {
    if (!selected || !engagement || selected.status === "final" || dirty || deleting) return;
    const target = selected;
    const targetIsShown = () => projectIsShown(engagement.id) && shownRef.current.selectedId === target.id;
    const approved = await confirm({
      title: `Permanently delete ${target.title}?`,
      message: "This removes the saved draft or review report. Its source findings, notes and evidence remain. A signed final report cannot be deleted.",
      confirmLabel: "Delete report",
      tone: "danger",
    });
    if (!approved) return;
    setDeleting(true);
    setActionProblem(undefined);
    try {
      await deleteReport(target.id, engagement.id, target.revision);
      if (!targetIsShown()) return;
      setSelectedId("");
      navigate(routeFor(), {replace: true});
    } catch (caught) {
      void logCaughtDiagnostic("interface.reports_page.delete_failed", "A report deletion could not be confirmed.", caught, "reports_page");
      setActionProblem({ reportId: target.id, message: caught instanceof Error ? caught.message : "Core could not confirm the report deletion. Inspect Reports before retrying." });
    } finally {
      setDeleting(false);
    }
  };

  useEffect(() => {
    const requestedRevision = new URLSearchParams(location.search).get("butler_signoff");
    if (!requestedRevision || !selected || selected.id !== resourceId) return;
    navigate(routeFor(selected.id), { replace: true });
    if (requestedRevision !== String(selected.revision) || selected.status !== "review" || dirty) {
      setError("This report changed before sign-off. Read its current revision and review it again.");
      return;
    }
    setSignoffName(activeOperator?.displayName ?? "");
    setAttestation("I reviewed this report and approve it as the final record.");
    setError(undefined);
    setSignoffOpen(true);
  }, [activeOperator?.displayName, dirty, location.search, navigate, resourceId, routeFor, selected]);

  const completeSignoff = async (event: FormEvent) => {
    event.preventDefault();
    if (!selected || selected.status !== "review") return;
    setSigning(true);
    setError(undefined);
    try {
      const operator = activeOperator ?? await createOperatorProfile({ displayName: signoffName.trim() });
      await signOffReport(selected.id, selected.revision, operator.id, attestation.trim());
      setSignoffOpen(false);
    } catch (signoffError) {
      void logCaughtDiagnostic("interface.reports_page.caught_failure_05", "A handled interface operation failed.", signoffError, "reports_page");
      setError(signoffError instanceof Error ? signoffError.message : "Could not sign off the report.");
    } finally {
      setSigning(false);
    }
  };

  const exportActions = selected ? <div className="export-actions">{selected.status === "review" && <button className="button primary full" type="button" disabled={dirty || signing} title={dirty ? "Save the report before sign-off" : undefined} onClick={openSignoff}><BadgeCheck size={15} /> Sign off final report</button>}<div className="export-pdf-row"><button className="button secondary" type="button" disabled={dirty || !api || pdfState !== "idle"} title={dirty ? "Save the report before previewing" : `Preview saved revision ${selected.revision}`} onClick={() => void previewPdf()}>{pdfState !== "idle" && pdfPurpose === "preview" ? <LoaderCircle className="spin" size={15} /> : <Eye size={15} />} {pdfState !== "idle" && pdfPurpose === "preview" ? "Rendering…" : "Preview"}</button><button className={`button ${selected.status === "review" ? "secondary" : "primary"}`} type="button" disabled={dirty || !api || pdfState !== "idle"} title={dirty ? "Save the report before exporting" : undefined} onClick={() => void exportPdf()}>{pdfState !== "idle" && pdfPurpose === "export" ? <LoaderCircle className="spin" size={15} /> : <Download size={15} />} {pdfState === "idle" || pdfPurpose !== "export" ? "Export PDF" : pdfState === "downloading" ? "Downloading…" : "Rendering PDF…"}</button></div>{actionProblem?.reportId === selected.id && <DiagnosticErrorNotice error={actionProblem.message} fallback="The operation could not be completed." compact />}<BundleExportControls state={bundleExport} disabled={!api || !engagement} onExport={() => void exportBundle()} onCancel={() => api && engagement && void bundleAction(() => cancelBundleExport(api, engagement.id))} onDownload={() => api && engagement && void bundleAction(() => downloadBundleExport(api, engagement.id, engagement.name))} />{bundleExport?.status === "failed" && <DiagnosticErrorNotice error={bundleExport.error} fallback="Could not export the engagement bundle." compact />}<p className="provider-dialog-note">The .nebula.zip bundle is a portable sensitive export, not a backup. It includes unredacted evidence, retained selected-tool terminal results, and metadata-only terminal records; scratch workspace files, internal telemetry and model request snapshots are left out.</p>{!readOnly && <button className="button quiet full" type="button" disabled={!api || dirty || saving || deleting} title={dirty ? "Save or discard edits before deleting" : undefined} onClick={() => void remove()}>{deleting ? <LoaderCircle className="spin" size={15} /> : <Trash2 size={15} />} {deleting ? "Deleting…" : "Delete report"}</button>}</div> : null;

  return (
    <div className={embedded ? "reports-page reports-embedded" : "page reports-page"}>
      {!embedded && <PageHeader title="Reports" description="Draft and refine reports from goals, findings and evidence." actions={selected ? <PageHeaderAction label="New report" icon={<Plus size={16} />} disabled={!engagement} onClick={() => void openCreate()} /> : undefined} />}
      {error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." />}
      {missingResourceId && !unread && <div className="workspace-state-banner degraded" role="alert"><span><strong>Report unavailable</strong><small>The linked report was deleted, is inaccessible, or belongs to another project.</small></span><button className="button quiet" type="button" onClick={() => navigate(routeFor())}>Return to reports</button></div>}
      {!selected && !reports.length && unread ? <UnreadCollection name="reports" state={unread} /> : !selected ? <StandardEmptyState className="report-empty-state" icon={<FileText size={28} />} title="Create your first report" explanation="Turn verified findings and evidence into a reviewable deliverable." primaryAction={<button className="button primary" type="button" disabled={!engagement} onClick={() => void openCreate()}><Plus size={15} /> New report</button>} /> : <div className={selected?.template ? "report-layout report-layout-template" : "report-layout"}>
        <aside className="panel report-outline" aria-label="Report list">
          <header><div><span>{reports.length} report{reports.length === 1 ? "" : "s"}</span><strong>{engagement?.name}</strong></div>{embedded && <button className="icon-button subtle" type="button" aria-label="New report" title="New report" disabled={!engagement} onClick={() => void openCreate()}><Plus size={16} /></button>}</header>
          <nav aria-label="Reports">{reports.map((report) => <button className={report.id === selected.id ? "active" : undefined} type="button" title={report.title} key={report.id} onClick={() => void selectReport(report.id)}><FileText size={15} /><span className="report-list-label">{report.title}<small>{report.template ? `${report.template.name} · ` : ""}{report.status}{report.proposedEdits.length ? ` · ${report.proposedEdits.length} proposal${report.proposedEdits.length === 1 ? "" : "s"}` : ""}</small></span></button>)}</nav>
          <footer><span>Persisted by Core</span><strong>{reports.length}</strong></footer>
        </aside>
        {selected.template ? <TemplateReportEditor
          key={selected.id}
          report={selected}
          readOnly={readOnly}
          onDirtyChange={setDirty}
          onOpenThread={onOpenThread}
          aside={<div className="report-review report-review-embedded">
            {engagement && <ResourceRelationsPanel resource={{ projectId: engagement.id, kind: "report", id: selected.id, revision: selected.revision }} actionAdapters={{ download: exportPdf }} />}
            {exportActions}
          </div>}
        /> : <>
        <section className="panel report-editor">
          <header className="report-editor-toolbar"><div><label>Status<select value={status} disabled={readOnly} onChange={(event) => setField(setStatus, event.target.value)}><option value="draft">Draft</option><option value="review">In review</option><option value="final" disabled>Final · signed</option></select></label></div><span>{readOnly ? `Final · read-only · revision ${selected.revision}` : saving ? "Saving…" : dirty ? "Unsaved changes" : `Saved · revision ${selected.revision}`}</span></header>
          <div className="report-form">
            {readOnly && <p className="provider-dialog-note" role="status">This final report is an immutable signed record. Export remains available; create a new draft to make changes.</p>}
            <label>Report title<input value={title} readOnly={readOnly} onChange={(event) => setField(setTitle, event.target.value)} /></label>
            <label>
              <span className="report-field-heading"><span>Executive summary</span>{!readOnly && <button className="button quiet" type="button" aria-label="Draft executive summary with AI" disabled={!api || !writingRuntimes.length} onClick={() => setWritingTarget({ kind: "summary" })}><Sparkles size={14} /> Draft with AI</button>}</span>
              <textarea rows={14} value={summary} readOnly={readOnly} placeholder="Summarize scope, posture, material findings, and recommended next actions…" onChange={(event) => {
                if (readOnly) return;
                setSummary(event.target.value);
                setSummaryProvenance(undefined);
                markDirty();
              }} />
              {summaryProvenance && <small>AI-assisted draft · {summaryProvenance.model} · operator editable</small>}
            </label>
            <fieldset disabled={readOnly}><legend>Included findings</legend>{findings.length ? findings.map((finding) => <label key={finding.id}><input type="checkbox" checked={findingIds.includes(finding.id)} onChange={(event) => setField(setFindingIds, event.target.checked ? [...findingIds, finding.id] : findingIds.filter((id) => id !== finding.id))} /><span><strong>{finding.title}</strong><small>{finding.severity} · {finding.status.replaceAll("_", " ")}</small></span></label>) : <p>No findings are available.</p>}</fieldset>
            <fieldset disabled={readOnly}><legend>Note sections</legend>{observations.length ? observations.map((observation) => {
              const included = observationIds.includes(observation.id);
              const transform = noteTransforms.find((item) => item.observationId === observation.id);
              return <div key={observation.id}>
                <label className="report-note-option"><input type="checkbox" checked={included} onChange={(event) => setIncludedObservation(observation.id, event.target.checked)} /><span><strong>{observation.title}</strong><small>{observation.observationType.replaceAll("_", " ")} · {observation.evidenceIds.length} evidence link{observation.evidenceIds.length === 1 ? "" : "s"}</small></span>{included && !readOnly && <button className="button quiet" type="button" onClick={(event) => { event.preventDefault(); setWritingTarget({ kind: "note", observationId: observation.id }); }}><Sparkles size={13} /> {transform ? "Transform again" : "Transform with AI"}</button>}</label>
                {included && transform && <section className="report-note-transform"><header><span>AI-assisted section · source revision {transform.sourceRevision}{transform.sourceRevision !== observation.revision ? " · source note changed" : ""}</span>{!readOnly && <button className="button quiet" type="button" onClick={() => { setNoteTransforms((current) => current.filter((item) => item.observationId !== observation.id)); markDirty(); }}><RotateCcw size={13} /> Use original note</button>}</header><textarea aria-label={`Report section for ${observation.title}`} readOnly={readOnly} value={transform.body} onChange={(event) => { setNoteTransforms((current) => current.map((item) => item.observationId === observation.id ? { ...item, body: event.target.value } : item)); markDirty(); }} /></section>}
              </div>;
            }) : <p>No project notes are available. Capture notes from selected text or create one in Workbench.</p>}</fieldset>
            <footer><span>{linkedFindings.length} finding{linkedFindings.length === 1 ? "" : "s"} · {linkedObservations.length} note section{linkedObservations.length === 1 ? "" : "s"}</span><button className="button primary" type="button" disabled={readOnly || !dirty || saving || !title.trim()} onClick={() => void save()}><Save size={15} /> {readOnly ? "Final report" : saving ? "Saving…" : "Save report"}</button></footer>
          </div>
        </section>
        <aside className="panel report-review" aria-label="Report review and export">
          <header><h2>{selected.status === "review" ? "Sign off & export" : "Export"}</h2><p>{dirty ? "Save this revision before previewing or exporting. PDF output is always rendered from the persisted record." : `Preview and PDF use saved revision ${selected.revision}.`}</p></header>
          {engagement && <ResourceRelationsPanel resource={{ projectId: engagement.id, kind: "report", id: selected.id, revision: selected.revision }} actionAdapters={{ download: exportPdf }} />}
          <ul><li className={summary.trim() ? "pass" : "warning"}><ShieldCheck size={16} /><span><strong>Executive summary</strong><small>{summary.trim() ? "Present" : "Needs content"}</small></span></li><li className={linkedFindings.length ? "pass" : "warning"}><ShieldCheck size={16} /><span><strong>Finding coverage</strong><small>{linkedFindings.length} included</small></span></li></ul>
          {exportActions}
        </aside>
        </>}
      </div>}
      {creating && <ModalSurface as="form" className="provider-dialog resource-dialog" labelledBy="report-dialog-title" onClose={closeCreate} onSubmit={(event) => void create(event)}><header><div><small>Persisted deliverable</small><h2 id="report-dialog-title">New report</h2></div><button className="icon-button subtle" type="button" aria-label="Close report dialog" onClick={closeCreate}><X size={17} /></button></header><label>Title<input required autoFocus value={newTitle} placeholder={`${engagement?.name ?? "Engagement"} assessment`} onChange={(event) => setNewTitle(event.target.value)} /></label><label>Format<select value={newTemplateId} disabled={!templates} onChange={(event) => setNewTemplateId(event.target.value)}>{!templates && <option value="">Loading templates…</option>}{templates && <option value="">Findings report (no template)</option>}{templates?.map((template) => <option key={template.id} value={template.id}>{template.spec.name}{template.isDefault ? " · default" : ""}</option>)}</select></label><p className="provider-dialog-note">{newTemplateId ? "The report copies this template's fields and sections. Link goals in the editor so Butler can draft from them." : "Validated and confirmed findings are included initially and can be changed in the editor. Import formats under Settings › Report templates."}</p>{error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}<footer><button className="button secondary" type="button" onClick={closeCreate}>Cancel</button><button className="button primary" type="submit" disabled={createSaving || !newTitle.trim() || Boolean(api && !templates)}>{createSaving ? "Creating…" : "Create report"}</button></footer></ModalSurface>}
      {signoffOpen && selected && <ModalSurface as="form" className="provider-dialog resource-dialog" labelledBy="report-signoff-title" onClose={() => setSignoffOpen(false)} onSubmit={(event) => void completeSignoff(event)}><header><div><small>Revision {selected.revision} · permanent attribution</small><h2 id="report-signoff-title">Sign off final report</h2></div><button className="icon-button subtle" type="button" aria-label="Close report sign-off" disabled={signing} onClick={() => setSignoffOpen(false)}><X size={17} /></button></header><p className="provider-dialog-note">Sign-off finalizes this saved revision and makes it read-only. Included findings must already be validated.</p>{!activeOperator && <label>Your display name<input required autoFocus maxLength={200} value={signoffName} placeholder="Name shown in report attribution" onChange={(event) => setSignoffName(event.target.value)} /></label>}{activeOperator && <label>Signing as<input value={activeOperator.displayName} readOnly aria-readonly="true" /></label>}<label>Attestation<textarea required rows={4} maxLength={2000} value={attestation} onChange={(event) => setAttestation(event.target.value)} /></label>{error && <DiagnosticErrorNotice error={error} fallback="The operation could not be completed." compact />}<footer><button className="button secondary" type="button" disabled={signing} onClick={() => setSignoffOpen(false)}>Cancel</button><button className="button primary" type="submit" disabled={signing || !attestation.trim() || (!activeOperator && !signoffName.trim())}>{signing ? <><LoaderCircle className="spin" size={15} /> Signing…</> : <><BadgeCheck size={15} /> Sign off report</>}</button></footer></ModalSurface>}
      {preview && <ReportPdfPreview pdf={preview.pdf} title={preview.title} revision={preview.revision} filename={`${safeFilename(preview.title)}.pdf`} onClose={() => setPreview(undefined)} />}
      {writingTarget && api && engagement && (writingTarget.kind === "summary" || writingObservation) && <AIWritingDialog
        api={api}
        engagementId={engagement.id}
        providers={providers}
        harnesses={harnesses}
        purpose={writingTarget.kind === "summary" ? "report_summary" : "report_section"}
        title={writingTarget.kind === "summary" ? "Draft executive summary with AI" : "Transform note into a report section"}
        description={writingTarget.kind === "summary"
          ? "Nebula will draft from the report's selected findings and note sections. Review and edit the result before saving the report."
          : "Tell Nebula how this project note should read in the report. The original note remains unchanged."}
        sourceLabel={writingTarget.kind === "summary" ? `${selected?.title ?? title} report context` : writingObservation?.title ?? "Project note"}
        sourceText={writingTarget.kind === "summary" ? reportWritingSource : (writingObservation?.body ?? "").slice(0, 100_000)}
        initialInstruction={writingTarget.kind === "summary"
          ? "Draft a concise executive summary covering scope, overall posture, material verified findings, and prioritized next actions. Do not present working notes as confirmed findings."
          : "Rewrite this note as a concise report section for a technical stakeholder. Preserve concrete facts and clearly label uncertainty."}
        onClose={() => setWritingTarget(undefined)}
        onApply={(result) => {
          if (writingTarget.kind === "summary") {
            setSummary(result.content);
            setSummaryProvenance(result.provenance);
          } else if (writingObservation) {
            const next: ReportNoteTransform = {
              observationId: writingObservation.id,
              sourceRevision: writingObservation.revision,
              title: writingObservation.title,
              body: result.content,
              provenance: result.provenance,
            };
            setNoteTransforms((current) => [next, ...current.filter((item) => item.observationId !== writingObservation.id)]);
          }
          markDirty();
          setWritingTarget(undefined);
        }}
      />}
    </div>
  );
}

function formatBundleSize(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

/** Export, progress, cancel and download for the project's bundle. */
function BundleExportControls({ state, disabled, onExport, onCancel, onDownload }: {
  state: BundleExportState | undefined;
  disabled: boolean;
  onExport: () => void;
  onCancel: () => void;
  onDownload: () => void;
}) {
  if (state?.status === "exporting") {
    const job = state.job;
    const progress = !job ? "Starting…"
      : job.phase === "files" && job.filesTotal ? `Adding files ${job.filesWritten.toLocaleString()} of ${job.filesTotal.toLocaleString()}`
      : job.recordsWritten ? `${job.recordsWritten.toLocaleString()} records written`
      : job.status === "queued" ? "Queued…" : "Reading records…";
    return <div className="bundle-export-progress" role="status">
      <button className="button secondary full" type="button" disabled><LoaderCircle className="spin" size={15} /> Exporting… {progress}</button>
      {job && <button className="icon-button subtle" type="button" aria-label="Cancel bundle export" title="Cancel export" onClick={onCancel}><X size={15} /></button>}
    </div>;
  }
  if (state?.status === "ready") {
    const size = state.job.sizeBytes !== undefined ? ` · ${formatBundleSize(state.job.sizeBytes)}` : "";
    return <div className="bundle-export-progress">
      <button className="button secondary full" type="button" disabled={disabled || state.downloading} onClick={onDownload}>{state.downloading ? <LoaderCircle className="spin" size={15} /> : <Download size={15} />} {state.downloading ? "Downloading bundle…" : `Download bundle${size}`}</button>
      <button className="icon-button subtle" type="button" aria-label="Export a new bundle" title="Export a new bundle" disabled={disabled || state.downloading} onClick={onExport}><RotateCcw size={15} /></button>
    </div>;
  }
  return <button className="button secondary full" type="button" disabled={disabled} onClick={onExport}><Archive size={15} /> Export engagement bundle</button>;
}
