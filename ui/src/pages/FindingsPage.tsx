import { IconAction } from "../components/IconAction";
import { Pencil } from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Bug, CheckCircle2, FilePlus2, Link2, LoaderCircle, MessageSquareQuote, Paperclip, Plus, Save, Search, ShieldAlert, X } from "lucide-react";
import { ApiError } from "../api/client";
import type { EvidenceSummary, FindingStatus, FindingSummary } from "../api/types";
import { ModalSurface, useConfirmation } from "../components/DialogSystem";
import { PageHeader, PageHeaderAction } from "../components/PageHeader";
import { StandardEmptyState } from "../components/SurfacePrimitives";
import { UnreadCollection, unreadState } from "../components/UnreadCollection";
import { useWorkbenchDrafts } from "../state/WorkbenchDraftContext";
import { useWorkspace } from "../state/WorkspaceContext";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { useCanonicalResourceSelection } from "../hooks/useCanonicalResourceSelection";
import { useRevisionedResourceDraft } from "../hooks/useRevisionedResourceDraft";
import { ResourceRelationsPanel } from "../components/ResourceRelationsPanel";

function parseIdentifiers(
  value: string,
  pattern: RegExp,
  label: string,
  example: string,
): { values: string[]; error?: string } {
  const values = [...new Set(value.split(/[\s,;]+/).map((item) => item.trim().toUpperCase()).filter(Boolean))];
  const invalid = values.filter((item) => !pattern.test(item));
  return invalid.length
    ? { values: [], error: `${label} identifiers must look like ${example}. Check: ${invalid.join(", ")}.` }
    : { values };
}

interface FindingEditDraft {
  title: string;
  description: string;
  severity: FindingSummary["severity"];
  severityRationale: string;
  assetIds: string[];
  cveText: string;
  cweText: string;
  status: FindingStatus;
  evidenceIds: string[];
}

interface ValidatedFindingEdit {
  title: string;
  description: string;
  severity: FindingSummary["severity"];
  severityRationale: string;
  assetIds: string[];
  cveIds: string[];
  cweIds: string[];
  status: FindingStatus;
  evidenceIds: string[];
}

const editableFindingStatuses: FindingStatus[] = [
  "candidate",
  "validated",
  "accepted_risk",
  "false_positive",
  "remediated",
  "retest_passed",
  "retest_failed",
];

function findingEditDraft(finding: FindingSummary): FindingEditDraft {
  return {
    title: finding.title,
    description: finding.description,
    severity: finding.severity,
    severityRationale: finding.severityRationale,
    assetIds: finding.assetIds,
    cveText: finding.cveIds.join(", "),
    cweText: finding.cweIds.join(", "),
    status: finding.status,
    evidenceIds: finding.evidenceIds,
  };
}

function validateFindingEdit(draft: FindingEditDraft): { value?: ValidatedFindingEdit; error?: string } {
  const title = draft.title.trim();
  if (!title) return { error: "A finding title is required." };
  const cves = parseIdentifiers(draft.cveText, /^CVE-\d{4}-\d{4,}$/, "CVE", "CVE-2026-1234");
  const cwes = parseIdentifiers(draft.cweText, /^CWE-\d+$/, "CWE", "CWE-79");
  if (cves.error || cwes.error) return { error: cves.error ?? cwes.error };
  const evidenceIds = [...new Set(draft.evidenceIds)];
  if (draft.status === "confirmed" && evidenceIds.length === 0) {
    return { error: "Confirmed findings must retain at least one evidence record." };
  }
  return {
    value: {
      title,
      description: draft.description.trim(),
      severity: draft.severity,
      severityRationale: draft.severityRationale.trim(),
      assetIds: [...new Set(draft.assetIds)],
      cveIds: cves.values,
      cweIds: cwes.values,
      status: draft.status,
      evidenceIds,
    },
  };
}

/**
 * The loaded evidence, followed by linked records older than the loaded pages,
 * so a linked record always stays visible and can be detached.
 */
