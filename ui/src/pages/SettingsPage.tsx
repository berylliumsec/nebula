import { EditorPreferencesDialog } from "../components/EditorPreferencesDialog";
import { useEditorPreferences } from "../state/editorPreferences";
import { modelCatalogSummary, modelOptionLabel } from "../api/modelCatalog";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { invoke } from "@tauri-apps/api/core";
import { Activity, Check, Contrast, Settings2, SlidersHorizontal, KeyRound, Minus, Pencil, Plus, RefreshCw, RotateCcw, Server, Trash2, UserRound, X } from "lucide-react";
import type { HarnessSkillSummary, LocalProviderDetection, OperatorProfile, ProviderCatalogEntry, ProviderHealth, SetupStatus, SkillCatalogInfo } from "../api/types";
import { ApiError, type ApiClient } from "../api/client";
import { sameProviderSettings } from "../api/providerRuntime";
import { coreRefusedSave, deleteUnusedCredentials } from "../api/unusedCredentials";
import { ModalSurface, useConfirmation } from "../components/DialogSystem";
import { UpstreamProviderPicker, upstreamCatalog, type UpstreamProviderOption } from "../components/UpstreamProviderPicker";
import { PageHeader } from "../components/PageHeader";
import { ProviderHealthCard } from "../components/ProviderHealthCard";
import { OpenRouterCreditsPanel } from "../components/OpenRouterCreditsPanel";
import { ReleaseSettingsPanel } from "../components/ReleaseSettingsPanel";
import { TypeSafeIntegrationSettings } from "../components/TypeSafeIntegrationSettings";
import { SavedCredentialsSettings } from "../components/SavedCredentialsSettings";
import { WebSearchRuntimeSettings } from "../components/WebSearchRuntimeSettings";
import { StorageIntegrations } from "../components/StorageIntegrations";
import { EngagementPolicySettings } from "../components/EngagementPolicySettings";
import { ReportTemplateSettings } from "../components/reports/ReportTemplateSettings";
import { AutomationRuntimeSettings, RunnerSettings } from "../components/ToolingSettings";
import { EnvironmentSettings } from "../components/EnvironmentSettings";
import { HarnessSettings } from "../components/HarnessSettings";
import { RuntimeUsagePanel } from "../components/RuntimeUsagePanel";
import { PostToolAssistantSettings } from "../components/PostToolAssistantSettings";
import { ButlerInstructionsSettings } from "../components/ButlerInstructionsSettings";
import { ButlerGoalModelsSettings } from "../components/ButlerGoalModelsSettings";
import { ButlerReviewerSettings } from "../components/ButlerReviewerSettings";
import { ButlerCheckIntervalSettings } from "../components/ButlerCheckIntervalSettings";
import { ButlerNightModeSettings } from "../components/ButlerNightModeSettings";
import {HostPressureSettings} from "../components/HostPressureSettings";
import { HostCpuBudgetSettings } from "../components/HostCpuBudgetSettings";
import { MemoryBudgetSettings } from "../components/MemoryBudgetSettings";
import { announceSettingsSaved, SettingsSaveFeedback } from "../components/SettingsSaveFeedback";
import { THEME_OPTIONS, useTheme } from "../state/ThemeContext";
import { UI_ZOOM_DEFAULT, UI_ZOOM_STEPS, useUiZoom } from "../state/uiZoom";
import { COMMON_TIME_ZONES, DEFAULT_TIME_ZONE, DEVICE_TIME_ZONE, formatTimestamp, setTimeZonePreference, supportedTimeZones, useTimeZonePreference } from "../state/timeZonePreference";
import { useCredentialVault, vaultUnavailableNote } from "../hooks/useCredentialVault";
import { useProjectViewLease } from "../hooks/useProjectViewLease";
import { readWhenProjectReady } from "../api/projectRuntime";
import { useWorkspace } from "../state/WorkspaceContext";
import { DiagnosticErrorNotice, DiagnosticsPanel, logCaughtDiagnostic } from "../diagnostics";
import { ShowMeHow } from "../guides/ShowMeHow";
import { InlineValidationNotice } from "../components/InlineValidationNotice";
import { PushNotificationSettings } from "../components/PushNotificationSettings";
import { DevicePairingSettings } from "../components/DevicePairingSettings";
import { ProgressState, SettingsGroup, StandardEmptyState, useSettingsVisited } from "../components/SurfacePrimitives";
import { isTauriRuntime, isElectronRuntime, shutdownLocalRuntime } from "../api/runtime";
import { useLocation, useNavigate } from "react-router-dom";
import { useCompactLayout } from "../hooks/useCompactLayout";
import { CompactSettingsList } from "../components/CompactSettingsList";

const settingsSections = [
  ["setup-settings", "Setup", "Setup", Settings2],
  ["advanced-settings", "Advanced", "Advanced settings", SlidersHorizontal],
  ["diagnostics-settings", "Diagnostics", "Diagnostics settings and recent errors", Activity],
] as const;

type SettingsSection = typeof settingsSections[number][0];
const advancedSettingsGroups = [
  "usage-settings",
  "models-settings",
  "automation-settings",
  "environments-settings",
  "integrations-settings",
  "project-policy-settings",
  "identity-security-settings",
  "release-settings-group",
] as const;
type AdvancedSettingsGroup = typeof advancedSettingsGroups[number];

interface SettingsPageProps {
  embeddedTarget?: string;
}

function elapsedLabel(startedAt: string | undefined, now: number): string | undefined {
  if (!startedAt) return undefined;
  const elapsedSeconds = Math.max(0, Math.floor((now - Date.parse(startedAt)) / 1_000));
  const minutes = Math.floor(elapsedSeconds / 60);
  const seconds = elapsedSeconds % 60;
  return minutes ? `${minutes}m ${String(seconds).padStart(2, "0")}s elapsed` : `${seconds}s elapsed`;
}

function advancedGroupFromHash(hash = window.location.hash.slice(1)): AdvancedSettingsGroup {
  if (["usage-settings", "runtime-usage"].includes(hash)) return "usage-settings";
  if (["automation-settings", "memory-budget-settings", "host-command-settings", "butler-check-interval-settings", "butler-night-mode-settings", "butler-instructions-settings", "butler-goal-models-settings", "butler-reviewer-models-settings", "post-tool-assistant-settings", "harness-settings", "mcp-settings", "automation-runtime-settings", "runtime-settings"].includes(hash)) return "automation-settings";
  if (["environments-settings", "ssh-environment-settings"].includes(hash)) return "environments-settings";
  if (["integrations-settings", "storage-integration-settings", "saved-credential-settings", "typesafe-integration-settings", "web-search-runtime-settings"].includes(hash)) return "integrations-settings";
  if (["project-policy-settings", "engagement-policy-settings", "report-template-settings"].includes(hash)) return "project-policy-settings";
  if (["identity-security-settings", "operator-settings", "device-pairing-settings", "push-notification-settings", "general-settings", "appearance-settings", "editor-settings", "security-settings"].includes(hash)) return "identity-security-settings";
  if (["release-settings-group", "release-settings"].includes(hash)) return "release-settings-group";
  return "models-settings";
}

function sectionFromHash(hash = window.location.hash.slice(1)): SettingsSection {
  if (hash === "diagnostics-settings") return "diagnostics-settings";
  if (hash === "advanced-settings" || (hash && hash !== "setup-settings")) return "advanced-settings";
  return "setup-settings";
}

function sectionFromTarget(target: string | undefined): SettingsSection {
  if (target === "setup-settings") return "setup-settings";
  if (target === "diagnostics-settings") return "diagnostics-settings";
  return "advanced-settings";
}

function providerOption(provider: ProviderHealth, key: string): string {
  const value = provider.options[key];
  return typeof value === "string" ? value : "";
}

function providerNumberOption(provider: ProviderHealth, key: string): string {
  const value = provider.options[key];
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? String(value) : "";
}

