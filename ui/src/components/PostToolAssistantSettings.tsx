import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Check, Cpu, LoaderCircle, RefreshCw } from "lucide-react";
import {notifyProjectDataChanged, PROJECT_DATA_CHANGED_EVENT, type ProjectDataChange} from "../api/projectDataEvents";
import { readWhenProjectReady } from "../api/projectRuntime";
import type { ApiClient } from "../api/client";
import type { HarnessProfile, PostToolAssistantConfig, ProviderHealth } from "../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { announceSettingsSaved } from "./SettingsSaveFeedback";

interface Props {
  api?: ApiClient;
  engagementId?: string;
  providers: ProviderHealth[];
  previewMode?: boolean;
}

const EMPTY: PostToolAssistantConfig = {
  suggestNextSteps: false,
  takeNotes: false,
  backendKind: "provider",
  cloudConfirmed: false,
};

function backendValue(config: PostToolAssistantConfig): string {
  const id = config.backendKind === "harness" ? config.harnessProfileId : config.providerId;
  return id ? `${config.backendKind}:${id}` : "";
}

function providerModels(provider: ProviderHealth): string[] {
  return [...new Set([
    ...(provider.effectiveDefaultModel ? [provider.effectiveDefaultModel] : []),
    ...(provider.defaultModel ? [provider.defaultModel] : []),
    ...(provider.availableModels ?? []),
    ...provider.models,
    ...provider.modelAllowlist,
  ])];
}

function harnessModels(harness: HarnessProfile): string[] {
  return [...new Set([...(harness.defaultModel ? [harness.defaultModel] : []), ...harness.models])];
}