function evidenceChoices(loaded: EvidenceSummary[], linkedIds: string[]): Array<Pick<EvidenceSummary, "id" | "title">> {
  const loadedIds = new Set(loaded.map((item) => item.id));
  const unloaded = [...new Set(linkedIds)].filter((id) => !loadedIds.has(id))
    .map((id) => ({ id, title: `Evidence ${id.slice(0, 8)}` }));
  return [...loaded, ...unloaded];
}

function sameIdentifiers(left: string[], right: string[]): boolean {
  const normalizedLeft = [...new Set(left)].sort();
  const normalizedRight = [...new Set(right)].sort();
  return normalizedLeft.length === normalizedRight.length
    && normalizedLeft.every((value, index) => value === normalizedRight[index]);
}

function findingEditMatches(value: ValidatedFindingEdit, finding: FindingSummary): boolean {
  return value.title === finding.title
    && value.description === finding.description
    && value.severity === finding.severity
    && value.severityRationale === finding.severityRationale
    && value.status === finding.status
    && sameIdentifiers(value.assetIds, finding.assetIds)
    && sameIdentifiers(value.evidenceIds, finding.evidenceIds)
    && sameIdentifiers(value.cveIds, finding.cveIds)
    && sameIdentifiers(value.cweIds, finding.cweIds);
}

