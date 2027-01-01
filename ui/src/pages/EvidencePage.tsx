import { IconAction } from "../components/IconAction";
import { Eye, Download } from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { useParams } from "react-router-dom";
import { FileCode2, FileSearch, Image, LoaderCircle, LockKeyhole, Search, Upload, X } from "lucide-react";
import type { EvidenceSummary } from "../api/types";
import { PageHeader, PageHeaderAction } from "../components/PageHeader";
import { ModalSurface } from "../components/DialogSystem";
import { StandardEmptyState } from "../components/SurfacePrimitives";
import { UnreadCollection, unreadState } from "../components/UnreadCollection";
import { useWorkspace } from "../state/WorkspaceContext";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { useCanonicalResourceSelection } from "../hooks/useCanonicalResourceSelection";
import { ResourceRelationsPanel } from "../components/ResourceRelationsPanel";

const MAX_EVIDENCE_BYTES = 25 * 1024 * 1024;

function encodeBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000) binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  return btoa(binary);
}

function formatSize(value?: number): string {
  if (value === undefined) return "Unknown size";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

function evidenceIcon(item: EvidenceSummary) {
  const type = `${item.evidenceType} ${item.metadata.mediaType ?? ""}`.toLowerCase();
  if (type.includes("image")) return Image;
  if (type.includes("http") || type.includes("har")) return FileSearch;
  return FileCode2;
}

export function EvidencePage() {
  const { activeOperator, api, assets, engagement, evidence, evidenceHasMore = false, findings, loadMoreEvidence, operatorProfiles, resourceStatus, uploadEvidence } = useWorkspace();
  const unread = engagement && unreadState(resourceStatus, "evidence");
  const { resourceId } = useParams();
  const [query, setQuery] = useState("");
  const [adding, setAdding] = useState(false);
  const [file, setFile] = useState<File>();
  const [title, setTitle] = useState("");
  const [evidenceType, setEvidenceType] = useState("operator_upload");
  const [description, setDescription] = useState("");
  const [findingId, setFindingId] = useState("");
  const [assetIds, setAssetIds] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [message, setMessage] = useState<string>();
  const [busyId, setBusyId] = useState<string>();
  const [selected, setSelected] = useState<EvidenceSummary>();
  const [loadingMore, setLoadingMore] = useState(false);
  // A linked record can be older than the pages loaded so far; Core reads it on its own.
  const [linked, setLinked] = useState<EvidenceSummary>();
  const [lookingUp, setLookingUp] = useState<string>();
  const items = useMemo(() => linked && linked.engagementId === engagement?.id && !evidence.some((item) => item.id === linked.id)
    ? [...evidence, linked]
    : evidence, [engagement?.id, evidence, linked]);
  useEffect(() => {
    if (!api || !engagement || !resourceId || linked?.id === resourceId || evidence.some((item) => item.id === resourceId)) return;
    let active = true;
    setLookingUp(resourceId);
    void api.getEvidence(resourceId).then((found) => {
      if (active && found.engagementId === engagement.id) setLinked(found);
    }, () => {
      // diagnostic-expected: the client recorded this read; a missing or other-project record shows "Evidence unavailable".
    }).finally(() => { if (active) setLookingUp(undefined); });
    return () => { active = false; };
  }, [api, engagement, evidence, linked?.id, resourceId]);
  const { closeResource, missingResourceId, openResource } = useCanonicalResourceSelection("evidence", items, selected, setSelected, { followUpdates: true });
  const loadMore = async () => {
    if (!loadMoreEvidence) return;
    setLoadingMore(true);
    try {
      await loadMoreEvidence();
    } catch (loadError) {
      void logCaughtDiagnostic("interface.evidence.load_more_failed", "Older evidence could not be loaded.", loadError, "evidence");
      setError(loadError instanceof Error ? loadError.message : "Could not load older evidence.");
    } finally {
      setLoadingMore(false);
    }
  };
  const operatorLabel = (value?: string) => value
    ? operatorProfiles.find((profile) => profile.id === value)?.displayName ?? value
    : "Unattributed";
  const visibleItems = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return needle ? items.filter((item) => `${item.title} ${item.description} ${item.evidenceType} ${item.sha256 ?? ""} ${item.metadata.filename ?? ""} ${item.metadata.source ?? ""} ${operatorLabel(item.capturedBy)}`.toLowerCase().includes(needle)) : items;
  }, [items, operatorProfiles, query]);

  const closeUpload = () => {
    if (saving) return;
    setAdding(false);
    setFile(undefined);
    setTitle("");
    setEvidenceType("operator_upload");
    setDescription("");
    setFindingId("");
    setAssetIds([]);
    setError(undefined);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!file || !engagement) return;
    if (file.size > MAX_EVIDENCE_BYTES) {
      setError(`${file.name} is larger than the 25 MB evidence limit.`);
      return;
    }
    setSaving(true);
    setError(undefined);
    setMessage(`Reading ${file.name}…`);
    try {
      const contentBase64 = encodeBase64(await file.arrayBuffer());
      setMessage(`Hashing and storing ${file.name}…`);
      await uploadEvidence({ engagementId: engagement.id, filename: file.name, title, evidenceType, contentBase64, mediaType: file.type || undefined, description, source: "operator_upload", findingId: findingId || undefined, assetIds, capturedBy: activeOperator?.id });
      setQuery("");
      setMessage(`${file.name} was stored and verified.`);
      closeUpload();
    } catch (uploadError) {
      void logCaughtDiagnostic("interface.evidence_page.caught_failure_01", "A handled interface operation failed.", uploadError, "evidence_page");
      setMessage(undefined);
      setError(uploadError instanceof Error ? uploadError.message : "Could not upload the evidence artifact.");
    } finally {
      setSaving(false);
    }
  };

  const download = async (item: EvidenceSummary) => {
    if (!api || !item.artifactId) return;
    setBusyId(item.id);
    setError(undefined);
    try {
      const blob = await api.getArtifactContent(item.artifactId);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = item.metadata.filename || item.title;
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch (downloadError) {
      void logCaughtDiagnostic("interface.evidence_page.caught_failure_02", "A handled interface operation failed.", downloadError, "evidence_page");
      setError(downloadError instanceof Error ? downloadError.message : "Could not download the evidence artifact.");
    } finally {
      setBusyId(undefined);
    }
  };

  return (
    <div className="page evidence-page">
      <PageHeader title="Evidence" description="Original files, their sources, and their hashes." actions={<PageHeaderAction label="Add evidence" icon={<Upload size={16} />} disabled={!engagement} onClick={() => { setError(undefined); setAdding(true); }} />} />
      <div className="evidence-callout callout"><LockKeyhole size={18} /><div><strong>Immutable originals</strong><p>Stored by hash and never rendered inline.</p></div><span>SHA-256</span></div>
      {message && <div className="knowledge-status" role="status">{saving && <LoaderCircle className="spin" size={15} />}{message}</div>}
      {error && <DiagnosticErrorNotice error={error} fallback="The evidence operation could not be completed." />}
      <section className="panel data-panel evidence-panel" aria-labelledby="evidence-items-heading">
        <h2 id="evidence-items-heading" className="sr-only">Evidence artifacts</h2>
        <header className="data-toolbar"><label className="search-field"><Search size={16} /><span className="sr-only">Search evidence</span><input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search artifact, hash, source…" /></label><span className="toolbar-summary">{!unread && <>{visibleItems.length} artifact{visibleItems.length === 1 ? "" : "s"}{evidenceHasMore ? " loaded" : ""}</>}</span></header>
        <div className="artifact-grid">{visibleItems.map((item) => { const Icon = evidenceIcon(item); return <article className="artifact-card" key={item.id} aria-current={selected?.id === item.id ? "true" : undefined}><div className="artifact-preview"><Icon size={31} strokeWidth={1.4} /><span>{item.evidenceType.replaceAll("_", " ")}</span></div><div className="artifact-body"><h3 title={item.title}>{item.title}</h3><p>{formatSize(item.metadata.size)} · <code>{item.sha256 ? `${item.sha256.slice(0, 10)}…` : "hash unavailable"}</code></p><dl><div><dt>Captured by</dt><dd>{operatorLabel(item.capturedBy)}</dd></div><div><dt>Assets</dt><dd>{item.assetIds.length || "Not linked"}</dd></div></dl></div><footer><span><LockKeyhole size={13} /> {item.sha256 ? "Hash recorded" : "Metadata only"}</span><span className="artifact-actions"><IconAction icon={Eye} label="Inspect" title={`Inspect ${item.title}`} onClick={() => openResource(item)} /><IconAction icon={busyId === item.id ? LoaderCircle : Download} label={busyId === item.id ? "Downloading…" : "Download"} title={`Download ${item.title}`} disabled={!item.artifactId || busyId === item.id} onClick={() => void download(item)} /></span></footer></article>; })}{visibleItems.length === 0 && (unread ? <UnreadCollection name="evidence" state={unread} /> : <StandardEmptyState compact icon={<LockKeyhole size={23} />} title={query ? "No matching evidence" : "No evidence loaded"} explanation={query ? evidenceHasMore ? "Search covers loaded artifacts. Load older evidence to search further." : "Try another artifact name, source, or hash." : "Upload an artifact to create an immutable evidence record."} />)}</div>
        {evidenceHasMore && <div className="evidence-load-more"><button className="button quiet" type="button" disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore ? <LoaderCircle size={15} aria-hidden="true" /> : null}{loadingMore ? "Loading…" : "Load older evidence"}</button></div>}
      </section>
      {missingResourceId && !unread && lookingUp !== missingResourceId && <div className="workspace-state-banner degraded" role="alert"><span><strong>Evidence unavailable</strong><small>The linked evidence was deleted, is inaccessible, or belongs to another project.</small></span><button className="button quiet" type="button" onClick={closeResource}>Return to evidence</button></div>}
      {selected && <aside className="resource-inspector" role="complementary" aria-labelledby="evidence-detail-title"><header><div><small>{selected.evidenceType.replaceAll("_", " ")}</small><h2 id="evidence-detail-title">{selected.title}</h2></div><button className="icon-button subtle" type="button" aria-label="Close evidence details" onClick={closeResource}><X size={17} /></button></header><p className="resource-description">{selected.description || "No description recorded."}</p><dl className="resource-details"><div><dt>SHA-256</dt><dd><code>{selected.sha256 || "Not recorded"}</code></dd></div><div><dt>Captured by</dt><dd>{operatorLabel(selected.capturedBy)}</dd></div><div><dt>Captured</dt><dd>{new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(new Date(selected.capturedAt))}</dd></div><div><dt>Size</dt><dd>{formatSize(selected.metadata.size)}</dd></div><div><dt>Assets</dt><dd>{selected.assetIds.length || "Not linked"}</dd></div></dl>{engagement && <ResourceRelationsPanel resource={{ projectId: engagement.id, kind: "evidence", id: selected.id }} actionAdapters={selected.artifactId ? { download: () => download(selected) } : undefined} />}{selected.artifactId && <div className="inspector-actions"><button className="button primary full" type="button" disabled={busyId === selected.id} onClick={() => void download(selected)}>{busyId === selected.id ? "Downloading…" : "Download original"}</button></div>}</aside>}
      {adding && <ModalSurface as="form" className="provider-dialog resource-dialog" labelledBy="evidence-dialog-title" onClose={closeUpload} onSubmit={(event) => void submit(event)}><header><div><small>Immutable artifact</small><h2 id="evidence-dialog-title">Add evidence</h2></div><button className="icon-button subtle" type="button" aria-label="Close evidence dialog" onClick={closeUpload}><X size={17} /></button></header><label>File<input required type="file" onChange={(event) => { const selected = event.target.files?.[0]; setFile(selected); if (selected && !title) setTitle(selected.name); }} /></label><label>Title<input required value={title} onChange={(event) => setTitle(event.target.value)} /></label><label>Evidence type<select value={evidenceType} onChange={(event) => setEvidenceType(event.target.value)}><option value="operator_upload">Operator upload</option><option value="scanner_output">Scanner output</option><option value="http_exchange">HTTP exchange</option><option value="certificate">Certificate</option><option value="image">Image</option><option value="other">Other</option></select></label><label>Description<textarea rows={3} value={description} onChange={(event) => setDescription(event.target.value)} /></label><label>Finding<select value={findingId} onChange={(event) => setFindingId(event.target.value)}><option value="">Not linked</option>{findings.map((finding) => <option value={finding.id} key={finding.id}>{finding.title}</option>)}</select></label><fieldset className="resource-checklist"><legend>Linked assets</legend>{assets.length ? assets.map((asset) => <label key={asset.id}><input type="checkbox" checked={assetIds.includes(asset.id)} onChange={(event) => setAssetIds(event.target.checked ? [...assetIds, asset.id] : assetIds.filter((id) => id !== asset.id))} />{asset.displayName}</label>) : <p>{unreadState(resourceStatus, "assets") === "loading" ? "Loading assets…" : "No assets available."}</p>}</fieldset><p className="provider-dialog-note">{activeOperator ? `Captured by ${activeOperator.displayName}.` : "No active operator profile; this upload will be stored without operator attribution. You can create one in Settings."}</p>{file && file.size > MAX_EVIDENCE_BYTES && <p className="form-error" role="alert">The selected file exceeds 25 MB.</p>}{error && <DiagnosticErrorNotice error={error} fallback="The evidence could not be stored." compact />}<footer><button className="button secondary" type="button" onClick={closeUpload}>Cancel</button><button className="button primary" type="submit" disabled={saving || !file || file.size > MAX_EVIDENCE_BYTES}>{saving ? "Uploading…" : "Store evidence"}</button></footer></ModalSurface>}
    </div>
  );
}
