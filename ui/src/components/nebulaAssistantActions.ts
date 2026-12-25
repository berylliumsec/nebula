import type { ChatStreamEvent, HarnessProfile, ReportFieldValue } from "../api/types";
import { THEME_OPTIONS, isThemePreference, type ThemePreference } from "../state/ThemeContext";
import { settingCatalog, type SettingCatalogEntry } from "../settingsCatalog";
import { assistantDestination, type AssistantDestination } from "../assistantDestinations";

type Runtime = { kind: "provider" | "harness"; id: string; model: string };
export type ProjectMode = "docker" | "host";
export type ProjectScopeMode = "bounded" | "all_destinations" | "allow_all";
export type SettingClientAction =
  | { kind: "artifact_download"; projectId: string; artifactId: string; expectedRevision: number; ownerKind: "tool_call" | "execution"; ownerId: string; sha256: string; size: number; filename: string }
  | { kind: "execution_refresh"; projectId: string; executionId: string }
  | { kind: "result_delete"; projectId: string; resultId: string; expectedRevision: number; title: string }
  | { kind: "bookmarks_refresh"; projectId: string; sessionId: string }
  | { kind: "guides_refresh"; projectId: string }
  | { kind: "records_refresh"; projectId: string; resource: "assets" | "findings" | "evidence" }
  | { kind: "note_saved"; projectId: string; noteId: string; title: string; revision: number; operation: "created" | "updated" }
  | { kind: "note_delete"; projectId: string; noteId: string; name: string; expectedRevision: number }
  | { kind: "settings_profile_refresh"; projectId: string; resource: "providers" | "harnesses" | "mcp-servers" | "runner-profiles" | "ssh-environments" | "operator-profiles" }
  | { kind: "runtime_settings_refresh"; projectId: string; resource: "web-search" | "setup" | "automation-runtime" }
  | { kind: "post_tool_refresh"; projectId: string }
  | { kind: "butler_interval_refresh"; projectId: string }
  | { kind: "butler_night_mode_refresh"; projectId: string }
  | { kind: "butler_goal_models_refresh"; projectId: string }
  | { kind: "host_cpu_budget_refresh"; projectId: string }
  | { kind: "host_pressure_refresh"; projectId: string }
  | { kind: "open_setting"; setting: SettingCatalogEntry }
  | { kind: "navigate"; destination: AssistantDestination }
  | { kind: "device_theme"; theme: ThemePreference }
  | { kind: "project_execution_mode"; mode: ProjectMode; from?: ProjectMode }
  | { kind: "project_scope"; changes: Record<string, unknown> }
  | { kind: "headless_session"; action: "start" | "stop" }
  | { kind: "project_create"; name: string; description: string; clientName: string; requestId: string }
  | { kind: "project_create_linked"; sourceProjectId: string; name: string; description: string; clientName: string; requestId: string }
  | { kind: "project_relink"; sourceProjectId: string; projectId: string; expectedRevision: number; name: string }
  | { kind: "project_rename"; projectId: string; expectedRevision: number; oldName: string; name: string }
  | { kind: "project_archive" | "project_restore" | "project_delete"; projectId: string; expectedRevision: number; name: string }
  | { kind: "chat_export"; projectId: string; sessionId: string; expectedRevision: number }
  | { kind: "storage_enroll"; projectId: string }
  | { kind: "storage_rotate" | "storage_revoke"; projectId: string; sourceId: string; expectedRevision: number; name: string }
  | { kind: "storage_configure_reporting"; projectId: string; sourceId: string; expectedRevision: number; name: string; changes: {enabled?: boolean; reporting_interval_seconds?: number} }
  | { kind: "storage_edit_callbacks"; projectId: string; sourceId: string; expectedRevision: number; name: string }
  | { kind: "device_pair"; projectId: string }
  | { kind: "device_revoke"; projectId: string; deviceId: string; name: string; expectedCreatedAt: string }
  | { kind: "credential_create"; projectId: string }
  | { kind: "credential_delete"; projectId: string; reference: string }
  | { kind: "provider_attach_credential"; projectId: string; providerId: string; name: string; expectedRevision: number; reference: string; slot: "inference" | "management" }
  | { kind: "harness_attach_credential"; projectId: string; harnessId: string; name: string; expectedRevision: number; reference: string; authMode: "secret_ref" | "endpoint_bearer" }
  | { kind: "mcp_attach_credential"; projectId: string; serverId: string; name: string; transport: "stdio" | "streamable_http"; expectedRevision: number; reference: string; slot: "bearer" | "header" | "environment"; key?: string }
  | { kind: "diagnostics_export"; projectId: string }
  | { kind: "workspace_delete"; projectId: string; path: string; expectedSha256: string }
  | { kind: "workspace_download"; projectId: string; path: string; expectedSha256: string; size: number }
  | { kind: "workspace_upload"; projectId: string; directory: string; expectedDirectoryIdentity: string }
  | { kind: "workspace_delete_directory"; projectId: string; path: string; expectedEntryIdentity: string }
  | { kind: "notebook_index_connect" | "notebook_index_remove"; projectId: string; expectedProjectRevision: number }
  | { kind: "library_add"; projectId: string }
  | { kind: "source_add"; projectId: string; inputKind: "file" | "url" }
  | { kind: "source_download" | "source_reindex" | "source_remove"; projectId: string; sourceId: string; expectedRevision: number; name: string }
  | { kind: "library_download" | "library_reindex" | "library_remove"; projectId: string; itemId: string; expectedRevision: number; name: string }
  | { kind: "evidence_upload"; projectId: string }
  | { kind: "evidence_download"; projectId: string; evidenceId: string; expectedRevision: number; title: string; expectedSha256: string }
  | { kind: "report_create"; projectId: string; reportId: string; title: string; executiveSummary: string; findingIds: string[]; observationIds: string[]; templateId?: string; goalSessionIds?: string[] }
  | { kind: "report_update"; projectId: string; reportId: string; expectedRevision: number; title?: string; status?: "draft" | "review"; executiveSummary?: string; findingIds?: string[]; observationIds?: string[]; goalSessionIds?: string[]; fieldValues?: Record<string, ReportFieldValue> }
  | { kind: "report_transform_note"; projectId: string; reportId: string; expectedRevision: number; observationId: string; expectedSourceRevision: number; instruction: string }
  | { kind: "report_signoff" | "report_export_pdf"; projectId: string; reportId: string; expectedRevision: number }
  | { kind: "report_delete"; projectId: string; reportId: string; expectedRevision: number; title: string }
  | { kind: "report_export_bundle"; projectId: string; expectedProjectRevision: number }
  | { kind: "terminal_stop"; projectId: string; sessionId: string; expectedCreatedAt: string };