export function FindingsPage() {
  const confirm = useConfirmation();
  const { clearFindingDraft, findingDraft, requestNebulaDraft } = useWorkbenchDrafts();
  const { assets, createFinding, engagement, evidence, evidenceHasMore = false, findings, loadMoreEvidence, reports, resourceStatus, retryResource, updateFinding, updateReport } = useWorkspace();
  const unread = engagement && unreadState(resourceStatus, "findings");
  const [query, setQuery] = useState("");
  const [severity, setSeverity] = useState<"all" | FindingSummary["severity"]>("all");
  const [status, setStatus] = useState<"all" | FindingStatus>("all");
  const [routeSelected, setSelected] = useState<FindingSummary>();
  const { closeResource, missingResourceId, openResource } = useCanonicalResourceSelection("finding", findings, routeSelected, setSelected);
  const edit = useRevisionedResourceDraft(engagement?.id, routeSelected, findingEditDraft);
  const selected = edit.snapshot;
  const editDraft = edit.draft;
  const [adding, setAdding] = useState(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [candidateSeverity, setCandidateSeverity] = useState<FindingSummary["severity"]>("medium");
  const [severityRationale, setSeverityRationale] = useState("");
  const [assetIds, setAssetIds] = useState<string[]>([]);
  const [candidateEvidenceIds, setCandidateEvidenceIds] = useState<string[]>([]);
  const [cveText, setCveText] = useState("");
  const [cweText, setCweText] = useState("");
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string>();
  const [reportActionSaving, setFindingActionSaving] = useState(false);
  const findingActionSaving = reportActionSaving || edit.saving;
  const [findingActionError, setFindingActionError] = useState<string>();
  // Undefined until a report is preselected; empty when the selected one is no longer a draft.
  const [reportId, setReportId] = useState<string>();
  const visibleFindings = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return findings.filter((finding) => {
      if (severity !== "all" && finding.severity !== severity) return false;
      if (status !== "all" && finding.status !== status) return false;
      if (!needle) return true;
      return `${finding.title} ${finding.description} ${finding.cveIds.join(" ")} ${finding.cweIds.join(" ")}`.toLowerCase().includes(needle);
    });
  }, [findings, query, severity, status]);
  const attention = findings.filter((finding) => ["critical", "high"].includes(finding.severity)).length;
  const awaitingVerification = findings.filter((finding) => ["candidate", "validated"].includes(finding.status)).length;
  const remediated = findings.filter((finding) => ["remediated", "retest_passed"].includes(finding.status)).length;
  const advisoryLinked = findings.filter((finding) => finding.cveIds.length > 0).length;
  const activeFilters = Number(severity !== "all") + Number(status !== "all");
  const attachableEvidence = useMemo(
    () => evidenceChoices(evidence, [...(selected?.evidenceIds ?? []), ...(editDraft?.evidenceIds ?? [])]),
    [editDraft?.evidenceIds, evidence, selected?.evidenceIds],
  );
  const validatedEdit = useMemo(() => editDraft ? validateFindingEdit(editDraft) : {}, [editDraft]);
  const findingDirty = Boolean(selected && editDraft && (
    !validatedEdit.value || !findingEditMatches(validatedEdit.value, selected)
  ));
  const findingEditError = validatedEdit.error ?? edit.error ?? findingActionError;

  useEffect(() => {
    setReportId(undefined);
    setFindingActionError(undefined);
  }, [selected?.id]);

  // A refreshed list never moves the selection to another report: Add would then
  // put the finding in a report the operator did not choose.
  useEffect(() => {
    const drafts = reports.filter((report) => report.status !== "final");
    setReportId((current) => current === undefined ? drafts[0]?.id
      : drafts.some((report) => report.id === current) ? current : "");
  }, [reports, selected?.id]);

  const openCandidate = () => {
    setTitle("");
    setDescription("");
    setCandidateSeverity("medium");
    setSeverityRationale("");
    setAssetIds([]);
    setCandidateEvidenceIds([]);
    setCveText("");
    setCweText("");
    setFormError(undefined);
    setAdding(true);
  };

  useEffect(() => {
    if (!findingDraft || !engagement || findingDraft.engagementId !== engagement.id) return;
    setTitle(findingDraft.title);
    setDescription(findingDraft.description);
    setCandidateSeverity("info");
    setSeverityRationale("");
    setAssetIds([]);
    setCandidateEvidenceIds([findingDraft.evidenceId]);
    setCveText("");
    setCweText("");
    setFormError(undefined);
    setAdding(true);
    clearFindingDraft();
    void retryResource("evidence");
  }, [clearFindingDraft, engagement, findingDraft, retryResource]);

  const toggleAsset = (id: string) => {
    setAssetIds((current) => current.includes(id)
      ? current.filter((assetId) => assetId !== id)
      : [...current, id]);
  };

  const closeCandidate = () => {
    if (!saving) setAdding(false);
  };

  const submitCandidate = async (event: FormEvent) => {
    event.preventDefault();
    if (!engagement) {
      setFormError("Select or create a project before recording a finding.");
      return;
    }
    if (!title.trim()) {
      setFormError("A finding title is required.");
      return;
    }
    const cves = parseIdentifiers(cveText, /^CVE-\d{4}-\d{4,}$/, "CVE", "CVE-2026-1234");
    const cwes = parseIdentifiers(cweText, /^CWE-\d+$/, "CWE", "CWE-79");
    if (cves.error || cwes.error) {
      setFormError(cves.error ?? cwes.error);
      return;
    }
    setSaving(true);
    setFormError(undefined);
    try {
      await createFinding({
        engagementId: engagement.id,
        title: title.trim(),
        description: description.trim(),
        severity: candidateSeverity,
        severityRationale: severityRationale.trim(),
        assetIds,
        evidenceIds: candidateEvidenceIds,
        cveIds: cves.values,
        cweIds: cwes.values,
      });
      setQuery("");
      setSeverity("all");
      setStatus("all");
      setAdding(false);
    } catch (error) {
      void logCaughtDiagnostic("interface.findings_page.caught_failure_01", "A handled interface operation failed.", error, "findings_page");
      setFormError(error instanceof Error ? error.message : "Could not create the candidate finding.");
    } finally {
      setSaving(false);
    }
  };

  const allowDiscardFinding = async () => !findingActionSaving && (!findingDirty || confirm({
      title: "Discard finding changes?",
      message: "Changes to this finding have not been saved and cannot be recovered.",
      confirmLabel: "Discard changes",
      tone: "danger",
  }));

  const inspectFinding = async (finding: FindingSummary) => {
    if (selected?.id === finding.id) return;
    if (!await allowDiscardFinding()) return;
    edit.discard();
    openResource(finding);
    setSelected(finding);
    setReportId(reports.find((report) => report.status !== "final")?.id ?? "");
    setFindingActionError(undefined);
  };

  const closeFinding = async () => {
    if (!await allowDiscardFinding()) return;
    edit.discard();
    setSelected(undefined);
    closeResource();
    setFindingActionError(undefined);
  };

  const updateEditDraft = <K extends keyof FindingEditDraft,>(field: K, value: FindingEditDraft[K]) => {
    edit.update((current) => ({ ...current, [field]: value }));
    setFindingActionError(undefined);
  };

  const askNebulaAboutFinding = async () => {
    if (!selected) return;
    const context = editDraft ?? selected;
    requestNebulaDraft({
      text: `${context.title}\n\n${context.description || "No description recorded."}\n\nSeverity: ${context.severity}\nStatus: ${context.status.replaceAll("_", " ")}`,
      sourceKind: "finding",
      sourceId: selected.id,
      sourceLabel: context.title,
    });
  };

  const saveFinding = async () => {
    if (!selected || !validatedEdit.value || !findingDirty) return;
    const changes = validatedEdit.value;
    setFindingActionError(undefined);
    await edit.save(async (base) => {
      try {
        return await updateFinding(base.id, {
          title: changes.title,
          description: changes.description,
          severity: changes.severity,
          severityRationale: changes.severityRationale,
          assetIds: changes.assetIds,
          cveIds: changes.cveIds,
          cweIds: changes.cweIds,
          status: changes.status,
          evidenceIds: changes.evidenceIds,
          expectedRevision: base.revision,
        });
      } catch (error) {
        void logCaughtDiagnostic("interface.findings_page.caught_failure_02", "A handled interface operation failed.", error, "findings_page");
        // Another window saved it: opening the finding again must show that version.
        if (error instanceof ApiError && error.status === 409) retryResource("findings").catch(() => { /* diagnostic-expected: the list reports its own failed read. */ });
        throw error;
      }
    });
  };

  const addFindingToReport = async () => {
    if (!selected || !reportId) return;
    const report = reports.find((item) => item.id === reportId);
    if (!report || report.status === "final") return;
    setFindingActionSaving(true);
    setFindingActionError(undefined);
    try {
      await updateReport(report.id, {
        findingIds: [...new Set([...report.findingIds, selected.id])],
        expectedRevision: report.revision,
      });
    } catch (error) {
      void logCaughtDiagnostic("interface.findings_page.caught_failure_03", "A handled interface operation failed.", error, "findings_page");
      setFindingActionError(error instanceof Error ? error.message : "Could not add the finding to the report.");
    } finally {
      setFindingActionSaving(false);
    }
  };

  return (
    <div className="page findings-page">
      <PageHeader title="Findings" description="Validate, remediate, and retest evidence-backed risk." actions={<PageHeaderAction label="New finding" icon={<Plus size={16} />} disabled={!engagement} title={!engagement ? "Create a project first" : undefined} onClick={openCandidate} />} />
      {(attention + awaitingVerification + remediated + advisoryLinked > 0) && <section className="finding-summary-grid" aria-label="Finding lifecycle summary">
        <article><span className="summary-icon red"><ShieldAlert size={18} /></span><div><strong>{attention}</strong><small>Priority</small></div></article>
        <article><span className="summary-icon violet"><Bug size={18} /></span><div><strong>{awaitingVerification}</strong><small>To verify</small></div></article>
        <article><span className="summary-icon green"><CheckCircle2 size={18} /></span><div><strong>{remediated}</strong><small>Remediated</small></div></article>
        <article><span className="summary-icon orange"><Link2 size={18} /></span><div><strong>{advisoryLinked}</strong><small>CVE linked</small></div></article>
      </section>}
      <section className="panel data-panel">
        <header className="data-toolbar">
          <label className="search-field"><Search size={16} /><span className="sr-only">Search findings</span><input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search title, CVE, CWE…" /></label>
          <div className="toolbar-filters"><label><span>Severity</span><select aria-label="Filter findings by severity" value={severity} onChange={(event) => setSeverity(event.target.value as typeof severity)}><option value="all">All severities</option>{(["critical", "high", "medium", "low", "info"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label><label><span>Status</span><select aria-label="Filter findings by status" value={status} onChange={(event) => setStatus(event.target.value as typeof status)}><option value="all">All statuses</option>{(["candidate", "validated", "confirmed", "accepted_risk", "false_positive", "remediated", "retest_passed", "retest_failed"] as const).map((value) => <option value={value} key={value}>{value.replaceAll("_", " ")}</option>)}</select></label>{activeFilters > 0 && <button className="button quiet" type="button" onClick={() => { setSeverity("all"); setStatus("all"); }}>Clear {activeFilters}</button>}</div>
        </header>
        <div className="table-scroll" tabIndex={0} role="region" aria-label="Findings table"><table className="data-table findings-table"><thead><tr><th scope="col">Severity</th><th scope="col">Finding</th><th scope="col">Status</th><th scope="col">Assets</th><th scope="col">Evidence</th><th scope="col">Updated</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead><tbody>{visibleFindings.map((finding) => <tr key={finding.id}><td><span className={`severity-label ${finding.severity}`}><span />{finding.severity}</span></td><td><div className="finding-title"><strong>{finding.title}</strong><small>{finding.cveIds.length ? finding.cveIds.join(", ") : finding.cweIds.join(", ") || "No advisory identifier"}</small></div></td><td><span className={`lifecycle-badge ${finding.status}`}>{finding.status.replaceAll("_", " ")}</span></td><td>{finding.affectedAssetCount}</td><td>{finding.evidenceCount}</td><td>{new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(finding.updatedAt))}</td><td><IconAction icon={Pencil} label={`Edit ${finding.title}`} onClick={() => void inspectFinding(finding)} /></td></tr>)}{visibleFindings.length === 0 && <tr className="findings-empty-row"><td colSpan={7}>{unread ? <UnreadCollection name="findings" state={unread} /> : query || activeFilters
                ? "No findings match the current search and filters."
                : <StandardEmptyState compact icon={<ShieldAlert size={20} aria-hidden="true" />} title="No findings yet" explanation="Findings appear here as the assistant and your tools confirm evidence-backed risk." primaryAction={engagement ? <button className="button primary" type="button" onClick={openCandidate}><Plus size={15} aria-hidden="true" /> Record a finding</button> : undefined} />}</td></tr>}</tbody></table></div>
        <footer className="table-footer"><span>{visibleFindings.length} of {findings.length} findings</span></footer>
      </section>
      {missingResourceId && !unread && <div className="workspace-state-banner degraded" role="alert"><span><strong>Finding unavailable</strong><small>The linked finding was deleted, is inaccessible, or belongs to another project.</small></span><button className="button quiet" type="button" onClick={closeResource}>Return to findings</button></div>}
      {adding && <ModalSurface as="form" className="provider-dialog resource-dialog finding-create-dialog" labelledBy="finding-create-title" onClose={closeCandidate} onSubmit={(event) => void submitCandidate(event)}><header><div><small>Manual analyst entry</small><h2 id="finding-create-title">Create candidate finding</h2></div><button className="icon-button subtle" type="button" aria-label="Close candidate finding dialog" disabled={saving} onClick={closeCandidate}><X size={17} /></button></header><p className="provider-dialog-note">This records an unverified candidate only. It will not be treated as validated or confirmed until supporting evidence and independent verification are recorded.</p><label htmlFor="finding-create-name">Title</label><input id="finding-create-name" required data-autofocus maxLength={300} value={title} onChange={(event) => setTitle(event.target.value)} placeholder="Concise security observation" /><label htmlFor="finding-create-description">Description</label><textarea id="finding-create-description" rows={4} value={description} onChange={(event) => setDescription(event.target.value)} placeholder="What was observed, where, and why it matters" /><div className="resource-form-grid"><label>Severity<select value={candidateSeverity} onChange={(event) => setCandidateSeverity(event.target.value as FindingSummary["severity"])}>{(["critical", "high", "medium", "low", "info"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label><label>Lifecycle status<input value="Candidate (unverified)" readOnly aria-readonly="true" /></label></div><label>Severity rationale<textarea rows={3} value={severityRationale} onChange={(event) => setSeverityRationale(event.target.value)} placeholder="Explain impact and likelihood" /></label><fieldset className="resource-checklist"><legend>Affected assets</legend>{assets.length ? assets.map((asset) => <label key={asset.id}><input type="checkbox" checked={assetIds.includes(asset.id)} onChange={() => toggleAsset(asset.id)} /><span>{asset.displayName}</span></label>) : <p>No assets have been added to this project. You can create the candidate without one and link an asset later.</p>}</fieldset><div className="resource-form-grid"><label>CVE identifiers<input value={cveText} onChange={(event) => setCveText(event.target.value)} placeholder="CVE-2026-1234, …" autoCapitalize="characters" spellCheck={false} /></label><label>CWE identifiers<input value={cweText} onChange={(event) => setCweText(event.target.value)} placeholder="CWE-79, …" autoCapitalize="characters" spellCheck={false} /></label></div>{formError && <DiagnosticErrorNotice error={formError} fallback="The form could not be saved." compact />}<footer><button className="button secondary" type="button" disabled={saving} onClick={closeCandidate}>Cancel</button><button className="button primary" type="submit" disabled={saving || !title.trim()}>{saving ? "Creating…" : "Create candidate"}</button></footer></ModalSurface>}
      {selected && editDraft && <aside className="resource-inspector finding-dialog" role="complementary" aria-labelledby="finding-detail-title">
        <header>
          <div><small>{selected.severity} · {selected.status.replaceAll("_", " ")} · revision {selected.revision}</small><h2 id="finding-detail-title">{selected.title}</h2></div>
          <button className="icon-button subtle" type="button" aria-label="Close finding details" disabled={findingActionSaving} onClick={() => void closeFinding()}><X size={17} /></button>
        </header>
        <div className="finding-inline-actions"><button className="button secondary" type="button" disabled={findingActionSaving} onClick={() => void askNebulaAboutFinding()}><MessageSquareQuote size={14} /> Ask Nebula</button></div>
        <dl className="resource-details"><div><dt>Affected assets</dt><dd>{editDraft.assetIds.length}</dd></div><div><dt>Evidence records</dt><dd>{editDraft.evidenceIds.length}</dd></div><div><dt>Verifier</dt><dd>{selected.verifierId || "Not independently verified"}</dd></div><div><dt>Verified</dt><dd>{selected.verifiedAt ? new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(selected.verifiedAt)) : "Not yet"}</dd></div></dl>
        {engagement && <ResourceRelationsPanel resource={{ projectId: engagement.id, kind: "finding", id: selected.id, revision: selected.revision }} actionAdapters={{ ask_nebula: askNebulaAboutFinding, add_to_report: addFindingToReport }} />}
        <form className="finding-edit-form" onSubmit={(event) => { event.preventDefault(); void saveFinding(); }}>
          <fieldset className="finding-edit-fields" disabled={findingActionSaving}>
            <legend className="sr-only">Editable finding fields</legend>
            <label>Title<input required maxLength={300} value={editDraft.title} onChange={(event) => updateEditDraft("title", event.target.value)} /></label>
            <label>Description<textarea rows={4} value={editDraft.description} placeholder="What was observed, where, and why it matters" onChange={(event) => updateEditDraft("description", event.target.value)} /></label>
            <div className="resource-form-grid">
              <label>Severity<select value={editDraft.severity} onChange={(event) => updateEditDraft("severity", event.target.value as FindingSummary["severity"])}>{(["critical", "high", "medium", "low", "info"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
              <label>Lifecycle status<select aria-label="Finding lifecycle status" value={editDraft.status} onChange={(event) => updateEditDraft("status", event.target.value as FindingStatus)}>{editableFindingStatuses.map((value) => <option value={value} key={value}>{value.replaceAll("_", " ")}</option>)}{selected.status === "confirmed" && <option value="confirmed">confirmed</option>}</select></label>
            </div>
            <p className="finding-edit-note">Independent confirmation remains a verification workflow because it requires verifier attribution.</p>
            <label>Severity rationale<textarea rows={3} value={editDraft.severityRationale} placeholder="Explain impact and likelihood" onChange={(event) => updateEditDraft("severityRationale", event.target.value)} /></label>
            <fieldset className="resource-checklist finding-link-checklist"><legend>Affected assets</legend>{assets.length ? assets.map((asset) => <label key={asset.id}><input type="checkbox" checked={editDraft.assetIds.includes(asset.id)} onChange={(event) => updateEditDraft("assetIds", event.target.checked ? [...new Set([...editDraft.assetIds, asset.id])] : editDraft.assetIds.filter((id) => id !== asset.id))} /><span>{asset.displayName}</span></label>) : <p>{unreadState(resourceStatus, "assets") === "loading" ? "Loading assets…" : "No assets have been added to this project."}</p>}</fieldset>
            <div className="resource-form-grid finding-identifier-grid">
              <label>CVE identifiers<input value={editDraft.cveText} onChange={(event) => updateEditDraft("cveText", event.target.value)} placeholder="CVE-2026-1234, …" autoCapitalize="characters" spellCheck={false} /></label>
              <label>CWE identifiers<input value={editDraft.cweText} onChange={(event) => updateEditDraft("cweText", event.target.value)} placeholder="CWE-79, …" autoCapitalize="characters" spellCheck={false} /></label>
            </div>
            <fieldset className="resource-checklist finding-link-checklist"><legend><Paperclip size={13} /> Attached evidence</legend>{attachableEvidence.length ? attachableEvidence.map((item) => <label key={item.id}><input type="checkbox" checked={editDraft.evidenceIds.includes(item.id)} onChange={(event) => updateEditDraft("evidenceIds", event.target.checked ? [...new Set([...editDraft.evidenceIds, item.id])] : editDraft.evidenceIds.filter((id) => id !== item.id))} /><span>{item.title}</span></label>) : <p>{unreadState(resourceStatus, "evidence") === "loading" ? "Loading evidence…" : "No evidence is available yet. Preserve a file or terminal screenshot first."}</p>}{evidenceHasMore && loadMoreEvidence && <button className="button quiet" type="button" onClick={() => void loadMoreEvidence().catch((loadError: unknown) => { void logCaughtDiagnostic("interface.findings.load_more_evidence_failed", "Older evidence could not be loaded for linking.", loadError, "findings"); })}>Load older evidence</button>}</fieldset>
          </fieldset>
          {findingEditError && <DiagnosticErrorNotice error={findingEditError} fallback="The finding could not be updated." compact />}
          <footer className="finding-edit-footer"><span aria-live="polite">{findingActionSaving ? "Saving…" : findingDirty ? "Unsaved changes" : `Saved · revision ${selected.revision}`}</span><button className="button primary" type="submit" disabled={findingActionSaving || !findingDirty || !validatedEdit.value}>{findingActionSaving ? <LoaderCircle className="spin" size={14} /> : <Save size={14} />} {findingActionSaving ? "Saving…" : "Save finding"}</button></footer>
        </form>
        <section><h3><FilePlus2 size={14} /> Add to report</h3>{reports.some((report) => report.status !== "final") ? <div className="finding-report-action"><select aria-label="Report for finding" value={reportId ?? ""} onChange={(event) => setReportId(event.target.value)}>{!reportId && <option value="" disabled>Choose a report</option>}{reports.filter((report) => report.status !== "final").map((report) => <option value={report.id} key={report.id}>{report.title}</option>)}</select><button className="button secondary" type="button" disabled={!reportId || findingActionSaving || reports.find((report) => report.id === reportId)?.findingIds.includes(selected.id)} onClick={() => void addFindingToReport()}>Add</button></div> : <p>Create a draft report to include this finding.</p>}</section>
      </aside>}
    </div>
  );
}