export function PostToolAssistantSettings({ api, engagementId, providers, previewMode = false }: Props) {
  const [config, setConfig] = useState<PostToolAssistantConfig>(EMPTY);
  const [harnesses, setHarnesses] = useState<HarnessProfile[]>([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [reloadVersion, setReloadVersion] = useState(0);
  const [externallyChanged, setExternallyChanged] = useState(false);
  const [loadedProject, setLoadedProject] = useState<string>();
  const projectRef = useRef(engagementId);
  projectRef.current = engagementId;

  useEffect(() => {
    let active = true;
    if (!api || !engagementId) return () => { active = false; };
    const controller = new AbortController();
    setLoading(true);
    // While the project's worker starts, stay loading and read again when it answers.
    void Promise.all([readWhenProjectReady(api.projectRuntime, () => api.getPostToolAssistant(engagementId), controller.signal), api.listHarnesses()])
      .then(([nextConfig, nextHarnesses]) => {
        if (!active) return;
        setConfig(nextConfig);
        setLoadedProject(engagementId);
        setExternallyChanged(false);
        setHarnesses(nextHarnesses);
        setError(undefined);
      })
      .catch((caught) => {
        if (!active) return; // diagnostic-expected: another project or reload superseded this read.
        void logCaughtDiagnostic("interface.post_tool_assistant_settings.load_failed", "Post-tool assistant settings could not be loaded.", caught, "post_tool_assistant_settings");
        setError(caught instanceof Error ? caught.message : "Tool follow-up settings are unavailable.");
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; controller.abort(); };
  }, [api, engagementId, reloadVersion]);

  useEffect(() => {
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<ProjectDataChange>).detail;
      if (detail?.projectId === engagementId && detail.resource === "post-tool-settings") setExternallyChanged(true);
    };
    window.addEventListener(PROJECT_DATA_CHANGED_EVENT, changed);
    return () => window.removeEventListener(PROJECT_DATA_CHANGED_EVENT, changed);
  }, [engagementId]);

  const enabledProviders = providers.filter((item) => item.enabled && !item.hold);
  const enabledHarnesses = harnesses.filter((item) => item.enabled && !item.hold);
  const selectedProvider = config.backendKind === "provider"
    ? enabledProviders.find((item) => item.id === config.providerId)
    : undefined;
  const selectedHarness = config.backendKind === "harness"
    ? enabledHarnesses.find((item) => item.id === config.harnessProfileId)
    : undefined;
  const selectedBackend = selectedHarness ?? selectedProvider;
  const remote = selectedHarness ? !selectedHarness.localOnly : selectedProvider ? !selectedProvider.local : false;
  const permitsProjectData = selectedHarness?.permitsSensitiveData ?? selectedProvider?.permitsSensitiveData ?? true;
  const models = useMemo(() => {
    const discovered = selectedHarness
      ? harnessModels(selectedHarness)
      : selectedProvider
        ? providerModels(selectedProvider)
        : [];
    return [...new Set([...(config.model ? [config.model] : []), ...discovered])];
  }, [config.model, selectedHarness, selectedProvider]);
  const ready = Boolean(selectedBackend && config.model?.trim() && (!remote || (permitsProjectData && config.cloudConfirmed)));

  const chooseBackend = (value: string) => {
    if (!value) {
      setConfig((current) => ({ ...current, providerId: undefined, harnessProfileId: undefined, backendKind: "provider", model: undefined, cloudConfirmed: false }));
      return;
    }
    const [kind, id] = value.split(":", 2) as ["provider" | "harness", string];
    const backend = kind === "harness"
      ? enabledHarnesses.find((item) => item.id === id)
      : enabledProviders.find((item) => item.id === id);
    const defaultModel = backend
      ? "effectiveDefaultModel" in backend
        ? backend.effectiveDefaultModel ?? backend.defaultModel ?? backend.models[0]
        : backend.defaultModel ?? backend.models[0]
      : undefined;
    setConfig((current) => ({
      ...current,
      backendKind: kind,
      providerId: kind === "provider" ? id : undefined,
      harnessProfileId: kind === "harness" ? id : undefined,
      model: defaultModel,
      cloudConfirmed: false,
    }));
    setError(undefined);
  };

  const enabled = config.takeNotes || config.suggestNextSteps;
  const unavailable = !api || !engagementId || loadedProject !== engagementId || loading || saving || previewMode;

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!api || !engagementId || unavailable || externallyChanged || (enabled && !ready)) return;
    setSaving(true);
    setError(undefined);
    try {
      const saved = await api.setPostToolAssistant(engagementId, { ...config, model: config.model?.trim() || undefined, cloudConfirmed: remote ? config.cloudConfirmed : false });
      notifyProjectDataChanged({ projectId: engagementId, resource: "post-tool-settings" });
      // The form may show another project by now: leave that one's settings alone.
      if (projectRef.current === engagementId) {
        setConfig(saved);
        setExternallyChanged(false);
      }
      announceSettingsSaved("Tool follow-up settings saved for this project.");
    } catch (caught) {
      void logCaughtDiagnostic("interface.post_tool_assistant_settings.save_failed", "Post-tool assistant settings could not be saved.", caught, "post_tool_assistant_settings");
      if (projectRef.current === engagementId) setError(caught instanceof Error ? caught.message : "Could not save tool follow-up settings.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="settings-section" id="post-tool-assistant-settings" data-guide="post-tool-assistant-settings">
      <div className="section-heading"><div><h2>Tool follow-up</h2><p>Notes and next-step suggestions</p></div>{ready && <span className="post-tool-settings-ready"><Check size={14} /> Ready</span>}</div>
      <form className="panel post-tool-settings-panel" onSubmit={(event) => void save(event)}>
        <div className="post-tool-settings-intro">
          <h3>Automatic follow-up</h3>
          <button className="icon-button" type="button" aria-label="Reload tool follow-up" title="Reload tool follow-up" disabled={loading || saving} onClick={() => setReloadVersion((version) => version + 1)}><RefreshCw size={16} aria-hidden="true" /></button>
        </div>
        {externallyChanged && <p role="status">Saved follow-up settings changed. Reload to load them; your unsaved input is retained until then.</p>}
        <div className="post-tool-settings-switches">
          <label><span><strong>Take notes</strong><small>Save an AI-generated note to Project Notes.</small></span><input type="checkbox" role="switch" aria-label="Take notes" checked={config.takeNotes} disabled={unavailable} onChange={(event) => setConfig({ ...config, takeNotes: event.target.checked })} /></label>
          <label><span><strong>Suggest next steps</strong><small>Show a suggested action beside the result for review.</small></span><input type="checkbox" role="switch" aria-label="Suggest next steps" checked={config.suggestNextSteps} disabled={unavailable} onChange={(event) => setConfig({ ...config, suggestNextSteps: event.target.checked })} /></label>
        </div>
        <h3 className="post-tool-runtime-heading">Analysis runtime</h3>
        <div className="post-tool-settings-fields">
          <label>Runtime<select aria-label="Tool follow-up runtime" value={backendValue(config)} disabled={unavailable} onChange={(event) => chooseBackend(event.target.value)}><option value="">Choose a model or harness</option>{enabledProviders.length > 0 && <optgroup label="Model providers">{enabledProviders.map((item) => <option value={`provider:${item.id}`} key={item.id}>{item.name}{item.local ? " · local" : " · cloud"}</option>)}</optgroup>}{enabledHarnesses.length > 0 && <optgroup label="Agent harnesses">{enabledHarnesses.map((item) => <option value={`harness:${item.id}`} key={item.id}>{item.name}{item.localOnly ? " · local" : " · cloud"}</option>)}</optgroup>}</select></label>
          <label>Model<input aria-label="Tool follow-up model" list="post-tool-analysis-models" value={config.model ?? ""} disabled={!selectedBackend || unavailable} placeholder={selectedHarness ? "Model name or harness alias" : "Select or enter a model"} onChange={(event) => setConfig((current) => ({ ...current, model: event.target.value || undefined }))} /><datalist id="post-tool-analysis-models">{models.map((item) => <option value={item} key={item} />)}</datalist></label>
        </div>
        {remote && <label className="post-tool-cloud-consent"><input type="checkbox" checked={config.cloudConfirmed} disabled={!permitsProjectData || unavailable} onChange={(event) => setConfig((current) => ({ ...current, cloudConfirmed: event.target.checked }))} /><span><strong>Allow redacted tool output for this project</strong><small>{permitsProjectData ? `Nebula may send bounded stdout and stderr to ${selectedBackend?.name}.` : `${selectedBackend?.name} is not configured to receive project data.`}</small></span></label>}
        {!selectedBackend && !loading && <p className="post-tool-settings-hint"><Cpu size={14} /> Add or enable a model provider or agent harness in Settings, then select it here.</p>}
        <footer><span>{enabled && !ready ? "Choose an allowed runtime and model to turn on automatic follow-up." : "Applies to this project"}</span><button className="button primary" type="submit" disabled={unavailable || externallyChanged || (enabled && !ready)}>{saving ? <><LoaderCircle className="spin" size={14} /> Saving…</> : "Save changes"}</button></footer>
        {error && <DiagnosticErrorNotice error={error} fallback="Tool follow-up settings could not be saved." compact />}
      </form>
    </section>
  );
}
