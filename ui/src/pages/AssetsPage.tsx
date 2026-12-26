import { IconAction } from "../components/IconAction";
import { Eye } from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Network, Plus, Search, Server, X } from "lucide-react";
import type { AssetSummary } from "../api/types";
import { readWhenProjectReady } from "../api/projectRuntime";
import { PageHeader, PageHeaderAction } from "../components/PageHeader";
import { ModalSurface } from "../components/DialogSystem";
import { useWorkspace } from "../state/WorkspaceContext";
import { UnreadCollection, unreadState } from "../components/UnreadCollection";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { useCanonicalResourceSelection } from "../hooks/useCanonicalResourceSelection";
import { ResourceRelationsPanel } from "../components/ResourceRelationsPanel";

export function AssetsPage() {
  const { addAsset, api, assets, engagement, findings, resourceStatus } = useWorkspace();
  const unread = engagement && unreadState(resourceStatus, "assets");
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<"all" | AssetSummary["kind"]>("all");
  const [exposure, setExposure] = useState<"all" | AssetSummary["exposure"]>("all");
  const [selected, setSelected] = useState<AssetSummary>();
  const { closeResource, missingResourceId, openResource } = useCanonicalResourceSelection("asset", assets, selected, setSelected, { followUpdates: true });
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [assetKind, setAssetKind] = useState<AssetSummary["kind"]>("host");
  const [address, setAddress] = useState("");
  const [hostname, setHostname] = useState("");
  const [criticality, setCriticality] = useState<AssetSummary["criticality"]>("medium");
  const [assetExposure, setAssetExposure] = useState<AssetSummary["exposure"]>("unknown");
  const [tags, setTags] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const visibleAssets = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return assets.filter((asset) => {
      if (kind !== "all" && asset.kind !== kind) return false;
      if (exposure !== "all" && asset.exposure !== exposure) return false;
      if (!needle) return true;
      return `${asset.displayName} ${asset.address ?? ""} ${asset.hostname ?? ""} ${asset.tags.join(" ")}`.toLowerCase().includes(needle);
    });
  }, [assets, exposure, kind, query]);
  const projectId = engagement?.id;
  const [services, setServices] = useState<{ projectId: string; counts: Map<string, number> }>();
  // Read again with the assets: an import or a refresh can add both.
  useEffect(() => {
    if (!api || !projectId) return;
    const controller = new AbortController();
    void readWhenProjectReady(api.projectRuntime, () => api.countAssetServices(projectId, controller.signal), controller.signal)
      .then((counts) => { if (!controller.signal.aborted) setServices({ projectId, counts }); })
      .catch((caught) => {
        if (!controller.signal.aborted) void logCaughtDiagnostic("interface.assets_page.services_failed", "The services of this project's assets could not be read.", caught, "assets_page");
      });
    return () => controller.abort();
  }, [api, assets, projectId]);
  const counts = services && services.projectId === projectId ? services.counts : undefined;
  const servicesOf = (asset: AssetSummary) => counts ? counts.get(asset.id) ?? 0 : asset.serviceCount;
  const servicesKnown = assets.some((asset) => servicesOf(asset) !== undefined);
  const serviceCount = assets.reduce((total, asset) => total + (servicesOf(asset) ?? 0), 0);
  const findingCount = (assetId: string) => findings.filter((finding) => finding.assetIds.includes(assetId)).length;
  const withFindings = assets.filter((asset) => findingCount(asset.id) > 0).length;

  const closeAssetDialog = () => {
    if (!saving) setAdding(false);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!engagement) return;
    setSaving(true);
    setError(undefined);
    try {
      await addAsset({
        engagementId: engagement.id,
        name: name.trim(),
        kind: assetKind,
        address: address || undefined,
        hostname: hostname || undefined,
        criticality,
        exposure: assetExposure,
        tags: tags.split(",").map((tag) => tag.trim()).filter(Boolean),
      });
      setQuery("");
      setKind("all");
      setExposure("all");
      setAdding(false);
      setName("");
      setAddress("");
      setHostname("");
      setTags("");
    } catch (createError) {
      void logCaughtDiagnostic("interface.assets_page.caught_failure_01", "A handled interface operation failed.", createError, "assets_page");
      setError(createError instanceof Error ? createError.message : "Could not add the asset.");
    } finally {
      setSaving(false);
    }
  };

  const activeFilters = Number(kind !== "all") + Number(exposure !== "all");
  return (
    <div className="page assets-page">
      <PageHeader
        title="Assets"
        description="Assets in scope and their observed exposure."
        actions={<PageHeaderAction label="Add asset" icon={<Plus size={16} />} disabled={!engagement} onClick={() => { setError(undefined); setAdding(true); }} />}
      />
      <section className="summary-strip summary-strip-three" aria-label="Asset totals">
        <div><span className="summary-icon blue"><Network size={18} /></span><span><strong>{unread && !assets.length ? "—" : assets.length}</strong><small>Assets</small></span></div>
        <div><span className="summary-icon violet"><Server size={18} /></span><span><strong>{servicesKnown ? serviceCount : "—"}</strong><small>Services</small></span></div>
        <div><span className="summary-icon red"><span className="status-dot critical" /></span><span><strong>{!withFindings && (unread || (engagement && unreadState(resourceStatus, "findings"))) ? "—" : withFindings}</strong><small>With findings</small></span></div>
      </section>

      <section className="panel data-panel">
        <header className="data-toolbar">
          <label className="search-field"><Search size={16} /><span className="sr-only">Search assets</span><input type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search host, domain, IP, tag…" /></label>
          <div className="toolbar-filters">
            <label><span>Kind</span><select aria-label="Filter assets by kind" value={kind} onChange={(event) => setKind(event.target.value as typeof kind)}><option value="all">All kinds</option>{(["host", "domain", "url", "cloud", "repository", "other"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
            <label><span>Exposure</span><select aria-label="Filter assets by exposure" value={exposure} onChange={(event) => setExposure(event.target.value as typeof exposure)}><option value="all">All exposure</option>{(["external", "internal", "unknown"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label>
            {activeFilters > 0 && <button className="button quiet" type="button" onClick={() => { setKind("all"); setExposure("all"); }}>Clear {activeFilters}</button>}
          </div>
        </header>
        <div className="table-scroll" tabIndex={0} role="region" aria-label="Assets table">
          <table className="data-table assets-table">
            <thead><tr><th scope="col">Asset</th><th scope="col">Exposure</th><th scope="col">Criticality</th><th scope="col">Services</th><th scope="col">Findings</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
            <tbody>
              {visibleAssets.map((asset) => { const linkedFindingCount = findingCount(asset.id); return <tr key={asset.id}><td><div className="asset-name"><span><Server size={16} /></span><div><strong>{asset.displayName}</strong><small>{asset.kind} · {engagement?.name ?? "project"}</small></div></div></td><td><span className={`exposure-badge ${asset.exposure}`}>{asset.exposure}</span></td><td><span className={`severity-label ${asset.criticality}`}><span />{asset.criticality}</span></td><td><strong>{servicesOf(asset) ?? "—"}</strong></td><td>{linkedFindingCount > 0 ? <span className="finding-count">{linkedFindingCount}</span> : "—"}</td><td><IconAction icon={Eye} label="Inspect" title={`Inspect ${asset.displayName}`} onClick={() => openResource(asset)} /></td></tr>; })}
              {visibleAssets.length === 0 && <tr><td colSpan={6}>{unread ? <UnreadCollection name="assets" state={unread} /> : query || activeFilters ? "No assets match the current search and filters." : "No assets have been recorded for this project."}</td></tr>}
            </tbody>
          </table>
        </div>
        <footer className="table-footer"><span>{visibleAssets.length} of {assets.length} assets</span></footer>
      </section>

      {adding && <ModalSurface as="form" className="provider-dialog resource-dialog" labelledBy="asset-dialog-title" onClose={closeAssetDialog} onSubmit={(event) => void submit(event)}><header><div><small>Project asset</small><h2 id="asset-dialog-title">Add asset</h2></div><button className="icon-button subtle" type="button" aria-label="Close asset dialog" disabled={saving} onClick={closeAssetDialog}><X size={17} /></button></header><label>Name<input required autoFocus value={name} onChange={(event) => setName(event.target.value)} /></label><label>Kind<select value={assetKind} onChange={(event) => setAssetKind(event.target.value as AssetSummary["kind"])}>{(["host", "domain", "url", "cloud", "repository", "other"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label><div className="resource-form-grid"><label>Address<input value={address} placeholder="IP, CIDR, or URL" onChange={(event) => setAddress(event.target.value)} /></label><label>Hostname<input value={hostname} onChange={(event) => setHostname(event.target.value)} /></label><label>Criticality<select value={criticality} onChange={(event) => setCriticality(event.target.value as AssetSummary["criticality"])}>{(["critical", "high", "medium", "low", "info"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label><label>Exposure<select value={assetExposure} onChange={(event) => setAssetExposure(event.target.value as AssetSummary["exposure"])}>{(["unknown", "external", "internal"] as const).map((value) => <option value={value} key={value}>{value}</option>)}</select></label></div><label>Tags<input value={tags} placeholder="production, api (comma-separated)" onChange={(event) => setTags(event.target.value)} /></label>{error && <DiagnosticErrorNotice error={error} fallback="The asset could not be added." compact />}<footer><button className="button secondary" type="button" disabled={saving} onClick={closeAssetDialog}>Cancel</button><button className="button primary" type="submit" disabled={saving || !name.trim()}>{saving ? "Adding…" : "Add asset"}</button></footer></ModalSurface>}

      {missingResourceId && !unread && <div className="workspace-state-banner degraded" role="alert"><span><strong>Asset unavailable</strong><small>The linked asset was deleted, is inaccessible, or belongs to another project.</small></span><button className="button quiet" type="button" onClick={closeResource}>Return to assets</button></div>}
      {selected && <aside className="resource-inspector" role="complementary" aria-labelledby="asset-detail-title"><header><div><small>{selected.kind} · {selected.exposure}</small><h2 id="asset-detail-title">{selected.displayName}</h2></div><button className="icon-button subtle" type="button" aria-label="Close asset details" onClick={closeResource}><X size={17} /></button></header><dl className="resource-details"><div><dt>Address</dt><dd>{selected.address || "Not recorded"}</dd></div><div><dt>Hostname</dt><dd>{selected.hostname || "Not recorded"}</dd></div><div><dt>Criticality</dt><dd>{selected.criticality}</dd></div><div><dt>Services</dt><dd>{servicesOf(selected) ?? "—"}</dd></div><div><dt>Findings</dt><dd>{findingCount(selected.id)}</dd></div></dl><div className="scope-chip-list">{selected.tags.length ? selected.tags.map((tag) => <span key={tag}>{tag}</span>) : <span>No tags</span>}</div>{engagement && <ResourceRelationsPanel resource={{ projectId: engagement.id, kind: "asset", id: selected.id }} />}</aside>}
    </div>
  );
}