export interface AssistantWorkReceipt { url: string; content: string }

function validWorkspacePath(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 4096
    && !value.startsWith("/") && !value.includes("\\") && !value.includes("\0")
    && value.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

function validWorkspaceDirectory(value: unknown): value is string {
  return value === "" || validWorkspacePath(value);
}

const uuidPattern = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;

function validReportReferences(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 500
    && value.every((item) => typeof item === "string" && uuidPattern.test(item))
    && new Set(value).size === value.length;
}

function validReportGoals(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 20
    && value.every((item) => typeof item === "string" && item.length > 0 && item.length <= 200)
    && new Set(value).size === value.length;
}

function validReportFieldValues(value: unknown): value is Record<string, ReportFieldValue> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const entries = Object.entries(value);
  return entries.length <= 100 && entries.every(([key, item]) => /^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(key)
    && (typeof item === "boolean"
      || (typeof item === "string" && item.length <= 100_000)
      || (Array.isArray(item) && item.length <= 100 && item.every((entry) => typeof entry === "string" && entry.length <= 500))));
}

function validNoteReferences(value: unknown): value is string[] {
  return Array.isArray(value) && value.length <= 500 && new Set(value).size === value.length
    && value.every(item => typeof item === "string" && item.length > 0 && item.length <= 200 && !/[\x00-\x1f]/.test(item));
}

function butlerGatewayOperation(event: Extract<ChatStreamEvent, {type: "tool_completed"}>, projectId?: string): string | undefined {
  const gateway = event.capability === "nebula.capabilities.change"
    || event.capability === "nebula_capabilities_change"
    || /^nebula_capabilities_change_[0-9a-f]{10,}$/.test(event.capability);
  if (!gateway || !projectId || event.receipt?.butler_project_id !== projectId) return undefined;
  return typeof event.receipt.butler_operation === "string" ? event.receipt.butler_operation : undefined;
}

/** Derive a project-local destination from a successful Core tool receipt. */
export function assistantWorkReceipt(event: ChatStreamEvent, projectId: string): AssistantWorkReceipt | undefined {
  if (event.type !== "tool_completed" || !["complete", "completed", "succeeded"].includes(event.status)) return undefined;
  const operation = butlerGatewayOperation(event, projectId) ?? event.capability;
  const chat = ["nebula.work.start_chat", "nebula.work.create_goal_conversation", "nebula.work.create_goal_child", "nebula_work_start_chat"].includes(operation)
    || /^nebula_work_start_chat_[0-9a-f]{10,}$/.test(operation);
  const mission = ["nebula.work.start_mission", "nebula.work.retry_mission", "nebula_work_start_mission"].includes(operation)
    || /^nebula_work_start_mission_[0-9a-f]{10,}$/.test(operation);
  if (!chat && !mission) return undefined;
  const id = event.receipt?.[chat ? "session_id" : "run_id"];
  if (typeof id !== "string" || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(id)) return undefined;
  const url = `/projects/${encodeURIComponent(projectId)}/workbench?view=${chat ? "chat&session" : "missions&mission"}=${encodeURIComponent(id)}`;
  return { url, content: chat ? `Chat started. [Open chat](${url})` : `Mission saved. [Open mission](${url})` };
}

const scopeFields = new Set([
  "mode", "allowed_cidrs", "allowed_domains", "allowed_urls", "allowed_ports",
  "not_before", "not_after", "prohibited_actions", "local_only", "tool_suggestions",
  "on_demand_tools", "web_search", "web_search_discloses_scope", "always_loaded_tools",
  "max_concurrency",
]);

export function validScopeChanges(value: unknown): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const entries = Object.entries(value);
  if (!entries.length || entries.some(([name]) => !scopeFields.has(name))) return false;
  return entries.every(([name, field]) => {
    if (name === "mode") return ["bounded", "all_destinations", "allow_all"].includes(String(field));
    if (["not_before", "not_after"].includes(name)) return field === null || typeof field === "string";
    if (name === "max_concurrency") return Number.isInteger(field) && Number(field) >= 1 && Number(field) <= 256;
    if (["local_only", "tool_suggestions", "on_demand_tools", "web_search", "web_search_discloses_scope"].includes(name)) return typeof field === "boolean";
    if (!Array.isArray(field)) return false;
    return field.every((item) => name === "allowed_ports" ? Number.isInteger(item) && item >= 1 && item <= 65535 : typeof item === "string");
  });
}