export function SettingsPage({ embeddedTarget }: SettingsPageProps = {}) {
  const [editorPreferencesOpen, setEditorPreferencesOpen] = useState(false);
  const { preferences: editorPreferences, savePreferences: saveEditorPreferences } = useEditorPreferences();
  const confirm = useConfirmation();
  const { preference, setPreference } = useTheme();
  const {
    api,
    previewMode,
    providers,
    providerCatalog,
    refreshProvider,
    reverifyProvider,
    addProvider,
    updateProvider,
    setProviderEnabled,
    setProviderHold,
    deleteProvider,
    operatorProfiles,
    createOperatorProfile,
    updateOperatorProfile,
    activateOperatorProfile,
    deleteOperatorProfile,
    refreshSetupRuntime,
    retryResource,
    setupStatus,
    workspaceState,
    engagement,
    engagements,
  } = useWorkspace();
  // Settings shows the selected project's sections (policy, tooling, skills,
  // follow-up, setup): while open, that project is in use, so Core starts its
  // worker instead of answering those reads "idle" for as long as Settings stays open.
  useProjectViewLease(api, engagement && engagement.status !== "archived" ? engagement.id : undefined);
  const [adding, setAdding] = useState(false);
  const [editingProvider, setEditingProvider] = useState<ProviderHealth>();
  const [selected, setSelected] = useState<ProviderCatalogEntry>();
  const [name, setName] = useState("");
  const [endpoint, setEndpoint] = useState("");
  const [model, setModel] = useState("");
  const [modelQuery, setModelQuery] = useState("");
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [selectedModelIds, setSelectedModelIds] = useState<string[]>([]);
  const [upstreamProviderIds, setUpstreamProviderIds] = useState<string[]>([]);
  const [openrouterZdr, setOpenrouterZdr] = useState(false);
  const [openaiDaybreakBlue, setOpenaiDaybreakBlue] = useState(false);
  const [upstreamQuery, setUpstreamQuery] = useState("");
  const [upstreamDraftError, setUpstreamDraftError] = useState<string | null>(null);
  const [upstreamDirectory, setUpstreamDirectory] = useState<UpstreamProviderOption[]>([]);
  const [upstreamDirectoryState, setUpstreamDirectoryState] = useState<"idle" | "loading" | "ready" | "failed">("idle");
  const [upstreamDirectoryReload, setUpstreamDirectoryReload] = useState(0);
  const upstreamDirectoryLoaded = useRef(false);
  const [credentialEnv, setCredentialEnv] = useState("");
  const [credentialSystemd, setCredentialSystemd] = useState("");
  const [credentialSecret, setCredentialSecret] = useState("");
  const [sessionCredential, setSessionCredential] = useState(false);
  const [managementSecret, setManagementSecret] = useState("");
  const [managementSessionCredential, setManagementSessionCredential] = useState(false);
  const [vertexProject, setVertexProject] = useState("");
  const [vertexLocation, setVertexLocation] = useState("");
  const [awsRegion, setAwsRegion] = useState("");
  const [contextWindow, setContextWindow] = useState("");
  const [maxOutputTokens, setMaxOutputTokens] = useState("");
  const [permitsSensitiveData, setPermitsSensitiveData] = useState(false);
  const [autoShareToolResults, setAutoShareToolResults] = useState(false);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string>();
  const [formValidationError, setFormValidationError] = useState<string>();
  const [providerBusy, setProviderBusy] = useState<string>();
  const [providerActionError, setProviderActionError] = useState<string>();
  const [coreConnection, setCoreConnection] = useState<{ mode: string; endpoint?: string; tokenAvailable: boolean }>();
  const [remoteEndpoint, setRemoteEndpoint] = useState("");
  const [remoteToken, setRemoteToken] = useState("");
  const [insecureTransport, setInsecureTransport] = useState(false);
  const [coreConnectionBusy, setCoreConnectionBusy] = useState(false);
  const [coreConnectionError, setCoreConnectionError] = useState<string>();
  // The saved choice could not be read, so choosing a Core again is the repair.
  const [coreConnectionUnreadable, setCoreConnectionUnreadable] = useState(false);
  const [coreShutdownComplete, setCoreShutdownComplete] = useState(false);

  const shutDownCore = async () => {
    if (!await confirm({title: "Shut down Core?", message: "Closing this window leaves Core and saved work running. This action asks Core to stop once its work is safe to stop; active effects may block shutdown.", confirmLabel: "Shut down Core", tone: "danger"})) return;
    setCoreConnectionBusy(true); setCoreConnectionError(undefined);
    try {
      await shutdownLocalRuntime();
      setCoreShutdownComplete(true);
    } catch (error) {
      logCaughtDiagnostic("interface.settings_page.core_shutdown_failed", "The local Core could not shut down.", error, "core-shutdown");
      setCoreConnectionError(error instanceof Error ? error.message : String(error));
    } finally { setCoreConnectionBusy(false); }
  };

  const configureRemoteCore = async (event: FormEvent) => {
    event.preventDefault();
    setCoreConnectionBusy(true); setCoreConnectionError(undefined);
    try {
      // Native code validates the candidate before persisting it. This avoids a
      // WebView-only HTTP policy obscuring a LAN Core or keychain failure.
      const saved = await invoke<{ mode: string; endpoint?: string; tokenAvailable: boolean }>("configure_remote_backend", { endpoint: remoteEndpoint, token: remoteToken, acknowledgeInsecureTransport: insecureTransport });
      setCoreConnection(saved); setRemoteToken("");
      window.location.reload();
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.remote_core_connection_failed", "The UI shell could not connect to the selected remote Core.", error, "settings_page");
      setCoreConnectionError(error instanceof Error ? error.message : String(error));
    }
    finally { setCoreConnectionBusy(false); }
  };
  const [operatorDialog, setOperatorDialog] = useState(false);
  const [editingOperator, setEditingOperator] = useState<OperatorProfile>();
  const [operatorName, setOperatorName] = useState("");
  const [operatorEmail, setOperatorEmail] = useState("");
  const [operatorRole, setOperatorRole] = useState("");
  const [operatorBusy, setOperatorBusy] = useState<string>();
  const [operatorError, setOperatorError] = useState<string>();
  const embedded = Boolean(embeddedTarget);
  const compact = useCompactLayout();
  const location = useLocation();
  const navigate = useNavigate();
  const locationHash = location.hash;
  const rootRef = useRef<HTMLDivElement>(null);
  const embeddedAdvancedGroup = advancedGroupFromHash(embeddedTarget);
  const [settingsSection, setSettingsSection] = useState<SettingsSection>(() => embedded ? sectionFromTarget(embeddedTarget) : sectionFromHash(locationHash.slice(1)));
  const [openAdvancedGroup, setOpenAdvancedGroup] = useState<AdvancedSettingsGroup>(() => embedded ? embeddedAdvancedGroup : advancedGroupFromHash(locationHash.slice(1)));
  const showingList = compact && !embedded && !locationHash;
  const showingSetup = !showingList && settingsSection === "setup-settings";
  const setupVisited = useSettingsVisited(showingSetup);
  const diagnosticsVisited = useSettingsVisited(!showingList && settingsSection === "diagnostics-settings");
  const activeGroup = !showingList && settingsSection === "advanced-settings" ? openAdvancedGroup : undefined;
  const showingModels = activeGroup === "models-settings";
  const vault = useCredentialVault(showingModels || adding);

  useEffect(() => {
    if (!setupVisited || !isTauriRuntime()) return;
    void invoke<{ mode: string; endpoint?: string; tokenAvailable: boolean }>("desktop_core_connection")
      .then((value) => { setCoreConnection(value); setRemoteEndpoint(value.endpoint ?? ""); })
      .catch((error) => {
        void logCaughtDiagnostic("interface.settings_page.core_connection_load_failed", "The UI shell Core connection preference could not be loaded.", error, "settings_page");
        setCoreConnectionError(error instanceof Error ? error.message : String(error));
        setCoreConnectionUnreadable(true);
      });
  }, [setupVisited]);

  const [checkingTerminal, setCheckingTerminal] = useState(false);
  const [preparationClock, setPreparationClock] = useState(Date.now());
  const [selectingRuntime, setSelectingRuntime] = useState<string>();
  const [setupError, setSetupError] = useState<string>();
  const [projectSetupAttempt, setProjectSetupAttempt] = useState(0);
  const [projectSetup, setProjectSetup] = useState<{api: ApiClient; projectId: string; status?: SetupStatus; error?: string}>();
  const setupProjectRef = useRef({api, projectId: engagement?.id});
  setupProjectRef.current = {api, projectId: engagement?.id};
  const currentProjectSetup = projectSetup?.api === api && projectSetup?.projectId === engagement?.id ? projectSetup : undefined;
  const isSetupProjectCurrent = (projectId: string | undefined) => setupProjectRef.current.api === api
    && setupProjectRef.current.projectId === projectId;
  const [detectedLocalProviders, setDetectedLocalProviders] = useState<LocalProviderDetection[]>([]);
  const [detectingLocalProviders, setDetectingLocalProviders] = useState(false);
  const [skillCatalog, setSkillCatalog] = useState<SkillCatalogInfo>();
  const [nativeSkills, setNativeSkills] = useState<HarnessSkillSummary[]>([]);
  const [skillCatalogError, setSkillCatalogError] = useState<string>();
  const [skillCatalogLoading, setSkillCatalogLoading] = useState(false);

  useEffect(() => {
    setCheckingTerminal(false);
    setSetupError(undefined);
    if (!api || !engagement?.id || !showingSetup || !["ready", "degraded"].includes(workspaceState)) {
      setProjectSetup(undefined);
      return;
    }
    const projectId = engagement.id;
    const controller = new AbortController();
    let timer: number | undefined;
    setProjectSetup({api, projectId});
    const load = async () => {
      try {
        const status = await readWhenProjectReady(api.projectRuntime, () => api.setupStatus(controller.signal, projectId), controller.signal);
        if (controller.signal.aborted) return;
        setProjectSetup({api, projectId, status});
        if (status.terminal.status === "detecting_runner"
          || ["queued", "resolving_runtime", "preparing_image", "cancelling"].includes(status.terminal.imagePreparation.phase)) {
          timer = window.setTimeout(() => void load(), 1_000);
        }
      } catch (error) {
        if (controller.signal.aborted) return; // diagnostic-expected: a new Project or view supersedes this read.
        logCaughtDiagnostic("interface.settings_page.project_setup_load_failed", "The selected Project's Terminal setup could not be loaded.", error, "project-setup");
        setProjectSetup({api, projectId, error: error instanceof Error ? error.message : "Project Terminal setup could not be loaded. Check again."});
      }
    };
    void load();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [api, engagement?.id, projectSetupAttempt, showingSetup, workspaceState]);

  useEffect(() => {
    if (!showingSetup || !api || !["ready", "degraded"].includes(workspaceState)) {
      setDetectedLocalProviders([]);
      setDetectingLocalProviders(false);
      return;
    }
    const controller = new AbortController();
    setDetectingLocalProviders(true);
    void api.discoverLocalProviders(controller.signal)
      .then(setDetectedLocalProviders)
      .catch((caughtError) => {
        void logCaughtDiagnostic("interface.settings_page.caught_failure_01", "A handled interface operation failed.", caughtError, "settings_page");
        if (!controller.signal.aborted) setDetectedLocalProviders([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetectingLocalProviders(false);
      });
    return () => controller.abort();
  }, [api, showingSetup, workspaceState]);

  useEffect(() => {
    if (!showingModels || !api || !engagement?.id || !["ready", "degraded"].includes(workspaceState)) {
      setSkillCatalog(undefined); setNativeSkills([]); setSkillCatalogError(undefined); setSkillCatalogLoading(false); return;
    }
    const controller = new AbortController();
    setSkillCatalog(undefined);
    setNativeSkills([]);
    setSkillCatalogError(undefined);
    setSkillCatalogLoading(true);
    const projectId = engagement.id;
    // While the project's worker starts, keep "Reading skill catalogs…" and read again when it answers.
    void readWhenProjectReady(api.projectRuntime, () => Promise.all([
      api.getSkillCatalog(projectId, controller.signal),
      api.listSkills(projectId, controller.signal),
    ]), controller.signal).then(([catalog, skills]) => {
      if (!controller.signal.aborted) { setSkillCatalog(catalog); setNativeSkills(skills); }
    }).catch((error) => {
      if (controller.signal.aborted) return; // diagnostic-expected: superseded by a newer project load
      void logCaughtDiagnostic("interface.settings_page.skill_catalog_failed", "The skill catalog could not be loaded.", error, "settings_page");
      setSkillCatalogError(error instanceof Error ? error.message : "Skill catalog could not be loaded.");
    }).finally(() => {
      if (!controller.signal.aborted) setSkillCatalogLoading(false);
    });
    return () => controller.abort();
  }, [api, engagement?.id, showingModels, workspaceState]);

  useEffect(() => {
    if (embedded) return;
    const syncSection = () => {
      const section = sectionFromHash();
      setSettingsSection(section);
      if (section === "advanced-settings") setOpenAdvancedGroup(advancedGroupFromHash());
    };
    window.addEventListener("hashchange", syncSection);
    return () => window.removeEventListener("hashchange", syncSection);
  }, [embedded]);

  // In-app navigation (react-router pushState) never fires hashchange, so the
  // router location owns the section too: /settings#provider-settings opened from
  // the phone list, a lens, or the palette must land on that section.
  useEffect(() => {
    if (embedded) return;
    const hash = locationHash.slice(1);
    // The Butler dialog wraps this page, so on a fresh load its listener is
    // added after this child effect runs: open it once this commit settles.
    const butlerEvent = hash === "butler-settings" ? "nebula:open-butler-settings" : hash === "butler-oversight" ? "nebula:open-butler-oversight" : undefined;
    const openButler = butlerEvent ? window.setTimeout(() => window.dispatchEvent(new Event(butlerEvent)), 0) : undefined;
    const section = sectionFromHash(hash);
    setSettingsSection(section);
    if (section === "advanced-settings") setOpenAdvancedGroup(advancedGroupFromHash(hash));
    return () => { if (openButler !== undefined) window.clearTimeout(openButler); };
  }, [embedded, locationHash]);

  useEffect(() => {
    if (settingsSection !== "advanced-settings") return;
    const focusOwner = document.activeElement;
    if (!embedded && focusOwner instanceof Element && focusOwner.closest('.top-bar, [role="dialog"]')
        && !rootRef.current?.contains(focusOwner)) return;
    const frame = window.requestAnimationFrame(() => {
      // A shell control may already own the operator's next interaction while
      // this deep link settles. Navigation focus must yield to that newer focus.
      if (!embedded && document.activeElement !== focusOwner) return;
      const hash = embeddedTarget ?? locationHash.slice(1);
      const id = hash === "advanced-settings" ? "models-settings" : hash;
      // Scope the lookup to this page: a lens embeds a second SettingsPage above
      // the full page, and document.getElementById would focus the one behind.
      const target = /^[\w-]+$/.test(id) ? rootRef.current?.querySelector<HTMLElement>(`[id="${id}"]`) : null;
      const group = target?.matches("details") ? target as HTMLDetailsElement : target?.closest<HTMLDetailsElement>("details.settings-group");
      if (!group) return;
      const focusTarget = target?.matches("details") ? group.querySelector<HTMLElement>("summary") : target?.querySelector<HTMLElement>("h2, h3") ?? group.querySelector<HTMLElement>("summary");
      focusTarget?.setAttribute("tabindex", "-1");
      focusTarget?.focus({ preventScroll: true });
      // Hash navigation must settle before the newly focused control can be tapped.
      // Smooth scrolling can move a phone target between touch hit testing and click.
      (target ?? group).scrollIntoView?.({ block: "start", behavior: "instant" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [embeddedTarget, locationHash, openAdvancedGroup, settingsSection]);

  // Tabs and groups rewrite the hash through the router so useLocation().hash
  // never drifts from the address bar (history.replaceState bypassed it).
  const replaceHash = (hash: string) => {
    if (!embedded && locationHash !== `#${hash}`) navigate({ search: location.search, hash: `#${hash}` }, { replace: true });
  };

  const openSettingsGroup = (id: string) => {
    const group = id as AdvancedSettingsGroup;
    if (!advancedSettingsGroups.includes(group)) return;
    setOpenAdvancedGroup(group);
    setSettingsSection("advanced-settings");
    replaceHash(group);
  };

  const closeProviderDialog = () => {
    if (!saving) setAdding(false);
  };

  useEffect(() => {
    if (!adding || !editingProvider) return;
    const current = providers.find((provider) => provider.id === editingProvider.id);
    if (!current) return;
    setAvailableModels((models) => [...new Set([
      ...models,
      ...(current.availableModels ?? []),
      ...current.models,
      ...current.modelAllowlist,
      ...(current.defaultModel ? [current.defaultModel] : []),
    ])]);
  }, [adding, editingProvider, providers]);

  const openProviderDialog = () => {
    const entry = providerCatalog.find((item) => item.flavor === "vllm") ?? providerCatalog[0];
    if (!entry) return;
    setEditingProvider(undefined);
    setModelQuery("");
    setSelected(entry);
    setName(entry.flavor === "vllm" ? "Local vLLM" : entry.displayName);
    setEndpoint(entry.defaultBaseUrl ?? "");
    setModel("");
    setAvailableModels([]);
    setSelectedModelIds([]);
    setUpstreamProviderIds([]);
    setOpenrouterZdr(false);
    setOpenaiDaybreakBlue(false);
    setUpstreamQuery("");
    setCredentialEnv(entry.suggestedKeyEnv ?? "");
    setCredentialSystemd("");
    setCredentialSecret("");
    setSessionCredential(false);
    setManagementSecret("");
    setManagementSessionCredential(false);
    setVertexProject("");
    setVertexLocation("");
    setAwsRegion("");
    setContextWindow("");
    setMaxOutputTokens("");
    setPermitsSensitiveData(false);
    setAutoShareToolResults(false);
    setProviderActionError(undefined);
    setFormError(undefined);
    setFormValidationError(undefined);
    setAdding(true);
  };

  const openDetectedProvider = (detected: LocalProviderDetection) => {
    const entry = providerCatalog.find((item) => item.flavor === detected.flavor);
    if (!entry) return;
    setEditingProvider(undefined);
    setModelQuery("");
    setSelected(entry);
    setName(detected.displayName);
    setEndpoint(detected.endpoint);
    setModel(detected.models[0] ?? "");
    setAvailableModels(detected.models);
    setSelectedModelIds([]);
    setUpstreamProviderIds([]);
    setOpenrouterZdr(false);
    setOpenaiDaybreakBlue(false);
    setUpstreamQuery("");
    setCredentialEnv("");
    setCredentialSystemd("");
    setCredentialSecret("");
    setSessionCredential(false);
    setManagementSecret("");
    setManagementSessionCredential(false);
    setVertexProject("");
    setVertexLocation("");
    setAwsRegion("");
    setContextWindow("");
    setMaxOutputTokens("");
    setPermitsSensitiveData(false);
    setAutoShareToolResults(false);
    setProviderActionError(undefined);
    setFormError(undefined);
    setFormValidationError(undefined);
    setAdding(true);
  };

  const openProviderEdit = (provider: ProviderHealth) => {
    const entry = providerCatalog.find((item) => item.flavor === provider.providerType);
    setEditingProvider(provider);
    setModelQuery("");
    setSelected(entry);
    setName(provider.name);
    setEndpoint(provider.endpoint ?? entry?.defaultBaseUrl ?? "");
    setModel(provider.defaultModel ?? "");
    setAvailableModels([...new Set([
      ...(provider.availableModels ?? []),
      ...provider.models,
      ...provider.modelAllowlist,
      ...(provider.defaultModel ? [provider.defaultModel] : []),
    ])]);
    setSelectedModelIds(provider.modelAllowlist);
    setUpstreamProviderIds(stringList(provider.options?.openrouter_providers));
    setOpenrouterZdr(provider.options?.openrouter_zdr === true);
    setOpenaiDaybreakBlue(provider.options?.openai_cyber_access_program === "daybreak_blue");
    setUpstreamQuery("");
    setCredentialEnv(provider.credentialEnv ?? "");
    setCredentialSystemd(provider.credentialRef?.startsWith("systemd:")
      ? provider.credentialRef.slice("systemd:".length)
      : "");
    setCredentialSecret("");
    setSessionCredential(provider.credentialRef?.startsWith("session:") ?? false);
    setManagementSecret("");
    setManagementSessionCredential(false);
    setVertexProject(providerOption(provider, "project"));
    setVertexLocation(providerOption(provider, "location"));
    setAwsRegion(providerOption(provider, "region"));
    setContextWindow(providerNumberOption(provider, "context_window"));
    setMaxOutputTokens(providerNumberOption(provider, "max_output_tokens"));
    setPermitsSensitiveData(provider.permitsSensitiveData);
    setAutoShareToolResults(provider.autoShareToolResults);
    setProviderActionError(undefined);
    setFormError(undefined);
    setFormValidationError(undefined);
    setAdding(true);
    void refreshProvider(provider.id);
  };

  const chooseProvider = (flavor: string) => {
    const entry = providerCatalog.find((item) => item.flavor === flavor);
    if (!entry) return;
    setSelected(entry);
    setName(entry.displayName);
    setEndpoint(entry.defaultBaseUrl ?? "");
    setModel("");
    setAvailableModels([]);
    setSelectedModelIds([]);
    setUpstreamProviderIds([]);
    setOpenrouterZdr(false);
    setOpenaiDaybreakBlue(false);
    setUpstreamQuery("");
    setCredentialEnv(entry.suggestedKeyEnv ?? "");
    setCredentialSystemd("");
    setCredentialSecret("");
    setSessionCredential(false);
    setManagementSecret("");
    setManagementSessionCredential(false);
    setVertexProject("");
    setVertexLocation("");
    setAwsRegion("");
    setContextWindow("");
    setMaxOutputTokens("");
    setPermitsSensitiveData(false);
    setAutoShareToolResults(false);
  };

  const submitProvider = async (event: FormEvent) => {
    event.preventDefault();
    const providerType = editingProvider?.providerType ?? selected?.flavor;
    if (!providerType) return;
    if (!name.trim()) {
      setFormValidationError("A provider profile name is required.");
      return;
    }
    if (providerType === "vertex" && (!vertexProject.trim() || !vertexLocation.trim())) {
      setFormValidationError("Vertex profiles require a Google Cloud project and location.");
      return;
    }
    if (credentialEnv.trim() && credentialSystemd.trim()) {
      setFormValidationError("Choose either an environment variable or a systemd service credential.");
      return;
    }
    if (upstreamDraftError) {
      setFormValidationError(`Correct the upstream provider allowlist before saving. ${upstreamDraftError}`);
      return;
    }
    const modelAllowlist = selectedModelIds;
    const options: Record<string, unknown> = { ...(editingProvider?.options ?? {}) };
    if (dialogProviderType === "openrouter") {
      if (upstreamProviderIds.length) options.openrouter_providers = upstreamProviderIds;
      else delete options.openrouter_providers;
      if (openrouterZdr) options.openrouter_zdr = true;
      else delete options.openrouter_zdr;
    }
    if (providerType === "openai") {
      if (openaiDaybreakBlue) options.openai_cyber_access_program = "daybreak_blue";
      else delete options.openai_cyber_access_program;
    }
    const parsedContextWindow = contextWindow ? Number(contextWindow) : undefined;
    const parsedMaxOutputTokens = maxOutputTokens ? Number(maxOutputTokens) : undefined;
    if ((parsedContextWindow !== undefined && (!Number.isInteger(parsedContextWindow) || parsedContextWindow < 1))
      || (parsedMaxOutputTokens !== undefined && (!Number.isInteger(parsedMaxOutputTokens) || parsedMaxOutputTokens < 1))) {
      setFormValidationError("Context window and maximum output tokens must be positive integers.");
      return;
    }
    if (parsedContextWindow !== undefined && parsedMaxOutputTokens !== undefined && parsedMaxOutputTokens >= parsedContextWindow) {
      setFormValidationError("Maximum output tokens must be smaller than the context window.");
      return;
    }
    if (parsedContextWindow !== undefined) options.context_window = parsedContextWindow;
    else delete options.context_window;
    if (parsedMaxOutputTokens !== undefined) options.max_output_tokens = parsedMaxOutputTokens;
    else delete options.max_output_tokens;
    if (providerType === "vertex") {
      options.project = vertexProject.trim();
      options.location = vertexLocation.trim();
    }
    if (providerType === "bedrock") {
      if (awsRegion.trim()) options.region = awsRegion.trim();
      else delete options.region;
    }
    setSaving(true);
    setFormError(undefined);
    setFormValidationError(undefined);
    let createdCredentialRef: string | undefined;
    let createdManagementCredentialRef: string | undefined;
    let saveSent = false;
    const finishSave = () => {
      setAdding(false);
      setCredentialSecret("");
      setManagementSecret("");
      announceSettingsSaved(editingProvider ? "Provider changes are ready to use." : "Provider added and ready to configure.");
    };
    try {
      if (credentialSecret) {
        if (!api) throw new Error("Nebula Core must be available to store a credential.");
        const credential = await api.createCredential(
          credentialSecret,
          sessionCredential || !vault.available ? "session" : "vault",
        );
        createdCredentialRef = credential.reference;
      }
      if (providerType === "openrouter" && managementSecret.trim()) {
        if (!api) throw new Error("Nebula Core must be available to store the OpenRouter management key.");
        const credential = await api.createCredential(
          managementSecret.trim(),
          managementSessionCredential || !vault.available ? "session" : "vault",
        );
        createdManagementCredentialRef = credential.reference;
      }
      const serviceCredentialRef = credentialSystemd.trim()
        ? `systemd:${credentialSystemd.trim()}`
        : undefined;
      const credentialRef = createdCredentialRef
        ?? serviceCredentialRef
        ?? (credentialEnv ? undefined : editingProvider?.credentialRef)
        ?? undefined;
      const existingManagementRef = (editingProvider as (ProviderHealth & { openrouterManagementSecretRef?: string }) | undefined)?.openrouterManagementSecretRef;
      const managementRef = createdManagementCredentialRef ?? existingManagementRef;
      saveSent = true;
      if (editingProvider) {
        const saveOnto = (base: ProviderHealth) => updateProvider(editingProvider.id, {
          name,
          providerType,
          endpoint: endpoint || undefined,
          local: editingProvider.local,
          defaultModel: model || undefined,
          modelAllowlist,
          credentialEnv: credentialRef ? undefined : credentialEnv || undefined,
          credentialRef,
          ...(providerType === "openrouter" && managementRef ? { openrouterManagementSecretRef: managementRef } : {}),
          permitsSensitiveData,
          autoShareToolResults,
          retention: editingProvider.retention,
          residency: editingProvider.residency,
          options,
          metadata: base.metadata,
          expectedRevision: base.revision,
        });
        // Core's own checks, such as the one opening this dialog starts, save the model
        // catalog and raise the revision. Save onto that profile, but only while its
        // settings are still the ones this dialog opened with.
        const current = providers.find((provider) => provider.id === editingProvider.id);
        const base = current && sameProviderSettings(current, editingProvider) ? current : editingProvider;
        try {
          await saveOnto(base);
        } catch (error) {
          if (!api || !(error instanceof ApiError) || error.status !== 409) throw error;
          const latest = await api.getProvider(editingProvider.id);
          if (latest.revision === base.revision) throw error;
          if (!sameProviderSettings(latest, editingProvider)) {
            void refreshProvider(editingProvider.id);
            throw new Error("This provider was changed elsewhere while you were editing it. Your changes were not saved. Close this dialog and open it again to edit the current settings.", { cause: error });
          }
          await saveOnto(latest);
        }
      } else if (selected) {
        await addProvider({
          name,
          providerType,
          endpoint: endpoint || undefined,
          local: selected.local,
          defaultModel: model || undefined,
          modelAllowlist,
          credentialEnv: credentialRef ? undefined : credentialEnv || undefined,
          credentialRef,
          ...(providerType === "openrouter" && managementRef ? { openrouterManagementSecretRef: managementRef } : {}),
          permitsSensitiveData,
          autoShareToolResults,
          options,
        });
      }
      finishSave();
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_02", "A handled interface operation failed.", error, "settings_page");
      const created = [createdCredentialRef, createdManagementCredentialRef].filter((reference) => reference !== undefined);
      if (api && created.length) {
        if (!saveSent || coreRefusedSave(error)) await deleteUnusedCredentials(api, created);
        else {
          // Core may have saved the provider with these credentials. Its record says so; without it they stay.
          try {
            const saved = editingProvider
              ? await api.getProvider(editingProvider.id)
              : (await api.listProviders()).items.find((provider) => created.includes(provider.credentialRef ?? "") || created.includes(provider.openrouterManagementSecretRef ?? ""));
            if (saved && (created.includes(saved.credentialRef ?? "") || created.includes(saved.openrouterManagementSecretRef ?? ""))) {
              finishSave();
              void (editingProvider ? refreshProvider(saved.id) : retryResource("providers"));
              return;
            }
          } catch (caughtError) {
            void logCaughtDiagnostic("interface.settings_page.provider_save_check_failed", "An unconfirmed provider save could not be checked.", caughtError, "settings_page");
          }
        }
      }
      setFormError(error instanceof Error ? error.message : `Could not ${editingProvider ? "save" : "add"} provider.`);
    } finally {
      setSaving(false);
    }
  };

  const toggleProvider = async (provider: ProviderHealth) => {
    setProviderBusy(provider.id);
    setProviderActionError(undefined);
    try {
      await setProviderEnabled(provider.id, !provider.enabled, provider.revision);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_04", "A handled interface operation failed.", error, "settings_page");
      setProviderActionError(error instanceof Error ? error.message : "Could not change the provider state.");
    } finally {
      setProviderBusy(undefined);
    }
  };

  const holdProvider = async (provider: ProviderHealth) => {
    setProviderBusy(provider.id);
    setProviderActionError(undefined);
    try {
      await setProviderHold(provider.id, !provider.hold);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.provider_hold_failed", "A provider hold could not be changed.", error, "settings_page");
      setProviderActionError(error instanceof Error ? error.message : "Could not change the provider hold.");
    } finally {
      setProviderBusy(undefined);
    }
  };

  const removeProvider = async (provider: ProviderHealth) => {
    if (!await confirm({
      title: `Delete ${provider.name}?`,
      message: "This provider profile will be removed. Profiles referenced by chat or mission history remain protected by Core.",
      confirmLabel: "Delete provider",
      tone: "danger",
    })) return;
    setProviderBusy(provider.id);
    setProviderActionError(undefined);
    try {
      await deleteProvider(provider.id, provider.revision);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_05", "A handled interface operation failed.", error, "settings_page");
      setProviderActionError(error instanceof Error ? error.message : "Could not delete the provider profile.");
    } finally {
      setProviderBusy(undefined);
    }
  };

  const openOperator = (profile?: OperatorProfile) => {
    setEditingOperator(profile);
    setOperatorName(profile?.displayName ?? "");
    setOperatorEmail(profile?.email ?? "");
    setOperatorRole(profile?.role ?? "");
    setOperatorError(undefined);
    setOperatorDialog(true);
  };

  const submitOperator = async (event: FormEvent) => {
    event.preventDefault();
    const displayName = operatorName.trim();
    if (!displayName) {
      setOperatorError("A display name is required.");
      return;
    }
    setOperatorBusy(editingOperator?.id ?? "new");
    setOperatorError(undefined);
    try {
      if (editingOperator) {
        await updateOperatorProfile(editingOperator.id, { displayName, email: operatorEmail, role: operatorRole, expectedRevision: editingOperator.revision });
      } else {
        await createOperatorProfile({ displayName, email: operatorEmail || undefined, role: operatorRole || undefined });
      }
      setOperatorDialog(false);
      announceSettingsSaved("Operator profile updated.");
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_06", "A handled interface operation failed.", error, "settings_page");
      setOperatorError(error instanceof Error ? error.message : "Could not save the operator profile.");
    } finally {
      setOperatorBusy(undefined);
    }
  };

  const activateOperator = async (profile: OperatorProfile) => {
    setOperatorBusy(profile.id);
    setOperatorError(undefined);
    try {
      await activateOperatorProfile(profile.id, profile.revision);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_07", "A handled interface operation failed.", error, "settings_page");
      setOperatorError(error instanceof Error ? error.message : "Could not activate the operator profile.");
    } finally {
      setOperatorBusy(undefined);
    }
  };

  const removeOperator = async (profile: OperatorProfile) => {
    if (!await confirm({
      title: `Delete ${profile.displayName}?`,
      message: "The local attribution profile will be removed. Persisted evidence keeps its original attribution record.",
      confirmLabel: "Delete operator",
      tone: "danger",
    })) return;
    setOperatorBusy(profile.id);
    setOperatorError(undefined);
    try {
      await deleteOperatorProfile(profile.id, profile.revision);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_08", "A handled interface operation failed.", error, "settings_page");
      setOperatorError(error instanceof Error ? error.message : "Could not delete the operator profile.");
    } finally {
      setOperatorBusy(undefined);
    }
  };
  const checkTerminalSetup = async () => {
    const projectId = engagement?.id;
    setCheckingTerminal(true);
    setSetupError(undefined);
    try {
      const preparation = currentProjectSetup?.status?.terminal.imagePreparation;
      if (api && projectId && preparation?.projectId === projectId && ["error", "cancelled"].includes(preparation.phase)) {
        await api.retrySetupImage(projectId);
      } else {
        await refreshSetupRuntime();
      }
      if (isSetupProjectCurrent(projectId)) setProjectSetupAttempt(value => value + 1);
    } catch (error) {
      if (!isSetupProjectCurrent(projectId)) return; // diagnostic-expected: the selected Project changed during the action.
      void logCaughtDiagnostic("interface.settings_page.caught_failure_09", "A handled interface operation failed.", error, "settings_page");
      setSetupError(error instanceof Error ? error.message : "Could not check Terminal setup.");
    } finally {
      if (isSetupProjectCurrent(projectId)) setCheckingTerminal(false);
    }
  };
  const cancelImagePreparation = async () => {
    const projectId = engagement?.id;
    const preparation = currentProjectSetup?.status?.terminal.imagePreparation;
    if (!api || !projectId || !preparation?.operationId || preparation.projectId !== projectId) return;
    setCheckingTerminal(true);
    setSetupError(undefined);
    try {
      await api.cancelSetupImage(preparation.operationId, projectId);
      if (isSetupProjectCurrent(projectId)) setProjectSetupAttempt(value => value + 1);
    } catch (error) {
      if (!isSetupProjectCurrent(projectId)) return; // diagnostic-expected: the selected Project changed during the action.
      void logCaughtDiagnostic("interface.settings_page.image_preparation_cancel_failed", "Kali runtime preparation could not be cancelled.", error, "settings_page");
      setSetupError(error instanceof Error ? error.message : "Could not cancel Kali runtime preparation.");
    } finally {
      if (isSetupProjectCurrent(projectId)) setCheckingTerminal(false);
    }
  };
  const selectRuntime = async (candidateId: string) => {
    if (!api) return;
    setSelectingRuntime(candidateId);
    setSetupError(undefined);
    try {
      await api.selectSetupRuntime(candidateId);
      await refreshSetupRuntime();
      setProjectSetupAttempt(value => value + 1);
    } catch (error) {
      void logCaughtDiagnostic("interface.settings_page.caught_failure_10", "A handled interface operation failed.", error, "settings_page");
      setSetupError(error instanceof Error ? error.message : "Could not select the container runtime.");
    } finally {
      setSelectingRuntime(undefined);
    }
  };
  const dialogProviderType = editingProvider?.providerType ?? selected?.flavor ?? "";
  const dialogLocal = editingProvider?.local ?? selected?.local ?? false;
  const editingManagementRef = (editingProvider as (ProviderHealth & { openrouterManagementSecretRef?: string }) | undefined)?.openrouterManagementSecretRef;
  const wantsUpstreamDirectory = adding && dialogProviderType === "openrouter";
  useEffect(() => {
    if (!api || !wantsUpstreamDirectory || upstreamDirectoryLoaded.current) return;
    const controller = new AbortController();
    setUpstreamDirectoryState("loading");
    void api.listOpenRouterUpstreamProviders(controller.signal)
      .then((rows) => {
        upstreamDirectoryLoaded.current = true;
        setUpstreamDirectory(rows);
        setUpstreamDirectoryState("ready");
      })
      .catch((caughtError) => {
        void logCaughtDiagnostic("interface.settings_page.upstream_directory_failed", "OpenRouter's provider directory could not be loaded.", caughtError, "settings_page");
        if (!controller.signal.aborted) setUpstreamDirectoryState("failed");
      });
    return () => controller.abort();
  }, [api, wantsUpstreamDirectory, upstreamDirectoryReload]);
  const dialogModels = [...new Set([
    ...availableModels,
    ...selectedModelIds,
    ...(model ? [model] : []),
  ])];
  const dialogModelDescriptors = providers.find(
    (provider) => provider.id === editingProvider?.id,
  )?.modelDescriptors;
  const dialogModelSummary = modelCatalogSummary(model, dialogModelDescriptors);
  const normalizedModelQuery = modelQuery.trim().toLocaleLowerCase();
  const filteredDialogModels = normalizedModelQuery
    ? dialogModels.filter((item) => {
        const descriptor = dialogModelDescriptors?.find((candidate) => candidate.id === item);
        return [item, descriptor?.name, descriptor?.description]
          .some((value) => value?.toLocaleLowerCase().includes(normalizedModelQuery));
      })
    : dialogModels;
  if (model && !filteredDialogModels.includes(model)) filteredDialogModels.unshift(model);
  const unconfiguredDetectedProviders = detectedLocalProviders.filter((detected) =>
    !providers.some((provider) => provider.endpoint === detected.endpoint && provider.enabled));
  const primaryProviderFlavors = ["openai", "anthropic", "gemini"];
  const primaryProviderCatalog = primaryProviderFlavors
    .map((flavor) => providerCatalog.find((entry) => entry.flavor === flavor))
    .filter((entry): entry is ProviderCatalogEntry => Boolean(entry));
  const moreProviderCatalog = providerCatalog.filter(
    (entry) => !primaryProviderFlavors.includes(entry.flavor),
  );
  const terminalSetup = engagement?.id ? currentProjectSetup?.status?.terminal : setupStatus?.terminal;
  const projectSetupPending = Boolean(api && engagement?.id && !currentProjectSetup?.status && !currentProjectSetup?.error);
  const imagePreparation = currentProjectSetup?.status?.terminal.imagePreparation;
  const imagePreparationOwned = Boolean(engagement?.id && imagePreparation?.projectId === engagement.id);
  const imagePreparationActive = imagePreparationOwned && ["queued", "resolving_runtime", "preparing_image", "cancelling"].includes(imagePreparation?.phase ?? "");
  const imagePreparationFailed = imagePreparationOwned && (imagePreparation?.phase === "error" || imagePreparation?.phase === "cancelled");
  const imagePreparationIndeterminate = imagePreparation?.progressIndeterminate === true
    || imagePreparation?.progressPercent === undefined;
  useEffect(() => {
    if (!imagePreparationActive) return;
    setPreparationClock(Date.now());
    const timer = window.setInterval(() => setPreparationClock(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, [imagePreparationActive]);
  // Phones start from one grouped list; a deep link (#section) still opens the full page.
  if (showingList) return (
    <div className="page settings-page compact-settings-page">
      <SettingsSaveFeedback />
      <PageHeader title="Settings" />
      <CompactSettingsList />
    </div>
  );
  return (
    <div ref={rootRef} className={`page settings-page${embedded ? " embedded-settings-page" : ""}`} data-embedded-target={embeddedTarget}>
      <SettingsSaveFeedback />
      {!embedded && <PageHeader title="Settings" />}
      <div className="settings-workspace">
      {!embedded && <nav className="settings-tabs" aria-label="Settings sections">{settingsSections.map(([id, label, accessibleLabel, Icon]) => <a className={settingsSection === id ? "active" : undefined} aria-label={accessibleLabel} aria-current={settingsSection === id ? "page" : undefined} href={`#${id}`} key={id} onClick={(event) => { event.preventDefault(); replaceHash(id === "advanced-settings" ? openAdvancedGroup : id); setSettingsSection(id); }}><Icon size={17} aria-hidden="true" />{label}</a>)}</nav>}
      <div className="settings-detail" data-section={settingsSection}>
      {setupVisited && <section className="settings-section setup-overview" id="setup-settings">
        <div className="section-heading"><div><h2>Setup</h2><p>Only Terminal is required. You can connect a model anytime.</p></div></div>
        <HostCpuBudgetSettings api={api} previewMode={previewMode} />
        <HostPressureSettings api={api} previewMode={previewMode} />
        {(isTauriRuntime() || isElectronRuntime()) && <section id="core-connection-settings" className="panel setup-card core-connection-settings" aria-labelledby="core-connection-title">
          <header><span className={`status-dot ${coreConnection?.mode === "remote" ? "healthy" : "warning"}`} /><div><small>UI shell connection</small><h3 id="core-connection-title">{coreConnection?.mode === "remote" ? "Remote Core selected" : "Supervised local Core"}</h3></div></header>
          <p>{coreConnection?.mode === "remote" ? `${coreConnection.endpoint ?? "Remote endpoint"} · this UI shell sends projects, terminals, chats, missions, events, and WebSockets to that Core.` : "Core continues running when you close or update this window. Reopening reconnects to saved work."}</p>
          {isTauriRuntime() && <form className="core-connection-form" onSubmit={(event) => void configureRemoteCore(event)}>
            <label><span>Remote Core origin</span><input value={remoteEndpoint} onChange={(event) => setRemoteEndpoint(event.target.value)} placeholder="https://nebula.example" autoComplete="url" /></label>
            <label><span>Bearer token</span><input value={remoteToken} onChange={(event) => setRemoteToken(event.target.value)} type="password" placeholder={coreConnection?.tokenAvailable ? "Saved token; enter a replacement" : "Remote Core token"} autoComplete="off" required /></label>
            <label className="core-connection-insecure"><input type="checkbox" checked={insecureTransport} onChange={(event) => setInsecureTransport(event.target.checked)} /><span><strong>Allow HTTP for this connection</strong><small>Bearer tokens can be intercepted on an insecure network.</small></span></label>
            <div className="core-connection-actions"><button className="button primary" type="submit" disabled={coreConnectionBusy}>{coreConnectionBusy ? "Testing…" : "Connect UI shell to remote Core"}</button>{(coreConnection?.mode === "remote" || coreConnectionUnreadable) && <button className="button secondary" type="button" disabled={coreConnectionBusy} onClick={() => void invoke("use_local_backend").then(() => window.location.reload()).catch((error) => { void logCaughtDiagnostic("interface.settings_page.local_core_switch_failed", "The UI shell could not switch back to its local Core.", error, "settings_page"); setCoreConnectionError(error instanceof Error ? error.message : String(error)); })}>Use local Core</button>}</div>
          </form>}
          {coreConnection?.mode !== "remote" && <div className="core-connection-actions"><button className="button secondary" type="button" disabled={coreConnectionBusy || coreShutdownComplete || (isTauriRuntime() && !coreConnection)} onClick={() => void shutDownCore()}>{coreConnectionBusy ? "Waiting for Core…" : "Shut down Core"}</button>{coreShutdownComplete && <p role="status">Core has shut down. Reopen the desktop to start it again.</p>}</div>}
          <p className="core-connection-boundary"><strong>Native execution stays on this desktop:</strong> Browser tabs, identity storage, proxy traffic, and keyring credentials run locally. Their sessions, commands, rules, receipts, and evidence synchronize with the selected Core.</p>
          {coreConnectionError && <DiagnosticErrorNotice error={coreConnectionError} fallback="The Core connection could not be updated." compact />}
        </section>}
        <div className="setup-card-grid">
          <article className="panel setup-card">
            <header><span className={`status-dot ${terminalSetup?.status === "ready" ? "healthy" : projectSetupPending || ["detecting_runner", "preparing_image"].includes(terminalSetup?.status ?? "") ? "warning" : "unavailable"}`} /><div><small>Terminal</small><h3>{projectSetupPending ? "Checking Project setup…" : terminalSetup?.status === "ready" ? "Kali runtime ready" : terminalSetup?.status === "detecting_runner" ? "Checking Docker or Podman…" : imagePreparationActive ? "Preparing Kali runtime…" : imagePreparationFailed ? `Kali preparation ${imagePreparation?.phase}` : terminalSetup?.status === "needs_runner" ? "Docker or Podman needed" : "Needs attention"}</h3></div></header>
            {!imagePreparationActive && !imagePreparationFailed && <p>{terminalSetup?.detail ?? (terminalSetup?.status === "ready" ? "A verified local container runtime is ready for project terminals." : "Nebula checks trusted local Docker and Podman installations automatically.")}</p>}
            {(imagePreparationActive || imagePreparationFailed) && <ProgressState
              className="setup-preparation-progress"
              stage={imagePreparationFailed ? `Kali preparation ${imagePreparation?.phase}` : "Preparing Kali runtime"}
              detail={imagePreparation?.detail ?? terminalSetup?.detail ?? "Preparing the verified project image."}
              progressLabel="Kali runtime preparation progress"
              elapsed={elapsedLabel(imagePreparation?.startedAt, preparationClock)}
              progress={imagePreparationIndeterminate ? undefined : imagePreparation?.progressPercent}
              currentAction={imagePreparation?.phase === "queued" ? "Waiting for the selected runner" : imagePreparation?.phase === "resolving_runtime" ? "Verifying the local container runtime" : imagePreparationActive ? "Downloading and installing the pinned Kali toolset" : undefined}
              cancelAction={imagePreparationActive && imagePreparation?.canCancel ? <button className="button quiet" type="button" disabled={checkingTerminal} onClick={() => void cancelImagePreparation()}>Cancel</button> : undefined}
              retryAction={imagePreparationFailed && imagePreparation?.canRetry ? <button className="button secondary" type="button" disabled={checkingTerminal} onClick={() => void checkTerminalSetup()}>Retry</button> : undefined}
            />}
            {setupStatus?.terminal.candidates.length ? <div className="setup-runtime-options" aria-label="Local container runtime choices">{setupStatus.terminal.candidates.map((candidate) => <article key={`${candidate.runtime}-${candidate.executable}`}><span><strong>{candidate.name}</strong><small>{candidate.runtime} · {candidate.platform} · {candidate.healthy ? "ready" : candidate.detail ?? "unavailable"}</small></span>{candidate.candidateId && candidate.healthy && candidate.runnerProfileId !== setupStatus.terminal.runnerProfileId ? <button className="button quiet" type="button" disabled={Boolean(selectingRuntime)} onClick={() => candidate.candidateId && void selectRuntime(candidate.candidateId)}>{selectingRuntime === candidate.candidateId ? "Selecting…" : "Use"}</button> : candidate.runnerProfileId === setupStatus.terminal.runnerProfileId ? <small><Check size={13} /> Selected</small> : null}</article>)}</div> : null}
            <button className="button secondary" type="button" disabled={checkingTerminal || imagePreparationActive || workspaceState === "starting" || workspaceState === "failed"} onClick={() => void checkTerminalSetup()}><RefreshCw className={checkingTerminal || imagePreparationActive ? "spin" : undefined} size={15} /> {imagePreparationActive ? "Preparing Kali…" : checkingTerminal ? imagePreparationFailed ? "Retrying…" : "Checking…" : imagePreparationFailed ? "Retry preparation" : "Check again"}</button>
          </article>
          <article className="panel setup-card">
            <header><span className={`status-dot ${setupStatus?.assistant.status === "configured" || providers.length ? "healthy" : "warning"}`} /><div><small>Assistant · optional</small><h3>{setupStatus?.assistant.status === "configured" || providers.length ? "Model connected" : "No model connected"}</h3></div></header>
            <p>{setupStatus?.assistant.detail ?? (providers.length ? `${providers.length} model provider${providers.length === 1 ? " is" : "s are"} configured.` : "You can use Terminal and Files now, then connect a model whenever you need the assistant.")}</p>
            {detectingLocalProviders && !detectedLocalProviders.length && <p className="setup-footnote"><RefreshCw className="spin" size={14} /> Checking Ollama, vLLM, and LM Studio…</p>}
            {unconfiguredDetectedProviders.length > 0 && <div className="setup-detected-providers" aria-label="Detected local model services">{unconfiguredDetectedProviders.map((detected) => <button className="button secondary" type="button" key={`${detected.flavor}-${detected.endpoint}`} onClick={() => openDetectedProvider(detected)}><Server size={14} /> Use {detected.displayName}{detected.models[0] ? ` · ${detected.models[0]}` : ""}</button>)}</div>}
            <button className="button secondary" type="button" onClick={() => openSettingsGroup("models-settings")}>{providers.length ? "Manage models" : unconfiguredDetectedProviders.length ? "More providers" : "Connect a model"}</button>
          </article>
        </div>
        {setupStatus?.scratchProjectId && <p className="setup-footnote"><Check size={14} /> Scratch Project is ready.</p>}
        {setupError && <DiagnosticErrorNotice error={setupError} fallback="Setup could not complete the operation." />}
        {currentProjectSetup?.error && <DiagnosticErrorNotice error={currentProjectSetup.error} fallback="Project Terminal setup could not be loaded. Check again." />}
        {!setupStatus && workspaceState !== "starting" && <p className="setup-footnote">Setup details are unavailable.</p>}
      </section>}
      {diagnosticsVisited && <DiagnosticsPanel hidden={settingsSection !== "diagnostics-settings"} />}
      <SettingsGroup id="usage-settings" title="Usage" summary="Provider and harness balances, limits, and activity" open={activeGroup === "usage-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "usage-settings"}>
        <RuntimeUsagePanel api={api} active={activeGroup === "usage-settings"} />
      </SettingsGroup>
      <SettingsGroup id="models-settings" title="Models" summary={providers.length ? `${providers.filter((provider) => provider.enabled).length} enabled provider${providers.filter((provider) => provider.enabled).length === 1 ? "" : "s"}` : "Optional · no provider configured"} open={activeGroup === "models-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "models-settings"}>
      <section className="settings-section" id="provider-settings">
        <div className="section-heading"><div><h2>Model providers</h2><p>Models and capabilities</p></div><a className="button quiet" href="#usage-settings">Usage</a><ShowMeHow guide="provider-env-key" label="Keys from environment" /><button className="button primary" type="button" data-guide="add-provider" disabled={previewMode || providerCatalog.length === 0} onClick={openProviderDialog}><Plus size={16} /> Add provider</button></div>
        {providerActionError && <DiagnosticErrorNotice error={providerActionError} fallback="The provider operation could not be completed." />}
        {providers.length > 0 ? (
          <div className="provider-grid">{providers.map((provider) => <ProviderHealthCard provider={provider} preview={previewMode} busy={providerBusy === provider.id} onRefresh={refreshProvider} onReverify={reverifyProvider} onEdit={openProviderEdit} onToggle={toggleProvider} onHold={holdProvider} onDelete={removeProvider} key={provider.id} />)}</div>
        ) : (
          <StandardEmptyState compact icon={<Server size={23} />} title="No provider profiles" explanation="Add a provider here, then choose its discovered model for chat or missions." />
        )}
        {showingModels && providers.some((provider) => provider.providerType === "openrouter") && <div className="runtime-usage-grid" aria-label="OpenRouter account credits">{providers.filter((provider) => provider.providerType === "openrouter").map((provider) => <OpenRouterCreditsPanel key={provider.id} api={api} providerId={provider.id} providerName={provider.name} disabled={previewMode} onConfigure={() => openProviderEdit(provider)} />)}</div>}
      </section>
      <section className="settings-section" id="native-skill-settings" data-guide="shared-skills">
        <div className="section-heading"><div><h2>Shared skills</h2><p>Folders in <code>.agents/skills</code>, for every provider</p></div><ShowMeHow guide="project-skills" /></div>
        <div className="settings-skill-catalog" role="region" aria-label="Shared skill catalogs" aria-busy={skillCatalogLoading} tabIndex={0}>
          {skillCatalogLoading && <p className="setup-footnote">Reading skill catalogs…</p>}
          {skillCatalogError && <DiagnosticErrorNotice error={skillCatalogError} fallback="Skill catalog could not be loaded." />}
          {skillCatalog && <div className="provider-dialog-note"><p>Project: <code>{skillCatalog.projectRoot}</code></p><p>Managed: <code>{skillCatalog.managedRoot}</code></p></div>}
          {nativeSkills.length ? <ul>{nativeSkills.map(skill => <li key={skill.path}><strong>{skill.name}</strong> <small>{skill.source} · {skill.path}</small></li>)}</ul> : skillCatalog && <p className="setup-footnote">Add a folder containing <code>SKILL.md</code> to either catalog. Skills then appear in chat’s <code>$</code> picker.</p>}
          {!skillCatalogLoading && !skillCatalog && !skillCatalogError && <p className="setup-footnote">{engagement ? "Skill catalogs are unavailable." : "Select a project to review shared skills."}</p>}
        </div>
      </section>
      </SettingsGroup>
      <SettingsGroup id="automation-settings" title="Automation" summary="Harnesses, follow-up, and isolated runtimes" open={activeGroup === "automation-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "automation-settings"}>
      <ButlerCheckIntervalSettings api={api} previewMode={previewMode} />
      <ButlerNightModeSettings api={api} previewMode={previewMode} />
      <ButlerInstructionsSettings api={api} previewMode={previewMode} openEditorOnLoad={embeddedTarget === "butler-instructions-settings"} />
      <ButlerGoalModelsSettings api={api} previewMode={previewMode} />
      <ButlerReviewerSettings api={api} previewMode={previewMode} />
      <PostToolAssistantSettings api={api} engagementId={engagement?.id} providers={providers} previewMode={previewMode} />
      <HarnessSettings />
      <AutomationRuntimeSettings />
      <RunnerSettings />
      <MemoryBudgetSettings api={api} previewMode={previewMode} projects={engagements} />
      </SettingsGroup>
      <SettingsGroup id="environments-settings" title="Environments" summary="SSH hosts from ~/.ssh/config" open={activeGroup === "environments-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "environments-settings"}>
      <EnvironmentSettings />
      </SettingsGroup>
      <SettingsGroup id="integrations-settings" title="Integrations" summary="Storage, saved passwords, tool suggestions, and web search" open={activeGroup === "integrations-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "integrations-settings"}>
      <StorageIntegrations />
      <SavedCredentialsSettings />
      {/* Web search loads asynchronously and grows when it lands. Keeping it
          last means that growth never pushes an anchored section above it out
          of view after a jump to #typesafe-integration-settings. */}
      <TypeSafeIntegrationSettings />
      <WebSearchRuntimeSettings />
      </SettingsGroup>
      <SettingsGroup id="project-policy-settings" title="Project Policy" summary={engagement ? `${engagement.name} · deny network unless scoped` : "Select a project"} open={activeGroup === "project-policy-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "project-policy-settings"}>
      <EngagementPolicySettings />
      <ReportTemplateSettings />
      </SettingsGroup>
      <SettingsGroup id="identity-security-settings" title="Identity & Security" summary={operatorProfiles.find((profile) => profile.active)?.displayName ?? "Operator attribution and local credentials"} open={activeGroup === "identity-security-settings"} onOpen={openSettingsGroup} hidden={embedded && embeddedAdvancedGroup !== "identity-security-settings"}>
      <section className="settings-section" id="operator-settings">
        <div className="section-heading"><div><h2>Operator profiles</h2><p>Local activity attribution</p></div><button className="button primary" type="button" disabled={previewMode} onClick={() => openOperator()}><Plus size={16} /> Add operator</button></div>
        {operatorError && <DiagnosticErrorNotice error={operatorError} fallback="The operator profile operation could not be completed." />}
        {/* Activation changes two profiles' revisions; every row waits for the refreshed list. */}
        {operatorProfiles.length ? <div className="operator-profile-list">{operatorProfiles.map((profile) => <article className={profile.active ? "active" : undefined} key={profile.id}><span className="operator-profile-avatar">{profile.displayName.split(/\s+/).filter(Boolean).slice(0, 2).map((part) => part[0]?.toUpperCase()).join("") || "OP"}</span><div><h3 title={profile.displayName}>{profile.displayName}</h3><p title={`${profile.role || "Local operator"}${profile.email ? ` · ${profile.email}` : ""}`}>{profile.role || "Local operator"}{profile.email ? ` · ${profile.email}` : ""}</p></div>{profile.active ? <span className="operator-active"><Check size={13} /> Active</span> : <button className="button quiet" type="button" disabled={operatorBusy !== undefined} onClick={() => void activateOperator(profile)}>Activate</button>}<button className="icon-button subtle" type="button" aria-label={`Edit ${profile.displayName}`} disabled={operatorBusy !== undefined} onClick={() => openOperator(profile)}><Pencil size={14} /></button><button className="icon-button subtle" type="button" aria-label={`Delete ${profile.displayName}`} title={profile.active ? "Activate another profile before deleting this one" : operatorProfiles.length <= 1 ? "The last operator profile cannot be deleted" : "Delete operator profile"} disabled={operatorBusy !== undefined || profile.active || operatorProfiles.length <= 1} onClick={() => void removeOperator(profile)}><Trash2 size={14} /></button></article>)}</div> : <StandardEmptyState compact icon={<UserRound size={23} />} title="No durable operator profile" explanation="Create a local profile so new evidence has explicit attribution and the workspace can show who is active." />}
      </section>
      <div className="settings-bottom-grid" id="general-settings">
        <DevicePairingSettings api={api} disabled={previewMode} />
        <section className="panel appearance-panel" id="appearance-settings">
          <header className="panel-header compact"><div><h2>Appearance</h2><p>Saved on this device</p></div><Contrast size={19} /></header>
          <div className="theme-options" role="group" aria-label="Color theme">
            {THEME_OPTIONS.map(({ value, label }) => (
              <button key={value} type="button" data-theme-choice={value} aria-label={label} aria-pressed={preference === value} onClick={() => setPreference(value)}><span className="theme-preview" aria-hidden="true"><i /><i /></span><strong>{label}</strong>{preference === value && <small aria-hidden="true">Active</small>}</button>
            ))}
          </div>
          <p className="appearance-help">Zero Classic keeps the original charcoal palette. Zero Dark uses Dark colors.</p>
          <TextSizeControl />
          <TimeZoneControl />
        </section>
        <section className="panel secrets-panel" id="security-settings">
          <header className="panel-header compact"><div><h2>Credential references</h2><p>Secrets never enter agent context</p></div><KeyRound size={19} /></header>
          <StandardEmptyState compact icon={<KeyRound size={23} />} title="Write-only" explanation="Secrets stay in the system vault." />
        </section>
      </div>
      <section className="panel" id="editor-settings">
        <header className="panel-header compact"><div><h2>Code editor preferences</h2><p>Wrapping, auto save, font size, and keybindings on this device</p></div><button className="button secondary" type="button" onClick={() => setEditorPreferencesOpen(true)}>Open editor preferences</button></header>
      </section>
      {editorPreferencesOpen && <EditorPreferencesDialog preferences={editorPreferences} onApply={saveEditorPreferences} onClose={() => setEditorPreferencesOpen(false)} />}
      <PushNotificationSettings api={api} disabled={previewMode} active={activeGroup === "identity-security-settings"} />
      </SettingsGroup>
      <SettingsGroup id="release-settings-group" title="Release" summary="Version and update channel" open={activeGroup === "release-settings-group"} onOpen={openSettingsGroup} bodyClassName="settings-release-body" hidden={embedded && embeddedAdvancedGroup !== "release-settings-group"}><ReleaseSettingsPanel /></SettingsGroup>
      </div>
      </div>
      {adding && (selected || editingProvider) && (
        <ModalSurface as="form" className="provider-dialog" labelledBy="provider-dialog-title" onClose={closeProviderDialog} onSubmit={(event) => void submitProvider(event)}>
            <header><div><small>Provider profile</small><h2 id="provider-dialog-title">{editingProvider ? `Edit ${editingProvider.name}` : "Add model provider"}</h2></div><button className="icon-button subtle" type="button" aria-label="Close provider dialog" disabled={saving} onClick={closeProviderDialog}><X size={17} /></button></header>
            <label>Provider type<select data-autofocus value={dialogProviderType} disabled={Boolean(editingProvider)} onChange={(event) => chooseProvider(event.target.value)}>{!providerCatalog.some((entry) => entry.flavor === dialogProviderType) && <option value={dialogProviderType}>{dialogProviderType}</option>}<optgroup label="Recommended cloud providers">{primaryProviderCatalog.map((entry) => <option value={entry.flavor} key={entry.flavor}>{entry.displayName}</option>)}</optgroup><optgroup label="More providers">{moreProviderCatalog.map((entry) => <option value={entry.flavor} key={entry.flavor}>{entry.displayName}</option>)}</optgroup></select></label>
            {editingProvider && <p className="provider-dialog-note">Provider type and locality are fixed after creation. Other profile settings use revision-safe updates.</p>}
            <label>Profile name<input required value={name} onChange={(event) => setName(event.target.value)} /></label>
            <label>Endpoint<input required={!selected?.defaultBaseUrl} value={endpoint} placeholder={selected?.defaultBaseUrl ?? "https://provider.example/v1"} onChange={(event) => setEndpoint(event.target.value)} /></label>
            {dialogModels.length > 8 && <label>Find model<input type="search" value={modelQuery} placeholder="Search name or model ID" onChange={(event) => setModelQuery(event.target.value)} /></label>}
            <label>Default model<select aria-describedby="provider-model-help" value={model} disabled={!dialogModels.length} onChange={(event) => setModel(event.target.value)}><option value="">{dialogModels.length ? "Automatic (first available model)" : "Discovered after saving"}</option>{filteredDialogModels.map((item) => <option value={item} key={item}>{modelOptionLabel(item, dialogModelDescriptors)}</option>)}</select></label>
            <p className="provider-dialog-note" id="provider-model-help">{dialogModelSummary ?? (dialogModels.length ? "Choose a model reported by this runtime, or leave automatic selection enabled." : "Save the profile to run model discovery. Then edit it to choose a default from the reported models.")}</p>
            <label>Credential<input type="password" autoComplete="new-password" value={credentialSecret} placeholder={editingProvider?.credentialRef || editingProvider?.credentialEnv ? "Leave blank to keep the current credential" : dialogLocal ? "Optional for local services" : "API key or token"} onChange={(event) => setCredentialSecret(event.target.value)} /></label>
            {credentialSecret && (vault.available
              ? <label className="provider-consent"><input type="checkbox" checked={sessionCredential} onChange={(event) => setSessionCredential(event.target.checked)} /><span><strong>Use for this Nebula session only</strong><small>When off, Core saves the secret in the operating-system credential vault. It is never returned or stored in the database.</small></span></label>
              : <p className="provider-dialog-note">{vaultUnavailableNote(vault.state, "credential")}</p>)}
            {dialogProviderType === "openrouter" && <>
              <label>Account management key<input type="password" autoComplete="new-password" value={managementSecret} placeholder={editingManagementRef ? "Leave blank to keep the saved management key" : "Paste a separate OpenRouter management key"} onChange={(event) => setManagementSecret(event.target.value)} /><small>Used only to read total account credits. The inference API key above cannot supply this balance.</small></label>
              {managementSecret && (vault.available
                ? <label className="provider-consent"><input type="checkbox" checked={managementSessionCredential} onChange={(event) => setManagementSessionCredential(event.target.checked)} /><span><strong>Use management key for this Core session only</strong><small>For continuous checks across Core restarts, leave this off so the key is saved in the credential vault.</small></span></label>
                : <p className="provider-dialog-note">{vaultUnavailableNote(vault.state, "management key")} A session key stops working after Core restarts.</p>)}
              {!managementSecret && !editingManagementRef && <p className="provider-dialog-note">Account credit checks remain unavailable until a management key is added.</p>}
            </>}
            {dialogProviderType === "openrouter" && <label className="provider-consent"><input type="checkbox" checked={openrouterZdr} onChange={(event) => setOpenrouterZdr(event.target.checked)} /><span><strong>Require zero data retention (ZDR)</strong><small>Route this profile only through endpoints that do not retain prompts or responses. Fewer models may be available.</small></span></label>}
            {dialogProviderType === "openai" && <label className="provider-consent"><input type="checkbox" checked={openaiDaybreakBlue} onChange={(event) => setOpenaiDaybreakBlue(event.target.checked)} /><span><strong>Request Daybreak Blue</strong><small>Send Daybreak Blue with every OpenAI response request. Your OpenAI project and model must have access; otherwise OpenAI may reject the request.</small></span></label>}
            {dialogProviderType === "openrouter" && <UpstreamProviderPicker
              catalog={upstreamDirectory.length ? upstreamDirectory : upstreamCatalog(editingProvider?.metadata)}
              directoryState={upstreamDirectoryState}
              onReloadDirectory={() => setUpstreamDirectoryReload((value) => value + 1)}
              selected={upstreamProviderIds}
              query={upstreamQuery}
              onQuery={setUpstreamQuery}
              onChange={setUpstreamProviderIds}
              onDraftError={setUpstreamDraftError}
            />}
            <details className="provider-advanced"><summary><span>Advanced provider options</span></summary>
              <div className="provider-section-body">
              <fieldset className="resource-checklist"><legend>Allowed models</legend>{dialogModels.length ? dialogModels.map((item) => <label key={item}><input type="checkbox" checked={selectedModelIds.includes(item)} onChange={(event) => setSelectedModelIds((current) => event.target.checked ? [...new Set([...current, item])] : current.filter((value) => value !== item))} /><span>{item}</span></label>) : <p>Models will appear after the provider health check.</p>}</fieldset>
              <p className="provider-dialog-note">Leave every model unchecked to allow all models reported by the provider. With restrictions enabled, the default is included automatically.</p>
              <div className="resource-form-grid"><label>Context window (tokens)<input type="number" min="1" inputMode="numeric" aria-describedby="provider-window-help" value={contextWindow} placeholder="8192 safe fallback" onChange={(event) => setContextWindow(event.target.value)} /></label><label>Maximum output tokens<input type="number" min="1" inputMode="numeric" aria-describedby="provider-output-help" value={maxOutputTokens} placeholder="Sized from the model" onChange={(event) => setMaxOutputTokens(event.target.value)} /></label></div>
              <p className="provider-dialog-note" id="provider-window-help">Leave blank to use the model's published window. Conversations compact at 60% of available input capacity after reserving reply tokens. A value here caps the window.</p>
              <p className="provider-dialog-note" id="provider-output-help">Leave blank to size each reply from the model: its published output limit, up to a quarter of the context window (at least 8,192 tokens), or 2,048 when the window is unknown. A value here caps every reply.</p>
              {dialogProviderType === "vertex" && <div className="resource-form-grid"><label>Google Cloud project<input required value={vertexProject} placeholder="my-security-project" onChange={(event) => setVertexProject(event.target.value)} /></label><label>Vertex location<input required value={vertexLocation} placeholder="us-central1" onChange={(event) => setVertexLocation(event.target.value)} /></label></div>}
              {dialogProviderType === "bedrock" && <label>AWS region<input value={awsRegion} placeholder="Uses the ambient AWS region when blank" onChange={(event) => setAwsRegion(event.target.value)} /></label>}
              <label>Credential environment variable<input value={credentialEnv} pattern="[A-Za-z_][A-Za-z0-9_]*" placeholder={dialogLocal ? "Optional for authenticated local gateways" : "For example, OPENAI_API_KEY"} autoCapitalize="none" spellCheck={false} onChange={(event) => { setCredentialEnv(event.target.value); if (event.target.value) setCredentialSystemd(""); }} /></label>
              <label>systemd service credential<input value={credentialSystemd} pattern="[A-Za-z0-9_.-]{1,128}" placeholder="For unattended Core services" autoCapitalize="none" spellCheck={false} onChange={(event) => { setCredentialSystemd(event.target.value); if (event.target.value) setCredentialEnv(""); }} /><small>Core reads this name only from systemd’s protected credentials directory.</small></label>
              {!dialogLocal && <label className="provider-consent"><input type="checkbox" checked={permitsSensitiveData} onChange={(event) => { setPermitsSensitiveData(event.target.checked); if (!event.target.checked) setAutoShareToolResults(false); }} /><span><strong>Allow project and document data</strong><small>Automatically permit bounded excerpts for knowledge-enabled requests. Local-only items remain blocked.</small></span></label>}
              {!dialogLocal && permitsSensitiveData && <label className="provider-consent"><input type="checkbox" checked={autoShareToolResults} onChange={(event) => setAutoShareToolResults(event.target.checked)} /><span><strong>Share tool results without asking each turn</strong><small>Standing consent for bounded tool inputs and results. Canonical output stays local and risky calls still require approval.</small></span></label>}
            </div>
            </details>
            <p className="provider-dialog-note">{dialogLocal ? "Local-only profile. Nebula will not route it to a cloud fallback." : credentialSecret ? sessionCredential || !vault.available ? "The credential will remain only in Core memory for this session." : "The credential will be stored in the operating-system vault; only an opaque reference is saved." : credentialSystemd ? `Core will resolve systemd:${credentialSystemd} from its protected service credentials.` : credentialEnv ? `Core will resolve env:${credentialEnv}; the secret value is never saved in this profile.` : editingProvider?.credentialRef ? "The current write-only credential reference will be retained." : "Ambient provider credentials remain available for supported services."}</p>
            {selected?.notes && <p className="provider-dialog-note">{selected.notes}</p>}
            <p className="provider-dialog-note">Saving performs only liveness and model discovery. Tool calling is verified later, when you enable automation.</p>
            {formError && <DiagnosticErrorNotice error={formError} fallback="The form could not be saved." compact />}
            {formValidationError && <InlineValidationNotice message={formValidationError} />}
            <footer><button className="button secondary" type="button" disabled={saving} onClick={closeProviderDialog}>Cancel</button><button className="button primary" type="submit" disabled={saving || !name.trim() || (dialogProviderType === "vertex" && (!vertexProject.trim() || !vertexLocation.trim()))}>{saving ? "Saving…" : editingProvider ? "Save provider" : "Add provider"}</button></footer>
        </ModalSurface>
      )}
      {operatorDialog && <ModalSurface as="form" className="provider-dialog resource-dialog" labelledBy="operator-dialog-title" onClose={() => setOperatorDialog(false)} onSubmit={(event) => void submitOperator(event)}><header><div><small>Local attribution</small><h2 id="operator-dialog-title">{editingOperator ? "Edit operator" : "Add operator"}</h2></div><button className="icon-button subtle" type="button" aria-label="Close operator dialog" onClick={() => setOperatorDialog(false)}><X size={17} /></button></header><label>Display name<input required data-autofocus value={operatorName} onChange={(event) => setOperatorName(event.target.value)} /></label><label>Email<input type="email" value={operatorEmail} onChange={(event) => setOperatorEmail(event.target.value)} /></label><label>Role<input value={operatorRole} placeholder="Project lead, analyst…" onChange={(event) => setOperatorRole(event.target.value)} /></label><p className="provider-dialog-note">This identity is stored locally for attribution only. It is not an authentication account and grants no permissions.</p>{operatorError && <DiagnosticErrorNotice error={operatorError} fallback="The operator profile could not be saved." compact />}<footer><button className="button secondary" type="button" onClick={() => setOperatorDialog(false)}>Cancel</button><button className="button primary" type="submit" disabled={Boolean(operatorBusy) || !operatorName.trim()}>{operatorBusy ? "Saving…" : "Save operator"}</button></footer></ModalSurface>}
    </div>
  );
}

/** Which zone Butler check-ins, Needs you requests and other event times use. Eastern by default. */
function TimeZoneControl() {
  const preference = useTimeZonePreference();
  const zones = useMemo(() => {
    const common = new Set(COMMON_TIME_ZONES.map((zone) => zone.value));
    return supportedTimeZones().filter((zone) => !common.has(zone));
  }, []);
  const deviceZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const sample = formatTimestamp(new Date(), preference);
  return (
    <div className="time-zone-control">
      <label>
        <span>Time zone</span>
        <select aria-label="Time zone for timestamps" value={preference} onChange={(event) => { setTimeZonePreference(event.target.value); announceSettingsSaved("Time zone saved on this device."); }}>
          <option value={DEVICE_TIME_ZONE}>This device{deviceZone ? ` (${deviceZone})` : ""}</option>
          <optgroup label="Common">{COMMON_TIME_ZONES.map((zone) => <option key={zone.value} value={zone.value}>{zone.label}{zone.value === DEFAULT_TIME_ZONE ? " · default" : ""}</option>)}</optgroup>
          {zones.length > 0 && <optgroup label="All time zones">{zones.map((zone) => <option key={zone} value={zone}>{zone.replaceAll("_", " ")}</option>)}</optgroup>}
        </select>
      </label>
      <p className="appearance-help">Butler check-ins, Needs you requests and event times show in this zone{sample ? `, e.g. ${sample}` : ""}.</p>
    </div>
  );
}

function TextSizeControl() {
  const { zoom, supported, change } = useUiZoom();
  const modifier = /mac|iphone|ipad/i.test(navigator.platform || navigator.userAgent) ? "⌘" : "Ctrl";
  if (!supported) {
    return <p className="appearance-help text-size-help">Text size: use your browser zoom ({modifier} + / {modifier} −).</p>;
  }
  const percent = `${Math.round(zoom * 100)}%`;
  return (
    <div className="text-size-control" role="group" aria-label="Text size">
      <span>Text size</span>
      <button className="icon-button subtle" type="button" aria-label="Decrease text size" title={`Decrease text size (${modifier} −)`} disabled={zoom <= UI_ZOOM_STEPS[0]} onClick={() => change("out")}><Minus size={15} aria-hidden="true" /></button>
      <output aria-live="polite" aria-label="Current text size">{percent}</output>
      <button className="icon-button subtle" type="button" aria-label="Increase text size" title={`Increase text size (${modifier} +)`} disabled={zoom >= UI_ZOOM_STEPS[UI_ZOOM_STEPS.length - 1]} onClick={() => change("in")}><Plus size={15} aria-hidden="true" /></button>
      <button className="icon-button subtle" type="button" aria-label="Reset text size" title={`Reset text size (${modifier} 0)`} disabled={zoom === UI_ZOOM_DEFAULT} onClick={() => change("reset")}><RotateCcw size={14} aria-hidden="true" /></button>
    </div>
  );
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string" && item.trim() !== "") : [];
}