/** Accept only a completed, scoped tool receipt as a browser action. */
export function settingClientAction(event: ChatStreamEvent, projectId?: string): SettingClientAction | undefined {
  if (event.type !== "tool_completed" || !["complete", "completed", "succeeded"].includes(event.status)) return undefined;
  const receipt = event.receipt;
  if (receipt?.state !== "pending_browser_apply" && receipt?.state !== "core_settings_saved" && receipt?.state !== "core_records_saved" && receipt?.state !== "core_project_data_saved" && receipt?.state !== "core_execution_saved") return undefined;
  if ((event.capability === "nebula.capabilities.change" || event.capability === "nebula_capabilities_change"
    || /^nebula_capabilities_change_[0-9a-f]{10,}$/.test(event.capability))
    && !butlerGatewayOperation(event, projectId)) return undefined;
  const operation = butlerGatewayOperation(event, projectId) ?? event.capability;
  const action = receipt.client_action;
  if (!action || typeof action !== "object" || Array.isArray(action)) return undefined;
  const value = action as Record<string, unknown>;
  const projectAction = event.capability === "nebula.capabilities.change"
    || event.capability === "nebula_capabilities_change"
    || /^nebula_capabilities_change_[0-9a-f]{10,}$/.test(event.capability);
  if (receipt.state === "core_execution_saved") {
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.inspect.cancel_execution" && receipt.read_back === true
        && value.kind === "execution_refresh" && validNoteReferences([value.execution_id])) {
      return {kind: "execution_refresh", projectId, executionId: value.execution_id as string};
    }
    return undefined;
  }
  if (receipt.state === "core_project_data_saved") {
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.data.set_guide_progress" && receipt.read_back === true
        && value.kind === "guides_refresh") return {kind: "guides_refresh", projectId};
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.data.set_bookmark" && receipt.read_back === true
        && value.kind === "bookmarks_refresh" && validNoteReferences([value.session_id])) {
      return {kind: "bookmarks_refresh", projectId, sessionId: value.session_id as string};
    }
    return undefined;
  }
  if (receipt.state === "core_records_saved") {
    // Core wrote and read back the note itself; the browser only refreshes Notes.
    const noteOperation = operation === "nebula.notes.create" ? "created" : operation === "nebula.notes.update" ? "updated" : undefined;
    if (noteOperation && projectAction && typeof projectId === "string" && value.project_id === projectId
        && receipt.read_back === true && value.kind === "note_saved" && value.operation === noteOperation
        && validNoteReferences([value.note_id]) && typeof value.title === "string" && value.title.trim().length > 0
        && value.title.length <= 500 && Number.isInteger(value.revision) && Number(value.revision) >= 1) {
      return {kind: "note_saved", projectId, noteId: value.note_id as string, title: value.title,
        revision: Number(value.revision), operation: noteOperation};
    }
    const resource = value.resource;
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && receipt.read_back === true && value.kind === "records_refresh"
        && ((resource === "assets" && operation === "nebula.assets.create")
          || (resource === "findings" && ["nebula.findings.create", "nebula.findings.update"].includes(operation))
          || (resource === "evidence" && operation === "nebula.workspace.preserve_evidence"))) {
      return {kind: "records_refresh", projectId, resource};
    }
    return undefined;
  }
  if (receipt.state === "core_settings_saved") {
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "host_cpu_budget_refresh") return {kind: "host_cpu_budget_refresh", projectId};
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "host_pressure_refresh") return {kind: "host_pressure_refresh", projectId};
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "runtime_settings_refresh"
        && (value.resource === "web-search" || value.resource === "setup" || value.resource === "automation-runtime")) {
      return {kind: "runtime_settings_refresh", projectId, resource: value.resource};
    }
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && (operation === "nebula.settings.api_request" || operation === "nebula.settings.set_post_tool") && receipt.read_back === true
        && value.kind === "post_tool_refresh") return {kind: "post_tool_refresh", projectId};
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "butler_interval_refresh") {
      return {kind: "butler_interval_refresh", projectId};
    }
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "butler_night_mode_refresh") {
      return {kind: "butler_night_mode_refresh", projectId};
    }
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "butler_goal_models_refresh") {
      return {kind: "butler_goal_models_refresh", projectId};
    }
    if (projectAction && typeof projectId === "string" && value.project_id === projectId
        && operation === "nebula.settings.api_request" && receipt.read_back === true
        && value.kind === "settings_profile_refresh"
        && (value.resource === "providers" || value.resource === "harnesses" || value.resource === "mcp-servers"
          || value.resource === "runner-profiles" || value.resource === "ssh-environments" || value.resource === "operator-profiles")) {
      return {kind: "settings_profile_refresh", projectId, resource: value.resource};
    }
    return undefined;
  }
  if (projectAction && typeof projectId === "string" && value.project_id === projectId) {
    if (operation === "nebula.inspect.download_artifact" && value.kind === "artifact_download"
        && validNoteReferences([value.artifact_id, value.owner_id])
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && (value.owner_kind === "tool_call" || value.owner_kind === "execution")
        && typeof value.sha256 === "string" && /^[0-9a-f]{64}$/.test(value.sha256)
        && Number.isInteger(value.size) && Number(value.size) >= 0 && Number(value.size) <= 20 * 1024 * 1024
        && typeof value.filename === "string" && value.filename.length > 0 && value.filename.length <= 255) {
      return {kind: "artifact_download", projectId, artifactId: value.artifact_id as string, ownerKind: value.owner_kind,
        ownerId: value.owner_id as string, expectedRevision: Number(value.expected_revision), sha256: value.sha256, size: Number(value.size), filename: value.filename};
    }
    if (operation === "nebula.data.delete_result" && value.kind === "result_delete"
        && validNoteReferences([value.result_id]) && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.title === "string" && value.title.trim().length > 0 && value.title.length <= 200) {
      return {kind: "result_delete", projectId, resultId: value.result_id as string, title: value.title, expectedRevision: Number(value.expected_revision)};
    }
    const noteId = typeof value.note_id === "string" && value.note_id.length > 0 && value.note_id.length <= 200
      && !/[\x00-\x1f]/.test(value.note_id) ? value.note_id : undefined;
    if (operation === "nebula.notes.delete" && value.kind === "note_delete" && noteId
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.name === "string" && value.name.length <= 500) {
      return {kind: "note_delete", projectId, noteId, name: value.name, expectedRevision: Number(value.expected_revision)};
    }
    if (operation === "nebula.sources.add" && value.kind === "source_add"
        && ["file", "url"].includes(String(value.input_kind))) {
      return {kind: "source_add", projectId, inputKind: value.input_kind as "file" | "url"};
    }
    const sourceKind = operation === "nebula.sources.download" ? "source_download"
      : operation === "nebula.sources.reindex" ? "source_reindex"
      : operation === "nebula.sources.remove" ? "source_remove" : undefined;
    if (sourceKind && value.kind === sourceKind && typeof value.source_id === "string" && uuidPattern.test(value.source_id)
        && typeof value.name === "string" && value.name.length > 0 && value.name.length <= 500
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1) {
      return {kind: sourceKind, projectId, sourceId: value.source_id, name: value.name, expectedRevision: Number(value.expected_revision)};
    }
    if (operation === "nebula.diagnostics.export" && value.kind === "diagnostics_export") {
      return {kind: "diagnostics_export", projectId};
    }
    if (operation === "nebula.credentials.create" && value.kind === "credential_create") {
      return {kind: "credential_create", projectId};
    }
    if (operation === "nebula.credentials.delete" && value.kind === "credential_delete"
        && typeof value.reference === "string"
        && /^(?:vault|session):[0-9a-f]{32}$/.test(value.reference)) {
      return {kind: "credential_delete", projectId, reference: value.reference};
    }
    if (operation === "nebula.providers.attach_credential" && value.kind === "provider_attach_credential"
        && typeof value.provider_id === "string" && uuidPattern.test(value.provider_id)
        && typeof value.name === "string" && value.name.trim().length > 0 && value.name.length <= 200
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.credential_ref === "string"
        && /^(?:vault|session):[0-9a-f]{32}$/.test(value.credential_ref)
        && (value.slot === "inference" || value.slot === "management")) {
      return {kind: "provider_attach_credential", projectId, providerId: value.provider_id,
        name: value.name, expectedRevision: Number(value.expected_revision),
        reference: value.credential_ref, slot: value.slot};
    }
    if (operation === "nebula.harnesses.attach_credential" && value.kind === "harness_attach_credential"
        && typeof value.harness_id === "string" && uuidPattern.test(value.harness_id)
        && typeof value.name === "string" && value.name.trim().length > 0 && value.name.length <= 200
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.credential_ref === "string"
        && /^(?:vault|session):[0-9a-f]{32}$/.test(value.credential_ref)
        && (value.auth_mode === "secret_ref" || value.auth_mode === "endpoint_bearer")) {
      return {kind: "harness_attach_credential", projectId, harnessId: value.harness_id,
        name: value.name, expectedRevision: Number(value.expected_revision),
        reference: value.credential_ref, authMode: value.auth_mode};
    }
    if (operation === "nebula.mcp.attach_credential" && value.kind === "mcp_attach_credential"
        && typeof value.server_id === "string" && uuidPattern.test(value.server_id)
        && typeof value.name === "string" && /^[A-Za-z0-9._-]{1,200}$/.test(value.name)
        && (value.transport === "stdio" || value.transport === "streamable_http")
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.credential_ref === "string"
        && /^(?:vault|session):[0-9a-f]{32}$/.test(value.credential_ref)
        && (value.slot === "bearer" || value.slot === "header" || value.slot === "environment")
        && (value.slot === "environment") === (value.transport === "stdio")
        && (value.slot === "bearer" ? value.key == null
          : typeof value.key === "string" && value.key.length <= 200
            && (value.slot === "header" ? /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/.test(value.key)
              : /^[A-Za-z_][A-Za-z0-9_]*$/.test(value.key)))) {
      return {kind: "mcp_attach_credential", projectId, serverId: value.server_id,
        name: value.name, transport: value.transport, expectedRevision: Number(value.expected_revision),
        reference: value.credential_ref, slot: value.slot, key: value.key as string | undefined};
    }
    if (operation === "nebula.devices.pair" && value.kind === "device_pair") {
      return {kind: "device_pair", projectId};
    }
    if (operation === "nebula.devices.revoke" && value.kind === "device_revoke"
        && typeof value.device_id === "string" && uuidPattern.test(value.device_id)
        && typeof value.name === "string" && value.name.trim().length > 0 && value.name.length <= 200
        && typeof value.expected_created_at === "string"
        && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/.test(value.expected_created_at)
        && Number.isFinite(Date.parse(value.expected_created_at))) {
      return {kind: "device_revoke", projectId, deviceId: value.device_id,
        name: value.name, expectedCreatedAt: value.expected_created_at};
    }
    if (operation === "nebula.storage.enroll" && value.kind === "storage_enroll") {
      return {kind: "storage_enroll", projectId};
    }
    const storageKind = operation === "nebula.storage.rotate" ? "storage_rotate"
      : operation === "nebula.storage.revoke" ? "storage_revoke"
      : operation === "nebula.storage.configure_reporting" ? "storage_configure_reporting"
      : operation === "nebula.storage.edit_callbacks" ? "storage_edit_callbacks" : undefined;
    if (storageKind && value.kind === storageKind
        && typeof value.source_id === "string" && uuidPattern.test(value.source_id)
        && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
        && typeof value.name === "string" && value.name.trim().length > 0 && value.name.length <= 200) {
      const base = {projectId, sourceId: value.source_id,
        expectedRevision: Number(value.expected_revision), name: value.name};
      if (storageKind === "storage_configure_reporting") {
        const changes = value.changes;
        if (!changes || typeof changes !== "object" || Array.isArray(changes)) return undefined;
        const fields = Object.keys(changes);
        if (!fields.length || fields.some((field) => !["enabled", "reporting_interval_seconds"].includes(field))) return undefined;
        const requested = changes as Record<string, unknown>;
        if ("enabled" in requested && typeof requested.enabled !== "boolean") return undefined;
        if ("reporting_interval_seconds" in requested
            && (!Number.isInteger(requested.reporting_interval_seconds) || Number(requested.reporting_interval_seconds) < 60
              || Number(requested.reporting_interval_seconds) > 604800)) return undefined;
        return {kind: storageKind, ...base, changes: requested as {enabled?: boolean; reporting_interval_seconds?: number}};
      }
      return {kind: storageKind, ...base};
    }
  }
  if (projectAction && operation === "nebula.terminal.stop" && value.kind === "terminal_stop"
      && typeof projectId === "string" && value.project_id === projectId
      && typeof value.session_id === "string" && uuidPattern.test(value.session_id)
      && typeof value.expected_created_at === "string"
      && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/.test(value.expected_created_at)
      && Number.isFinite(Date.parse(value.expected_created_at))) {
    return {kind: "terminal_stop", projectId, sessionId: value.session_id,
      expectedCreatedAt: value.expected_created_at};
  }
  if (projectAction && typeof projectId === "string" && value.project_id === projectId
      && operation.startsWith("nebula.reports.")) {
    const reportId = typeof value.report_id === "string" && uuidPattern.test(value.report_id) ? value.report_id : undefined;
    const revision = Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
      ? Number(value.expected_revision) : undefined;
    if (operation === "nebula.reports.export_bundle" && value.kind === "report_export_bundle"
        && Number.isInteger(value.expected_project_revision) && Number(value.expected_project_revision) >= 1) {
      return {kind: "report_export_bundle", projectId, expectedProjectRevision: Number(value.expected_project_revision)};
    }
    if (!reportId) return undefined;
    if (operation === "nebula.reports.create" && value.kind === "report_create"
        && typeof value.title === "string" && value.title.trim().length > 0 && value.title.length <= 500
        && typeof value.executive_summary === "string" && value.executive_summary.length <= 100_000
        && validReportReferences(value.finding_ids) && validReportReferences(value.observation_ids)
        && (value.template_id === undefined || (typeof value.template_id === "string" && uuidPattern.test(value.template_id)))
        && (value.goal_session_ids === undefined || validReportGoals(value.goal_session_ids))) {
      return {kind: "report_create", projectId, reportId, title: value.title,
        executiveSummary: value.executive_summary, findingIds: value.finding_ids, observationIds: value.observation_ids,
        ...(value.template_id !== undefined ? {templateId: value.template_id as string} : {}),
        ...(value.goal_session_ids !== undefined ? {goalSessionIds: value.goal_session_ids as string[]} : {})};
    }
    if (operation === "nebula.reports.update" && value.kind === "report_update" && revision) {
      const changes = ["title", "status", "executive_summary", "finding_ids", "observation_ids", "goal_session_ids", "field_values"]
        .filter((field) => Object.hasOwn(value, field));
      if (!changes.length || (value.title !== undefined && (typeof value.title !== "string" || !value.title.trim() || value.title.length > 500))
          || (value.status !== undefined && value.status !== "draft" && value.status !== "review")
          || (value.executive_summary !== undefined && (typeof value.executive_summary !== "string" || value.executive_summary.length > 100_000))
          || (value.finding_ids !== undefined && !validReportReferences(value.finding_ids))
          || (value.observation_ids !== undefined && !validReportReferences(value.observation_ids))
          || (value.goal_session_ids !== undefined && !validReportGoals(value.goal_session_ids))
          || (value.field_values !== undefined && !validReportFieldValues(value.field_values))) return undefined;
      return {kind: "report_update", projectId, reportId, expectedRevision: revision,
        ...(value.title !== undefined ? {title: value.title as string} : {}),
        ...(value.status !== undefined ? {status: value.status as "draft" | "review"} : {}),
        ...(value.executive_summary !== undefined ? {executiveSummary: value.executive_summary as string} : {}),
        ...(value.finding_ids !== undefined ? {findingIds: value.finding_ids as string[]} : {}),
        ...(value.observation_ids !== undefined ? {observationIds: value.observation_ids as string[]} : {}),
        ...(value.goal_session_ids !== undefined ? {goalSessionIds: value.goal_session_ids as string[]} : {}),
        ...(value.field_values !== undefined ? {fieldValues: value.field_values as Record<string, ReportFieldValue>} : {})};
    }
    if (operation === "nebula.reports.transform_note" && value.kind === "report_transform_note" && revision
        && typeof value.observation_id === "string" && uuidPattern.test(value.observation_id)
        && Number.isInteger(value.expected_source_revision) && Number(value.expected_source_revision) >= 1
        && typeof value.instruction === "string" && value.instruction.trim().length > 0 && value.instruction.length <= 4000) {
      return {kind: "report_transform_note", projectId, reportId, expectedRevision: revision,
        observationId: value.observation_id, expectedSourceRevision: Number(value.expected_source_revision),
        instruction: value.instruction.trim()};
    }
    if (revision && operation === "nebula.reports.signoff" && value.kind === "report_signoff") {
      return {kind: "report_signoff", projectId, reportId, expectedRevision: revision};
    }
    if (revision && operation === "nebula.reports.delete" && value.kind === "report_delete"
        && typeof value.title === "string" && value.title.trim().length > 0 && value.title.length <= 500) {
      return {kind: "report_delete", projectId, reportId, expectedRevision: revision, title: value.title};
    }
    if (revision && operation === "nebula.reports.export_pdf" && value.kind === "report_export_pdf") {
      return {kind: "report_export_pdf", projectId, reportId, expectedRevision: revision};
    }
    return undefined;
  }
  if (projectAction && operation === "nebula.chats.export" && value.kind === "chat_export"
      && typeof projectId === "string" && value.project_id === projectId
      && typeof value.session_id === "string"
      && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value.session_id)
      && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1) {
    return {kind: "chat_export", projectId, sessionId: value.session_id, expectedRevision: Number(value.expected_revision)};
  }
  if (projectAction && typeof projectId === "string" && value.project_id === projectId
      && validWorkspacePath(value.path) && typeof value.expected_sha256 === "string"
      && /^[0-9a-f]{64}$/.test(value.expected_sha256)) {
    if (operation === "nebula.workspace.delete_file" && value.kind === "workspace_delete") {
      return {kind: "workspace_delete", projectId, path: value.path, expectedSha256: value.expected_sha256};
    }
    if (operation === "nebula.workspace.download_file" && value.kind === "workspace_download"
        && Number.isSafeInteger(value.size) && Number(value.size) >= 0) {
      return {kind: "workspace_download", projectId, path: value.path,
        expectedSha256: value.expected_sha256, size: Number(value.size)};
    }
  }
  if (projectAction && typeof projectId === "string" && value.project_id === projectId) {
    const indexKind = operation === "nebula.notebook.connect_file_index" ? "notebook_index_connect"
      : operation === "nebula.notebook.remove_file_index" ? "notebook_index_remove" : undefined;
    if (indexKind && value.kind === indexKind && Number.isInteger(value.expected_project_revision)
        && Number(value.expected_project_revision) >= 1) {
      return {kind: indexKind, projectId, expectedProjectRevision: Number(value.expected_project_revision)};
    }
    if (operation === "nebula.workspace.upload_from_device" && value.kind === "workspace_upload"
        && validWorkspaceDirectory(value.directory)
        && typeof value.expected_directory_identity === "string"
        && /^[0-9a-f]{64}$/.test(value.expected_directory_identity)) {
      return {kind: "workspace_upload", projectId, directory: value.directory,
        expectedDirectoryIdentity: value.expected_directory_identity};
    }
    if (operation === "nebula.workspace.delete_directory" && value.kind === "workspace_delete_directory"
        && validWorkspacePath(value.path) && typeof value.expected_entry_identity === "string"
        && /^[0-9a-f]{64}$/.test(value.expected_entry_identity)) {
      return {kind: "workspace_delete_directory", projectId, path: value.path,
        expectedEntryIdentity: value.expected_entry_identity};
    }
  }
  if (projectAction && operation === "nebula.library.add" && value.kind === "library_add"
      && typeof projectId === "string" && value.project_id === projectId) {
    return {kind: "library_add", projectId};
  }
  if (projectAction && operation === "nebula.evidence.upload" && value.kind === "evidence_upload"
      && typeof projectId === "string" && value.project_id === projectId) {
    return {kind: "evidence_upload", projectId};
  }
  if (projectAction && operation === "nebula.evidence.download" && value.kind === "evidence_download"
      && typeof projectId === "string" && value.project_id === projectId
      && typeof value.evidence_id === "string" && uuidPattern.test(value.evidence_id)
      && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
      && typeof value.title === "string" && value.title.trim().length > 0 && value.title.length <= 500
      && typeof value.expected_sha256 === "string" && /^[0-9a-f]{64}$/.test(value.expected_sha256)) {
    return {kind: "evidence_download", projectId, evidenceId: value.evidence_id,
      expectedRevision: Number(value.expected_revision), title: value.title,
      expectedSha256: value.expected_sha256};
  }
  const libraryKind = operation === "nebula.library.download" ? "library_download"
    : operation === "nebula.library.reindex" ? "library_reindex"
    : operation === "nebula.library.remove" ? "library_remove" : undefined;
  if (projectAction && libraryKind && value.kind === libraryKind
      && typeof projectId === "string" && value.project_id === projectId
      && typeof value.item_id === "string"
      && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value.item_id)
      && Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1
      && typeof value.name === "string" && value.name.trim().length > 0 && value.name.length <= 300) {
    return {kind: libraryKind, projectId, itemId: value.item_id, expectedRevision: Number(value.expected_revision), name: value.name};
  }
  if (projectAction && operation.startsWith("nebula.projects.")) {
    const name = value.name;
    const validName = typeof name === "string" && name.trim().length > 0 && name.length <= 300;
    if (operation === "nebula.projects.create" && value.kind === "project_create" && validName
        && typeof value.description === "string" && value.description.length <= 20_000
        && typeof value.client_name === "string" && value.client_name.length <= 300
        && typeof value.request_id === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value.request_id)) {
      return { kind: "project_create", name, description: value.description, clientName: value.client_name, requestId: value.request_id };
    }
    if (operation === "nebula.projects.create_linked" && value.kind === "project_create_linked" && validName
        && typeof projectId === "string"
        && typeof value.description === "string" && value.description.length <= 20_000
        && typeof value.client_name === "string" && value.client_name.length <= 300
        && typeof value.request_id === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value.request_id)) {
      return { kind: "project_create_linked", sourceProjectId: projectId,
        name, description: value.description, clientName: value.client_name, requestId: value.request_id };
    }
    const target = typeof value.project_id === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value.project_id) ? value.project_id : undefined;
    const revision = Number.isInteger(value.expected_revision) && Number(value.expected_revision) >= 1 ? Number(value.expected_revision) : undefined;
    if (target && revision && validName) {
      if (operation === "nebula.projects.relink" && value.kind === "project_relink" && typeof projectId === "string") {
        return {kind: "project_relink", sourceProjectId: projectId,
          projectId: target, expectedRevision: revision, name};
      }
      if (operation === "nebula.projects.rename" && value.kind === "project_rename"
          && typeof value.old_name === "string" && value.old_name.length <= 300) {
        return { kind: "project_rename", projectId: target, expectedRevision: revision, oldName: value.old_name, name };
      }
      const kind = `project_${operation.slice("nebula.projects.".length)}`;
      if (kind === value.kind && (kind === "project_archive" || kind === "project_restore" || kind === "project_delete")) {
        return { kind, projectId: target, expectedRevision: revision, name };
      }
    }
    return undefined;
  }
  const themeTool = operation === "nebula.settings.set_device_theme"
    || /^nebula_settings_set_device_theme_[0-9a-f]{10,}$/.test(operation);
  const openTool = operation === "nebula.settings.open"
    || /^nebula_settings_open_[0-9a-f]{10,}$/.test(operation);
  const modeTool = operation === "nebula.settings.set_project_mode"
    || /^nebula_settings_set_project_mode_[0-9a-f]{10,}$/.test(operation);
  const scopeTool = operation === "nebula.settings.set_project_scope"
    || /^nebula_settings_set_project_scope_[0-9a-f]{10,}$/.test(operation);
  const headlessTool = operation === "nebula.settings.headless_session"
    || /^nebula_settings_headless_session_[0-9a-f]{10,}$/.test(operation);
  const navigateTool = operation === "nebula.navigate.open"
    || /^nebula_navigate_open_[0-9a-f]{10,}$/.test(operation);
  if (themeTool && value.kind === "device_theme" && isThemePreference(value.theme)) {
    return { kind: "device_theme", theme: value.theme };
  }
  if (openTool && value.kind === "open_setting" && typeof value.setting_id === "string") {
    const setting = settingCatalog.find((entry) => entry.id === `settings.${value.setting_id}`);
    if (setting) return { kind: "open_setting", setting };
  }
  if (navigateTool && value.kind === "navigate" && typeof value.destination_id === "string") {
    const destination = assistantDestination(value.destination_id);
    if (destination) return { kind: "navigate", destination };
  }
  if (modeTool && value.kind === "project_execution_mode"
      && (value.mode === "docker" || value.mode === "host")
      && (value.from === undefined || value.from === "docker" || value.from === "host")) {
    return { kind: "project_execution_mode", mode: value.mode, ...(value.from ? { from: value.from } : {}) };
  }
  if (scopeTool && value.kind === "project_scope" && validScopeChanges(value.changes)) {
    return { kind: "project_scope", changes: value.changes };
  }
  if (headlessTool && value.kind === "headless_session" && (value.action === "start" || value.action === "stop")) {
    return { kind: "headless_session", action: value.action };
  }
  return undefined;
}

function normalized(value: string): string {
  return value.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

function labelHasToken(label: string, token: string): boolean {
  return label.split(" ").some((word) => word === token || word === `${token}s` || word === `${token}es`);
}

/** A hyphenated alias word such as "built-in" counts only when the prompt says all of it. */
function aliasHasToken(alias: string, token: string, text: string): boolean {
  return alias.toLowerCase().split(/[^a-z0-9-]+/).some((word) => {
    const whole = normalized(word);
    return whole === token || (whole.split(" ").includes(token) && ` ${text} `.includes(` ${whole} `));
  });
}

const NAVIGATION_WORDS = new Set([
  "a", "about", "all", "an", "and", "are", "bring", "can", "change", "control", "controls",
  "do", "everything", "find", "for", "go", "i", "in", "is", "it", "list", "lists", "locate", "me", "my", "of",
  "open", "page", "place", "please", "screen", "see", "setting", "settings", "show",
  "take", "that", "the", "this", "to", "up", "where", "which", "with", "would", "you",
]);

export function isSettingNavigationRequest(prompt: string): boolean {
  const text = normalized(prompt);
  const asksForRetryLocation = /\b(?:retry|retries)\b/.test(text)
    && /\b(?:where|which setting|setting for|controls for|page for)\b/.test(text);
  // A question about a failure needs an explanation grounded in Core state,
  // even when it also contains a word such as "where" or "find". An explicit
  // request for the retry location names a browser control rather than a cause.
  if (!asksForRetryLocation
      && /\b(?:why|how|cannot|cant|doesnt|failed|failure|error|troubleshoot|unable|permission|not working)\b/.test(text)) return false;
  // An action on another resource may mention Butler incidentally. Let the
  // model handle it unless the operator explicitly asked for settings.
  if (!/\b(?:setting|settings|controls)\b/.test(text)
      && /\b(?:reports?|sign off|exports?|downloads?|archive|delete|create|edit|save|run)\b/.test(text)) return false;
  return /^(?:(?:please|can you|could you|would you)\s+)?(?:open|show|bring up|take me to|go to|find|locate|where|which setting)\b/.test(text)
    || /\b(?:where|which setting|setting for|controls for|page for)\b/.test(text);
}

function isRuntimeSetup(entry: SettingCatalogEntry): boolean {
  return entry.id === "settings.harnesses" || entry.id === "settings.providers";
}

/** Rank the bounded settings catalog locally so a navigation request never waits on a model. */
export function settingNavigationCandidates(prompt: string): SettingCatalogEntry[] {
  if (!isSettingNavigationRequest(prompt)) return [];
  const text = normalized(prompt);
  const tokens = [...new Set(text.split(" ").filter((word) => word.length > 2 && !NAVIGATION_WORDS.has(word)))];
  if (!tokens.length) return [];
  const scored = settingCatalog.map((entry) => {
    const label = normalized(entry.label);
    const description = normalized(entry.description);
    const score = tokens.reduce((total, token) => {
      if (labelHasToken(label, token)) return total + 5;
      if (entry.keywords.some((alias) => aliasHasToken(alias, token, text))) return total + 3;
      if (description.split(" ").includes(token)) return total + 1;
      return total;
    }, 0);
    return { entry, score };
  }).filter(({ score }) => score >= 3)
    // Equal matches list the runtime's own setup first, so the cut to three keeps it.
    .sort((a, b) => b.score - a.score || Number(isRuntimeSetup(b.entry)) - Number(isRuntimeSetup(a.entry)));
  return scored.slice(0, 3).map(({ entry }) => entry);
}

/** Only an explicit project-policy command may change the command runtime. */
export function projectModeChange(prompt: string): { mode: ProjectMode; from?: ProjectMode } | undefined {
  const text = normalized(prompt.replace(/\b(docker|host)mode\b/gi, "$1 mode"));
  if (!/^(?:(?:please|can you|could you|would you)\s+)?(?:open|change|switch|set|use)\b/.test(text)) return undefined;
  const from = text.match(/\bfrom\s+(docker|host)(?:\s+mode)?\b/)?.[1] as ProjectMode | undefined;
  const target = text.match(/\b(?:to|into|use)\s+(docker|host)(?:\s+mode)?\b/)?.[1]
    ?? text.match(/\b(?:set|switch)\s+(?:the\s+)?(?:project\s+)?(?:execution\s+mode|policy)\s+(docker|host)(?:\s+mode)?$/)?.[1];
  if (target !== "docker" && target !== "host") return undefined;
  if (!text.includes("project policy") && !text.includes("execution mode") && !from) return undefined;
  return { mode: target, ...(from ? { from } : {}) };
}

/** Explicit scope commands use the existing policy API even with no model configured. */
export function projectScopeChange(prompt: string): { mode: ProjectScopeMode } | undefined {
  const text = normalized(prompt);
  if (!/^(?:(?:please|can you|could you|would you)\s+)?(?:set|change|switch|allow|enable|make)\b/.test(text)) return undefined;
  if (!/\b(?:project|policy|scope|urls?|network|targets?|ports?|permissions?)\b/.test(text)) return undefined;
  if (/\b(?:all urls?|all network targets?|all destinations?|every network target|every url)\b/.test(text)) {
    return { mode: "all_destinations" };
  }
  if (/\b(?:bypass (?:all )?permissions?|allow all mode|allow all permissions?)\b/.test(text)) {
    return { mode: "allow_all" };
  }
  if (/\b(?:bounded mode|bounded scope)\b/.test(text)) return { mode: "bounded" };
  return undefined;
}

export function headlessSessionChange(prompt: string): "start" | "stop" | undefined {
  const text = normalized(prompt);
  if (!/^(?:(?:please|can you|could you|would you)\s+)?(?:set|change|switch|allow|enable|make|start|stop|configure|disable)\b/.test(text)) return undefined;
  const command = text.match(/\b(start|enable|configure|stop|disable)\s+(?:(?:the|a)\s+)?headless\s+(?:security\s+)?(?:browser|session)\b/);
  if (!command) return undefined;
  return command[1] === "stop" || command[1] === "disable" ? "stop" : "start";
}

/** Keep explicit device-theme commands in the browser, including unknown themes. */
function themeCommandTarget(prompt: string): string | undefined {
  const text = normalized(prompt);
  const command = text.match(/^(?:(?:please|can you|could you|would you)\s+)?(?:change|switch|set|use|make)\s+(.+)$/);
  if (!command) return undefined;
  const request = command[1];
  const target = request.match(/\b(?:to|into|as)\s+(.+)$/)?.[1]
    ?? request.replace(/^(?:(?:the|my|this device)\s+)?(?:theme|appearance)\s+/, "")
      .replace(/^(?:it\s+)?(?:to|into|as)\s+/, "");
  const value = target.replace(/^(?:(?:the|my|this device)\s+)+/, "").replace(/\s+(?:theme|appearance)$/, "");
  if (!/\b(?:theme|appearance)\b/.test(text)
    && value !== "zero"
    && !THEME_OPTIONS.some((theme) => normalized(theme.label) === value)) return undefined;
  return value;
}

export function isThemeChangeCommand(prompt: string): boolean {
  return themeCommandTarget(prompt) !== undefined;
}

/** Device appearance is browser-owned, so a known theme is applied in this window. */
export function themeChange(prompt: string): ThemePreference | undefined {
  const value = themeCommandTarget(prompt);
  if (!value) return undefined;
  if (value === "zero") return "zero-dark";
  return THEME_OPTIONS.find((theme) => normalized(theme.label) === value)?.value;
}

/** Route an explicit navigation request through the same Settings lens as search. */
export function settingToOpen(prompt: string): SettingCatalogEntry | undefined {
  if (!isSettingNavigationRequest(prompt)) return undefined;
  const match = prompt.trim().match(/^(?:(?:please|can you|could you|would you)\s+)?(?:open|show|bring up|take me to|go to)\s+(.+?)[.!?]*$/i);
  const target = normalized(match?.[1] ?? prompt)
    .replace(/^the\s+/, "")
    .replace(/\s+(?:settings?|page|controls)$/, "")
    .trim();
  if (target.length < 2) return undefined;
  const exact = settingCatalog.filter((entry) => normalized(entry.label) === target);
  if (exact.length === 1) return exact[0];
  if (exact.length > 1) return undefined;
  // Bare "assistant" can mean Butler, chat or several settings, however many
  // labels happen to contain the word; offer the choices instead of guessing.
  if (target === "assistant") return undefined;
  const partial = settingCatalog.filter((entry) => normalized(entry.label).includes(target));
  if (partial.length === 1) return partial[0];
  const alias = settingCatalog.filter((entry) => entry.keywords.some((keyword) => normalized(keyword) === target));
  if (alias.length === 1) return alias[0];
  // Usage, reviewer and Butler settings also mention runtimes such as Codex.
  // A shared name opens the one setting where that runtime is set up.
  const setup = alias.filter(isRuntimeSetup);
  if (setup.length === 1) return setup[0];
  const candidates = settingNavigationCandidates(prompt);
  if (candidates.length !== 1) {
    const tokens = normalized(prompt).split(" ").filter((word) => word.length > 2 && !NAVIGATION_WORDS.has(word));
    const top = candidates[0];
    const runnerUp = candidates[1];
    if (!top || !tokens.length) return undefined;
    const score = (entry: SettingCatalogEntry) => tokens.reduce((total, token) => {
      const label = normalized(entry.label);
      const aliases = entry.keywords.map(normalized);
      return total + (labelHasToken(label, token) ? 5 : aliases.some((alias) => alias.split(" ").includes(token)) ? 3 : 0);
    }, 0);
    if (score(top) >= 3 && score(top) >= score(runnerUp ?? top) + 2) return top;
    return undefined;
  }
  return candidates[0];
}

/** Ask only for options the selected model explicitly advertises. */
export function assistantTurnOptions(
  runtime: Runtime,
  harnesses: readonly HarnessProfile[],
): { model: string; reasoningEffort?: "low"; harnessReasoningEffort?: string; harnessServiceTier?: string } {
  if (runtime.kind === "provider") {
    // Core's provider adapters translate low where the exact model supports it
    // and omit unsupported vendor parameters. Providers have no fast-mode ask.
    return { model: runtime.model, reasoningEffort: "low" };
  }

  const profile = harnesses.find((item) => item.id === runtime.id);
  const current = profile?.modelOptions?.find((item) => item.model === runtime.model);
  const currentFastTier = current?.serviceTiers.find((item) => normalized(item.id) === "fast");
  const fastSibling = !currentFastTier && !runtime.model.endsWith("-build-fast")
    ? `${runtime.model}-build-fast`
    : undefined;
  const model = fastSibling && profile?.models.includes(fastSibling) ? fastSibling : runtime.model;
  const options = profile?.modelOptions?.find((item) => item.model === model);
  const low = options?.reasoningEfforts.find((item) => normalized(item.id) === "low");
  const fast = options?.serviceTiers.find((item) => normalized(item.id) === "fast");
  return {
    model,
    ...(low ? { harnessReasoningEffort: low.id } : {}),
    ...(fast ? { harnessServiceTier: fast.id } : {}),
  };
}
