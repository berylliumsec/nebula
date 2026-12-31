import { mapPerformanceSnapshot, mapTurnTiming, mapTurnTimingSummary, type PerformanceSnapshot, type TurnTiming, type TurnTimingSummary } from "./turnTiming";
import { runtimePinOf } from "./runtimePin";
import { readChatChunk, waitForChatReconnect } from "./chatReconnect";
import { pairedCsrfToken } from "./pairedCsrf";
import { ProjectHoldWatch } from "./projectHold";
import { ProjectRuntimeRecovery, isProjectRuntimeUnavailable, parseRetryAfter, projectRuntimeDetail, projectRuntimeReason, type ProjectRuntimeProbeResult } from "./projectRuntime";
import { REQUEST_STATE_HEADER, FINAL_REQUEST_STATES, PendingRequestError, PendingRequestStore, clearStoredPrivateText, encodedBytes, ephemeralScope, identityScope,
  receiptId, receiptPending, requestIntent, waitForReceipt, type ContinuityScope, type PendingRequest, type RuntimeIdentity,
  type RuntimeRequestStatus } from "./durableRequests";
import { mapTerminalSessionList, type TerminalSessionList, type WireTerminalSessionList } from "./terminalTypes";
import type { StorageAction, StorageDashboard, StorageSource, WorkOutcomeTone } from "./types";
import type {
  AgentRunSummary,
  ActionDescriptor,
  ActionIntent,
  ApprovalDecisionRequest,
  ApprovalSummary,
  AssetSummary,
  AssetCreateRequest,
  ChatCitation,
  ChatCompletionRequest,
  ChatGoal,
  GoalNoteResult,
  GoalSupervisorNote,
  OperatorBlockReason,
  ChatCompletionResponse,
  ChatSessionRenameRequest,
  ChatSessionActivity,
  LinkedProjectChatPage,
  ChatAttentionItem,
  ChatSessionSummary,
  ChatAssistantConfig,
  ChatTaskPlan,
  ChatPlanDirective,
  ChatSessionAssistantSettingsRequest,
  ChatStreamEvent,
  ChatTurn,
  ButlerVoiceSettings,
  VoicePauseSeconds,
  VoiceWorkRoster,
  VoiceWorkDetail,
  PendingChatTurnStatus,
  ContainerTerminalCapacity,
  ContainerTerminalCapabilities,
  ContainerTerminalPreflight,
  ContainerTerminalPublicIpStatus,
  ContainerTerminalRequest,
  ContainerTerminalRecovery,
  ContainerTerminalRecoveryList,
  ContainerTerminalSession,
  TerminalCommandHistoryStatus,
  TerminalCommandPage,
  TerminalCommandRecord,
  TerminalRecordingTools,
  ContextWindowLimit,
  ContextMemory,
  ContextSnapshot,
  ContextSnapshotQuality,
  ContextSourceReference,
  ContextStatus,
  ContextWorkingNotes,
  DebugSessionStart,
  DeviceCapabilitySnapshot,
  CredentialStatus,
  AssistantDefaults,
  EngagementSummary,
  EngagementCreateRequest,
  ExecutionCapabilities,
  ExecutionChatAttachment,
  ExecutionOutputPage,
  ExecutionPreflight,
  ExecutionRequest,
  EvidenceSummary,
  EvidenceUploadRequest,
  EngagementScopePolicy,
  EngagementScopeUpdateRequest,
  ScopeImport,
  ScopeImportApplyResult,
  ScopeImportCreateRequest,
  ScopeToolCandidate,
  SecurityBrowserAction,
  SecurityBrowserAutomationStatus,
  SecurityBrowserAutomationLease,
  SecurityBrowserCommand,
  SecurityBrowserProxyRule,
  SecurityBrowserExchange,
  SecurityBrowserHandoff,
  SecurityBrowserIdentity,
  SecurityBrowserSession,
  SecurityBrowserResearchWorkspace,
  SecurityBrowserSiteNode,
  SecurityBrowserIntercept,
  SecurityBrowserRepeaterTab,
  SecurityBrowserRepeaterResult,
  SecurityBrowserCrawlJob,
  SecurityBrowserTokenAnalysis,
  SecurityBrowserWorkspace,
  SecurityBrowserWebSocketFrame,
  FindingCreateRequest,
  FindingSummary,
  FindingUpdateRequest,
  GeneratedDraft,
  GeneratedDraftContent,
  HealthResponse,
  HandoffEnvelope,
  HandoffResolution,
  HarnessProfile,
  HarnessActivityEvent,
  HarnessActivityEventPage,
  HarnessDetailedUsage,
  HarnessInteraction,
  HarnessTurnDetail,
  HarnessSessionActivity,
  HarnessSessionSummary,
  ExternalHarnessSessionSummary,
  HarnessSkillInvocation,
  HarnessSkillSummary,
  SkillCatalogInfo,
  KnowledgeIngestRequest,
  KnowledgeIndexStatus,
  NativeHookDescriptor,
  GuideProgress,
  GuideProgressStatus,
  GuideStarterFiles,
  GuideStarterKind,
  ProjectInstructionsStatus,
  NativeHookExecution,
  KnowledgeSource,
  KnowledgeUrlIngestRequest,
  LibraryIngestRequest,
  LibraryItem,
  MissionCreateRequest,
  McpImportEntry,
  McpImportReport,
  McpImportSecret,
  McpServerProfile,
  SshEnvironment,
  SshEnvironmentDiscovery,
  SshEnvironmentHost,
  SshMemoryEnforcement,
  SshMemoryRunnerState,
  SshEnvironmentSettingsChange,
  OperatorExecution,
  ObservationSummary,
  ObservationCreateRequest,
  ObservationUpdateRequest,
  ObservationDependencies,
  OperatorProfile,
  OperatorProfileCreateRequest,
  OperatorProfileUpdateRequest,
  PostToolAssistantConfig,
  Page,
  ChatSessionRewind,
  PersistedChatMessage,
  LocalProviderDetection,
  ModelDescriptor,
  ProviderCatalogEntry,
  ProviderCreateRequest,
  ProviderHealth,
  RuntimeHold,
  OpenRouterCreditSnapshot,
  RuntimeUsageResponse,
  ProviderRuntimeHealth,
  ProviderUpdateRequest,
  ReportCreateRequest,
  ReportNoteTransform,
  ReportRender,
  EngagementExport,
  ReportSummary,
  ReportFieldKind,
  ReportFieldValue,
  ReportLimitEnforcement,
  ReportProposedEdit,
  ReportReadinessItem,
  ReportTemplate,
  ReportTemplateOption,
  ReportTemplateSpec,
  ReportUpdateRequest,
  RelationPredicate,
  ResourceKind,
  ResourceRef,
  ResourceRelation,
  ResourceResolution,
  SearchResponse,
  RunStopRequest,
  RunnerProfile,
  RunnerProfileUpdateRequest,
  SourceControlDiff,
  SourceControlStatus,
  SetupControlResponse,
  SetupStatus,
  ToolArtifactReference,
  ToolOutputReadResult,
  ToolOutputSearchResult,
  WorkspaceListing,
  WorkspaceEntryState,
  WorkspacePreview,
  WorkspaceResetResult,
  WorkspaceResetStatus,
  WorkspaceSearchResult,
  WorkspaceTaskList,
  WorkspaceDebugConfigurationList,
  WorkspaceUploadResult,
  WritingTransformRequest,
  WritingTransformResponse,
  CodeCompletionItem,
  UpstreamProviderOption,
  StructuredResultRecord,
  StructuredResultStats,
  StructuredResultSummary,
  ReasoningEffort,
  SubagentEffort,
  ChatSubagentStatus,
  ChatSubagentView,
} from "./types";
import { REASONING_EFFORTS, SUBAGENT_EFFORTS } from "./types";
import { subagentLimit } from "./subagentLimits";
import { parseExactJson } from "./exactJson";
import { websocketAuthProtocol } from "./events";
import {
  logDiagnostic,
  newOperationId,
  rememberDiagnosticErrorPresentation,
  type DiagnosticFile,
  type DiagnosticActionResult,
  type DiagnosticIncident,
  type DiagnosticRecord,
  type DiagnosticSettings,
  type DiagnosticStatus,
} from "../diagnostics";
import { logCaughtDiagnostic } from "../diagnostics";
import { parseButlerCaseStatus } from "../butlerStage";
import { parseChatWorkStage } from "../pages/workStages";

type JsonObject = Record<string, unknown>;

interface WireResourceRef {
  project_id?: string | null;
  kind: ResourceKind;
  id: string;
  revision?: number | null;
}

interface WireResourceRelation {
  id: string;
  project_id: string;
  source: WireResourceRef;
  predicate: RelationPredicate;
  target: WireResourceRef;
  attribution?: string | null;
  provenance: Record<string, unknown>;
  revision: number;
  created_at: string;
  updated_at: string;
}

interface WireResourceResolution {
  ref: WireResourceRef;
  label: string;
  state: ResourceResolution["state"];
  actual_project_id?: string | null;
}

interface WireActionDescriptor {
  id: string;
  accepted_resource_kinds: ResourceKind[];
  result_kind?: ResourceKind | null;
  authority: ActionDescriptor["authority"];
  required_capabilities: string[];
  risk: ActionDescriptor["risk"];
  confirmation_policy: ActionDescriptor["confirmationPolicy"];
  available: boolean;
  disabled_reason?: string | null;
}

interface WireSearchResponse {
  items: Array<{
    ref: WireResourceRef; project: string; label: string; description: string;
    snippet: string; breadcrumb: string; updated_at: string; score: number;
    actions: WireActionDescriptor[];
  }>;
  next_cursor?: string | null;
  partial_index: boolean;
}

interface WireActionIntent {
  id: string;
  engagement_id: string;
  resources: WireResourceRef[];
  action_id: string;
  requester: string;
  eligible_device_ids: string[];
  selected_device_id?: string | null;
  idempotency_key: string;
  expected_revisions: Record<string, number>;
  logical_lease_key: string;
  lease_expires_at?: string | null;
  status: ActionIntent["status"];
  expires_at: string;
  prepared_at?: string | null;
  committed_at?: string | null;
  receipt?: Record<string, unknown> | null;
  result_refs: WireResourceRef[];
  error?: string | null;
  core_mutation_committed: boolean;
  revision: number;
}

interface WireHandoffEnvelope {
  id: string;
  engagement_id: string;
  source_refs: WireResourceRef[];
  action_id: string;
  target_ref?: WireResourceRef | null;
  origin_device_id: string;
  source_hashes: Record<string, string>;
  source_labels: Record<string, string>;
  transient: boolean;
  status: HandoffEnvelope["status"];
  created_at: string;
  updated_at: string;
  expires_at: string;
  consumed_at?: string | null;
  consumed_by_device_id?: string | null;
  revision: number;
}

function mapHandoffEnvelope(value: WireHandoffEnvelope): HandoffEnvelope {
  return {
    id: value.id,
    projectId: value.engagement_id,
    sourceRefs: value.source_refs.map(mapResourceRef),
    actionId: value.action_id,
    targetRef: value.target_ref ? mapResourceRef(value.target_ref) : undefined,
    originDeviceId: value.origin_device_id,
    sourceHashes: value.source_hashes,
    sourceLabels: value.source_labels,
    transient: value.transient,
    status: value.status,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    expiresAt: value.expires_at,
    consumedAt: value.consumed_at ?? undefined,
    consumedByDeviceId: value.consumed_by_device_id ?? undefined,
    revision: value.revision,
  };
}

function mapActionIntent(value: WireActionIntent): ActionIntent {
  return {
    id: value.id,
    projectId: value.engagement_id,
    resources: value.resources.map(mapResourceRef),
    actionId: value.action_id,
    requester: value.requester,
    eligibleDeviceIds: value.eligible_device_ids,
    selectedDeviceId: value.selected_device_id ?? undefined,
    idempotencyKey: value.idempotency_key,
    expectedRevisions: value.expected_revisions,
    logicalLeaseKey: value.logical_lease_key,
    leaseExpiresAt: value.lease_expires_at ?? undefined,
    status: value.status,
    expiresAt: value.expires_at,
    preparedAt: value.prepared_at ?? undefined,
    committedAt: value.committed_at ?? undefined,
    receipt: value.receipt ?? undefined,
    resultRefs: value.result_refs.map(mapResourceRef),
    error: value.error ?? undefined,
    coreMutationCommitted: value.core_mutation_committed,
    revision: value.revision,
  };
}

function mapActionDescriptor(value: WireActionDescriptor): ActionDescriptor {
  return {
    id: value.id,
    acceptedResourceKinds: value.accepted_resource_kinds,
    resultKind: value.result_kind ?? undefined,
    authority: value.authority,
    requiredCapabilities: value.required_capabilities,
    risk: value.risk,
    confirmationPolicy: value.confirmation_policy,
    available: value.available,
    disabledReason: value.disabled_reason ?? undefined,
  };
}

function wireResourceRef(ref: ResourceRef): WireResourceRef {
  return {
    project_id: ref.projectId,
    kind: ref.kind,
    id: ref.id,
    revision: ref.revision,
  };
}

function mapResourceRef(ref: WireResourceRef): ResourceRef {
  return {
    projectId: ref.project_id ?? undefined,
    kind: ref.kind,
    id: ref.id,
    revision: ref.revision ?? undefined,
  };
}

function mapResourceRelation(value: WireResourceRelation): ResourceRelation {
  return {
    id: value.id,
    projectId: value.project_id,
    source: mapResourceRef(value.source),
    predicate: value.predicate,
    target: mapResourceRef(value.target),
    attribution: value.attribution ?? undefined,
    provenance: value.provenance,
    revision: value.revision,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
  };
}

interface WireEntity extends JsonObject {
  id: string;
  created_at: string;
  updated_at: string;
  revision: number;
}

interface WireSetupStatus {
  application_stage?: SetupStatus["applicationStage"];
  stage_detail?: string | null;
  stage_started_at?: string | null;
  retryable?: boolean;
  recovery_actions?: Array<{ id: string; label: string; destination?: string | null }>;
  core: { status: SetupStatus["core"]["status"]; detail?: string | null };
  scratch_project_id?: string | null;
  terminal: {
    status: SetupStatus["terminal"]["status"];
    runner_profile_id?: string | null;
    candidates?: Array<{
      candidate_id?: string | null;
      runner_profile_id?: string | null;
      source: "configured" | "detected";
      name: string;
      runtime: "podman" | "docker";
      executable: string;
      context?: string | null;
      platform: "linux/amd64" | "linux/arm64";
      isolation: "rootless" | "podman_machine" | "docker_desktop_vm";
      healthy: boolean;
      detail?: string | null;
    }>;
    image_preparation?: {
      phase: SetupStatus["terminal"]["imagePreparation"]["phase"];
      operation_id?: string | null;
      project_id?: string | null;
      progress_percent?: number | null;
      progress_indeterminate?: boolean;
      can_cancel?: boolean;
      can_retry?: boolean;
      image_digest?: string | null;
      started_at?: string | null;
      completed_at?: string | null;
      detail?: string | null;
    };
    detail?: string | null;
  };
  assistant: {
    status: SetupStatus["assistant"]["status"];
    provider_profile_id?: string | null;
    detail?: string | null;
  };
}

interface WireTerminalRecordingTools {
  engagement_id: string;
  inventory_status: "verified" | "unavailable";
  runtime_image_digest?: string | null;
  manifest_sha256?: string | null;
  default_tools: string[];
  custom_tools: string[];
  disabled_tools: string[];
  effective_tools: string[];
  revision: number;
  updated_at?: string | null;
}

interface WireSetupControlResponse {
  operation: SetupControlResponse["operation"];
  accepted: boolean;
  idempotent: boolean;
  operation_id?: string | null;
  setup: WireSetupStatus;
}

interface WireEngagement extends WireEntity {
  name: string;
  description?: string;
  client_name?: string | null;
  status: EngagementSummary["status"];
  tags?: string[];
  work_enabled?: boolean;
  work_stages?: Array<{ key: string; label: string; flag_when_empty?: boolean; criteria?: string }>;
  work_kinds?: Array<{ key: string; label: string; description?: string; parent_kind?: string | null; first_stage?: string | null; last_stage?: string | null }>;
  work_outcomes?: Array<{ key: string; label: string; final?: boolean; tone?: string }>;
  parent_engagement_id?: string | null;
  workspace_path?: string | null;
  metadata?: JsonObject;
  assistant_defaults?: WireAssistantDefaults;
}

interface WireAssistantDefaults {
  backend: AssistantDefaults["backend"];
  provider_id: string | null;
  harness_id: string | null;
  model: string | null;
  reasoning_effort: AssistantDefaults["reasoningEffort"];
  harness_reasoning_effort: string | null;
  harness_service_tier: string | null;
  harness_mode: string | null;
  mcp_server_ids: string[];
  mcp_context_mode?: AssistantDefaults["mcpContextMode"];
  hook_ids: string[];
  allow_subagents: boolean;
  subagent_provider_id: string | null;
  subagent_harness_profile_id: string | null;
  subagent_model: string | null;
  max_active_subagents: number | null;
  subagent_reasoning_effort: AssistantDefaults["subagentReasoningEffort"];
  allow_agent_messaging: boolean;
}

interface WireBrowserIdentity extends WireEntity {
  engagement_id: string;
  name: string;
  description: string;
  color: string;
  storage_partition: string;
  ephemeral: boolean;
  is_default: boolean;
  revoked_at?: string | null;
}

interface WireBrowserTab {
  id: string;
  url?: string | null;
  title: string;
  position: number;
  last_scope_state: SecurityBrowserSession["tabs"][number]["lastScopeState"];
  last_scope_revision?: number | null;
}

interface WireBrowserSession extends WireEntity {
  engagement_id: string;
  name: string;
  identity_id: string;
  runtime_kind?: SecurityBrowserSession["runtimeKind"] | null;
  status: SecurityBrowserSession["status"];
  capture_mode: SecurityBrowserSession["captureMode"];
  proxy_enabled: boolean;
  proxy_trust_acknowledged?: boolean;
  tabs: WireBrowserTab[];
  active_tab_id?: string | null;
  upstream_proxy_enabled: boolean;
  upstream_proxy_url?: string | null;
  upstream_proxy_credential_ref?: string | null;
  interception_enabled: boolean;
  device_owner?: string | null;
  last_seen_at: string;
}

interface WireBrowserExchange extends WireEntity {
  engagement_id: string;
  session_id: string;
  tab_id: string;
  identity_id: string;
  method: string;
  url: string;
  protocol: SecurityBrowserExchange["protocol"];
  status_code?: number | null;
  request_headers: Record<string, string>;
  response_headers: Record<string, string>;
  request_body_artifact_id?: string | null;
  response_body_artifact_id?: string | null;
  request_bytes?: number | null;
  response_bytes?: number | null;
  duration_ms?: number | null;
  scope_state: SecurityBrowserExchange["scopeState"];
  scope_policy_revision: number;
  started_at: string;
  completed_at?: string | null;
  replay_of_exchange_id?: string | null;
  error?: string | null;
  blocked?: boolean;
  truncated: boolean;
}

interface WireBrowserAction extends WireEntity {
  engagement_id: string;
  session_id: string;
  tab_id: string;
  identity_id: string;
  kind: SecurityBrowserAction["kind"];
  status: SecurityBrowserAction["status"];
  locator: Record<string, string>;
  arguments: Record<string, unknown>;
  proposal: string;
  proposed_by: string;
  page_url: string;
  scope_policy_revision: number;
  action_sha256: string;
  approved_by?: string | null;
  approved_at?: string | null;
  expires_at: string;
  completed_at?: string | null;
  result: Record<string, unknown>;
  evidence_ids: string[];
  error?: string | null;
}

interface WireBrowserWebSocketFrame extends WireEntity {
  engagement_id: string;
  session_id: string;
  exchange_id: string;
  direction: SecurityBrowserWebSocketFrame["direction"];
  opcode: SecurityBrowserWebSocketFrame["opcode"];
  payload_preview: string;
  payload_sha256: string;
  payload_bytes: number;
  observed_at: string;
  truncated: boolean;
}

interface WireBrowserHandoff extends WireEntity {
  engagement_id: string;
  session_id: string;
  requested_by_device_id: string;
  command: SecurityBrowserHandoff["command"];
  tab_id?: string | null;
  url?: string | null;
  status: SecurityBrowserHandoff["status"];
  expires_at: string;
  claimed_by_device_id?: string | null;
  error?: string | null;
}

interface WireBrowserAutomationLease extends WireEntity {
  engagement_id: string;
  run_id: string;
  session_id: string;
  identity_id: string;
  scope_policy_id: string;
  scope_policy_revision: number;
  target_urls: string[];
  allowed_risk_classes: string[];
  credential_refs: string[];
  max_commands: number;
  max_requests: number;
  max_body_bytes: number;
  commands_used: number;
  requests_used: number;
  status: SecurityBrowserAutomationLease["status"];
  expires_at: string;
  last_heartbeat_at: string;
  stop_reason?: string | null;
}

interface WireBrowserCommand extends WireEntity {
  engagement_id: string;
  run_id: string;
  lease_id: string;
  session_id: string;
  tab_id: string;
  kind: string;
  arguments: Record<string, unknown>;
  expected_page_url?: string | null;
  status: SecurityBrowserCommand["status"];
  claimed_by_device_id?: string | null;
  claim_token?: string | null;
  expires_at: string;
  result: Record<string, unknown>;
  evidence_ids: string[];
  error?: string | null;
}

interface WireBrowserProxyRule extends WireEntity {
  engagement_id: string;
  run_id: string;
  lease_id: string;
  session_id: string;
  match: Record<string, unknown>;
  action: Record<string, unknown>;
  priority: number;
  enabled: boolean;
  expires_at: string;
  disabled_reason?: string | null;
}

interface WireBrowserAutomationStatus {
  leases: WireBrowserAutomationLease[];
  commands: WireBrowserCommand[];
  rules: WireBrowserProxyRule[];
}

interface WireBrowserSiteNode extends WireEntity {
  session_id: string;
  identity_id: string;
  url: string;
  method: string;
  kind: SecurityBrowserSiteNode["kind"];
  discovery_source: SecurityBrowserSiteNode["discoverySource"];
  status_code?: number | null;
  parameter_names: string[];
  content_type?: string | null;
  last_exchange_id?: string | null;
  evidence_ids: string[];
  first_seen_at: string;
  last_seen_at: string;
}

interface WireBrowserIntercept extends WireEntity {
  session_id: string;
  tab_id: string;
  transaction_id: string;
  phase: SecurityBrowserIntercept["phase"];
  method: string;
  url: string;
  status_code?: number | null;
  headers: Array<[string, string]>;
  edited_method?: string | null;
  edited_url?: string | null;
  edited_headers?: Array<[string, string]>;
  state: SecurityBrowserIntercept["state"];
  expires_at: string;
  error?: string | null;
}

interface WireBrowserRepeaterTab extends WireEntity {
  session_id: string;
  identity_id: string;
  name: string;
  group: string;
  notes: string;
  protocol: SecurityBrowserRepeaterTab["protocol"];
  method: string;
  url: string;
  headers: Array<[string, string]>;
  body_template: string;
  source_exchange_id?: string | null;
  history_exchange_ids: string[];
  evidence_ids: string[];
  state: SecurityBrowserRepeaterTab["state"];
  request_count: number;
  error?: string | null;
}

interface WireBrowserRepeaterResult extends WireEntity {
  tab_id: string;
  sequence: number;
  exchange_id?: string | null;
  status_code?: number | null;
  response_headers: Array<[string, string]>;
  response_bytes?: number | null;
  duration_ms?: number | null;
  response_body_artifact_id?: string | null;
  error?: string | null;
  created_at: string;
}

interface WireBrowserCrawlJob extends WireEntity {
  session_id: string;
  identity_id: string;
  start_url: string;
  state: SecurityBrowserCrawlJob["state"];
  max_depth: number;
  max_requests: number;
  max_concurrency: number;
  max_duration_seconds: number;
  max_body_bytes: number;
  requests_completed: number;
  nodes_discovered: number;
  checkpoint: number;
  frontier: Array<[string, number]>;
  visited_urls: string[];
  error?: string | null;
}

interface WireBrowserTokenAnalysis extends WireEntity {
  session_id: string;
  name: string;
  sample_count: number;
  token_length_min: number;
  token_length_max: number;
  unique_count: number;
  collision_count: number;
  shannon_bits_per_character: number;
  character_frequencies: Record<string, number>;
}

interface WireBrowserResearchWorkspace {
  site_nodes: WireBrowserSiteNode[];
  crawl_jobs?: WireBrowserCrawlJob[];
  intercepts: WireBrowserIntercept[];
  repeater_tabs: WireBrowserRepeaterTab[];
  repeater_results?: WireBrowserRepeaterResult[];
  token_analyses: WireBrowserTokenAnalysis[];
}

interface WireBrowserWorkspace {
  identities: WireBrowserIdentity[];
  sessions: WireBrowserSession[];
  traffic: WireBrowserExchange[];
  frames: WireBrowserWebSocketFrame[];
  actions: WireBrowserAction[];
  handoffs: WireBrowserHandoff[];
}

interface WireAgentRun extends WireEntity {
  engagement_id: string;
  objective: string;
  status: AgentRunSummary["status"];
  started_at?: string | null;
  completed_at?: string | null;
  metadata?: JsonObject;
  backend?: "native" | "harness";
  harness_profile_id?: string | null;
  harness_session_id?: string | null;
  supervisor_model?: string | null;
  runtime_snapshot?: JsonObject;
}

interface WireApproval extends WireEntity {
  engagement_id: string;
  run_id: string;
  origin?: "mission" | "chat";
  status: string;
  risk_class: string;
  exact_request: JsonObject;
  target?: string | null;
  credential_class?: string | null;
  expected_effects?: string[];
  policy_rationale: string;
  requested_by: string;
  requested_at: string;
  expires_at?: string | null;
}

interface WireAsset extends WireEntity {
  engagement_id: string;
  asset_type?: string;
  name: string;
  address?: string | null;
  hostname?: string | null;
  criticality?: AssetSummary["criticality"];
  exposed?: boolean | null;
  tags?: string[];
  metadata?: JsonObject;
}

interface WireFinding extends WireEntity {
  engagement_id: string;
  title: string;
  description?: string;
  severity: FindingSummary["severity"];
  severity_rationale?: string;
  status: string;
  asset_ids?: string[];
  evidence_ids?: string[];
  cve_ids?: string[];
  cwe_ids?: string[];
  verifier_id?: string | null;
  verified_at?: string | null;
}

interface WireReport extends WireEntity {
  revision: number;
  engagement_id: string;
  title: string;
  status: string;
  executive_summary?: string;
  finding_ids?: string[];
  observation_ids?: string[];
  note_transforms?: WireReportNoteTransform[];
  artifact_ids?: string[];
  executive_summary_provenance?: WireAIWritingProvenance | null;
  signed_off_by?: string | null;
  signed_off_at?: string | null;
  template_id?: string | null;
  template_snapshot?: WireReportTemplateSpec | null;
  field_values?: Record<string, ReportFieldValue>;
  sections?: Array<{ key: string; heading: string; body?: string }>;
  goal_session_ids?: string[];
  limit_enforcement?: ReportLimitEnforcement | null;
  proposed_edits?: WireReportProposedEdit[];
  metadata?: JsonObject;
}

interface WireReportTemplateOption {
  value: string;
  label: string;
  group?: string | null;
}

interface WireReportTemplateSpec {
  format: "nebula-report-template/v1";
  name: string;
  version?: string;
  description?: string;
  fields?: Array<{
    key: string;
    label: string;
    kind: ReportFieldKind;
    required?: boolean;
    min_length?: number | null;
    max_length?: number | null;
    options?: WireReportTemplateOption[];
    options_by?: { field: string; map: Record<string, WireReportTemplateOption[]> } | null;
    default?: string | null;
    locked?: boolean;
    help?: string;
    portal_label?: string | null;
    multiple?: boolean;
    max_file_size_bytes?: number | null;
    assembled_from_sections?: boolean;
  }>;
  sections?: Array<{
    key: string;
    heading: string;
    guidance?: string;
    required?: boolean;
    max_length?: number | null;
    scaffold?: string;
    target_field?: string | null;
  }>;
  assembly?: Record<string, { sections: string[]; heading_style?: "plain" | "markdown"; separator?: string }>;
  source?: Record<string, unknown>;
  limit_enforcement?: ReportLimitEnforcement;
}

interface WireReportTemplate extends WireEntity {
  revision: number;
  engagement_id: string;
  is_default?: boolean;
  spec: WireReportTemplateSpec;
}

interface WireReportProposedEdit {
  id: string;
  section_key?: string | null;
  field_key?: string | null;
  original?: string;
  proposed: string;
  request?: string;
  sources?: string[];
  created_by?: string;
  created_at: string;
  base_revision: number;
}

interface WireAIWritingProvenance extends JsonObject {
  backend_kind?: "provider" | "harness";
  provider_profile_id: string;
  harness_profile_id?: string | null;
  model: string;
  prompt_version: string;
  source_sha256: string;
  instruction: string;
  generated_at: string;
  provider_request_id?: string | null;
}

interface WireReportNoteTransform extends JsonObject {
  observation_id: string;
  source_revision: number;
  title: string;
  body: string;
  provenance: WireAIWritingProvenance;
}

interface WireWritingTransformResponse extends JsonObject {
  content: string;
  provenance: WireAIWritingProvenance;
  usage: {
    input_tokens: number;
    output_tokens: number;
    total_tokens: number;
  };
}

interface WireObservation extends WireEntity {
  engagement_id: string;
  observation_type: string;
  title: string;
  body?: string;
  asset_ids?: string[];
  service_ids?: string[];
  evidence_ids?: string[];
  source?: string | null;
  confidence?: number;
  metadata?: JsonObject;
}

interface WireReportRender extends WireEntity {
  engagement_id: string;
  report_id: string;
  report_revision: number;
  input_fingerprint: string;
  template_version: string;
  renderer_version: string;
  status: ReportRender["status"];
  warnings?: string[];
  generated_at?: string | null;
  error_detail?: string | null;
}

interface WireEngagementExport extends WireEntity {
  engagement_id: string;
  status: EngagementExport["status"];
  include_artifact_files: boolean;
  attempts: number;
  phase?: string | null;
  records_written: number;
  files_written: number;
  files_total?: number | null;
  size_bytes?: number | null;
  record_count?: number | null;
  file_count?: number | null;
  excluded_entity_kinds?: string[];
  started_at?: string | null;
  completed_at?: string | null;
  error_detail?: string | null;
}

interface WireGeneratedDraft extends WireEntity {
  engagement_id: string;
  execution_id: string;
  provider_profile_id: string;
  model: string;
  prompt_version: string;
  context_fingerprint: string;
  status: GeneratedDraft["status"];
  content?: {
    title: string;
    summary?: string;
    observations?: string[];
    potential_findings?: Array<{ title: string; rationale?: string }>;
    evidence_ids?: string[];
    next_step?: {
      title: string; rationale?: string; command: string; language?: "bash" | "sh" | "python";
      network_target?: string | null; network_ports?: number[];
    } | null;
  } | null;
  observation_id?: string | null;
  provider_request_id?: string | null;
  error_detail?: string | null;
  metadata?: JsonObject;
}

interface WireExecutionChatAttachment extends JsonObject {
  session: { id: string };
  context_fingerprint: string;
  categories: string[];
}

interface WireEvidence extends WireEntity {
  engagement_id: string;
  evidence_type: string;
  title: string;
  description?: string;
  artifact_id?: string | null;
  finding_id?: string | null;
  execution_id?: string | null;
  asset_ids?: string[];
  sha256?: string | null;
  captured_at: string;
  captured_by?: string | null;
  source_version?: string | null;
  metadata?: JsonObject;
}

interface WireOperatorProfile extends WireEntity {
  revision: number;
  display_name: string;
  email?: string | null;
  role?: string | null;
  active: boolean;
  activated_at?: string | null;
  metadata?: JsonObject;
}

interface WireProvider extends WireEntity {
  name: string;
  provider_type: string;
  endpoint?: string | null;
  enabled?: boolean;
  hold?: WireRuntimeHold | null;
  is_local?: boolean;
  secret_ref?: string | null;
  openrouter_management_secret_ref?: string | null;
  model_allowlist?: string[];
  capabilities?: Record<string, boolean>;
  capability_verifications?: Record<
    string,
    {
      model: string;
      status: "verified" | "failed";
      checked_at: string;
      contract_version: string;
      failure_detail?: string | null;
    }
  >;
  privacy?: {
    local_only?: boolean;
    retention?: string | null;
    residency?: string[];
    permits_sensitive_data?: boolean;
    auto_share_tool_results?: boolean;
  };
  metadata?: JsonObject;
}

interface WireProviderRuntimeHealth extends JsonObject {
  provider_id: string;
  healthy: boolean;
  models?: string[];
  model_descriptors?: WireModelDescriptor[];
  unlisted_models?: string[];
  unlisted_model_descriptors?: WireModelDescriptor[];
  detail?: string | null;
  credential_verified?: boolean | null;
  catalog_source?: string | null;
  key_expires_at?: string | null;
  key_limit_remaining?: number | null;
  provider_revision?: number | null;
}

interface WireOpenRouterCreditSnapshot extends JsonObject {
  provider_id: string;
  status: "observed" | "unavailable";
  checked_at: string;
  observed_at?: string | null;
  total_credits_usd?: number | null;
  total_usage_usd?: number | null;
  remaining_usd?: number | null;
  reason_code?: OpenRouterCreditSnapshot["reasonCode"] | null;
}

interface WireModelDescriptor extends JsonObject {
  id: string;
  name: string;
  description?: string | null;
  canonical_slug?: string | null;
  context_window?: number | null;
  max_output_tokens?: number | null;
  input_modalities?: string[];
  output_modalities?: string[];
  supported_parameters?: string[];
  pricing?: Record<string, string>;
  expiration_date?: string | null;
}

interface WireProviderVerificationResponse extends JsonObject {
  provider_id: string;
  provider_revision: number;
  verification: {
    model: string;
    status: "verified" | "failed";
    checked_at: string;
    contract_version: string;
    failure_detail?: string | null;
  };
}

interface WireProviderCatalogEntry extends JsonObject {
  flavor: string;
  adapter: string;
  display_name: string;
  local: boolean;
  default_base_url?: string | null;
  suggested_key_env?: string | null;
  support_tier: ProviderCatalogEntry["supportTier"];
  notes?: string | null;
}

interface WireLocalProviderDetection extends JsonObject {
  flavor: string;
  display_name: string;
  endpoint: string;
  models?: string[];
}

interface WireKnowledgeSource extends WireEntity {
  engagement_id: string;
  name: string;
  source_type: string;
  artifact_id?: string | null;
  status: string;
  citation?: string | null;
  document_count?: number;
  metadata?: JsonObject;
}

interface WireLibraryItem extends WireEntity {
  name: string;
  source_type: string;
  artifact_id?: string | null;
  status: string;
  citation?: string | null;
  document_count?: number;
  metadata?: JsonObject;
}

interface WireKnowledgeRerankerStatus extends JsonObject {
  state: KnowledgeIndexStatus["state"];
  model: string;
  downloaded_bytes: number;
  total_bytes: number;
  detail?: string | null;
}

interface WireKnowledgeIndexStatus extends JsonObject {
  backend: string;
  state: KnowledgeIndexStatus["state"];
  model: string;
  downloaded_bytes: number;
  total_bytes: number;
  detail?: string | null;
  reranker?: WireKnowledgeRerankerStatus | null;
}

interface WireChatCitation extends JsonObject {
  source_id: string;
  name: string;
  citation?: string | null;
  artifact_id?: string | null;
  chunk_id: string;
  page?: number | null;
  excerpt: string;
}

interface WireChatCompletion extends JsonObject {
  turn_id?: string | null;
  session_id?: string | null;
  backend?: "provider" | "harness";
  provider_id?: string | null;
  harness_profile_id?: string | null;
  harness_session_id?: string | null;
  harness_turn_id?: string | null;
  model: string;
  message: { id?: string | null; role: "assistant"; content: string; reasoning?: string };
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    reasoning_tokens?: number;
  };
  context_usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    reasoning_tokens?: number;
  } | null;
  elapsed_ms?: number | null;
  approval_wait_ms?: number | null;
  finish_reason?: string | null;
  provider_request_id?: string | null;
  citations?: WireChatCitation[];
  tool_suggestions?: JsonObject | null;
  progress_prefix_utf16_length?: number | null;
  work_steps?: unknown[] | null;
}

interface WireContextSourceReference extends JsonObject {
  source_kind: string;
  source_id: string;
  sequence?: number | null;
}

interface WireContextMemoryItem extends JsonObject {
  text: string;
  sources?: WireContextSourceReference[];
}

interface WireContextMemory extends JsonObject {
  objective?: string | null;
  summary: string;
  user_requests?: WireContextMemoryItem[];
  current_state?: WireContextMemoryItem[];
  confirmed_facts?: WireContextMemoryItem[];
  decisions?: WireContextMemoryItem[];
  constraints?: WireContextMemoryItem[];
  attempts?: WireContextMemoryItem[];
  corrections?: WireContextMemoryItem[];
  references?: WireContextMemoryItem[];
  open_questions?: WireContextMemoryItem[];
  evidence_ids?: string[];
  artifact_ids?: string[];
}

interface WireContextSnapshot extends WireEntity {
  owner_type: "chat_session" | "agent_run";
  owner_id: string;
  version: number;
  status: "ready" | "failed";
  compacted_through: number;
  memory?: WireContextMemory | null;
  source_references?: WireContextSourceReference[];
  provider_profile_id: string;
  model: string;
  prompt_version: string;
  usage?: WireChatCompletion["usage"];
  cost_usd?: number;
  error?: string | null;
  quality?: string | null;
  dropped_items?: number | null;
}

interface WireContextWorkingNotes extends JsonObject {
  content?: string | null;
  revision?: number | null;
  updated_at?: string | null;
  turn_id?: string | null;
}

interface WireContextStatus extends JsonObject {
  owner_type: "chat_session" | "agent_run";
  owner_id: string;
  status: "not_needed" | "ready" | "stale" | "failed" | "runtime_managed";
  context_window: number;
  max_output_tokens: number;
  target_input_tokens: number;
  compacted_input_target?: number | null;
  capacity_source?: "model_catalog" | "known_model" | "configured" | "fallback" | "runtime" | null;
  capacity_estimated?: boolean;
  metadata_revision?: string | null;
  route_limits_required?: boolean;
  route_limits_verified?: boolean;
  eligible_route_count?: number | null;
  route_context_window?: number | null;
  route_input_limit?: number | null;
  binding_limit?: string | null;
  window_limit?: string | null;
  input_capacity?: number | null;
  input_limit_binds?: boolean;
  estimated_input_tokens?: number;
  estimate_calibration?: number | null;
  last_provider_request?: {
    instructions: number;
    conversation: number;
    tool_schemas: number;
    tool_results: number;
    other: number;
    estimated_total: number;
    reported_input_tokens?: number | null;
    reported_cached_input_tokens?: number | null;
    attempt: number;
  } | null;
  compacted_through?: number;
  source_references?: WireContextSourceReference[];
  compaction_usage?: WireChatCompletion["usage"];
  compaction_cost_usd?: number;
  snapshot?: WireContextSnapshot | null;
  quality?: string | null;
  working_notes?: WireContextWorkingNotes | null;
}

interface WireChatStreamEvent extends JsonObject {
  type:
    | "queued"
    | "admitted"
    | "started"
    | "task_plan"
    | "delta"
    | "message_delta"
    | "reasoning_delta"
    | "item_started"
    | "item_completed"
    | "usage"
    | "interrupted"
    | "completed"
    | "tool_started"
    | "tool_queued"
    | "tool_admitted"
    | "tool_completed"
    | "approval_required"
    | "callback_required"
    | "status"
    | "turn_status"
    | "item_upsert"
    | "output_delta"
    | "approval"
    | "interaction"
    | "checkpoint"
    | "notice"
    | "done"
    | "cancelled"
    | "error";
  schema_version?: "nebula.harness-activity/v1" | "nebula.harness-activity/v2";
  id?: string;
  sequence?: number;
  /** The Core runtime that numbered `sequence`; a new one counts from 1 again. */
  epoch?: string;
  wait_kind?: "process" | "subagents" | "reply";
  subagent_ids?: string[];
  vendor?: "codex_app_server" | "claude_agent_sdk" | "grok_acp";
  occurred_at?: string;
  external_session_id?: string;
  external_turn_id?: string;
  item_id?: string;
  parent_item_id?: string;
  item_kind?: HarnessActivityEvent["itemKind"];
  item_status?: string;
  title?: string;
  stream?: string;
  message?: WireChatCompletion["message"] | string;
  session_id?: string;
  backend?: "provider" | "harness";
  harness_profile_id?: string;
  citations?: WireChatCitation[];
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    reasoning_tokens?: number;
  };
  context_usage?: WireChatCompletion["context_usage"];
  elapsed_ms?: number | null;
  approval_wait_ms?: number | null;
  finish_reason?: string;
  provider_request_id?: string;
  detailed_usage?: JsonObject;
  artifact_ids?: string[];
  mode?: string | null;
  plan?: Array<{ id: string; title: string; status: "pending" | "in_progress" | "completed" | "blocked" }>;
  goal?: {
    objective: string;
    status: "pending" | "running" | "complete" | "blocked" | "failed" | "paused" | "usage_limited" | "budget_limited";
    progress?: number | null;
    current_step?: string | null;
    elapsed_ms?: number | null;
    token_budget?: number | null;
    tokens_used?: number | null;
    child_agents?: number;
  } | null;
  turn_id?: string;
  tool_call_id?: string;
  capability?: string;
  display_name?: string | null;
  arguments?: JsonObject;
  status?: string;
  summary?: string;
  evidence_ids?: string[];
  result_artifact_id?: string | null;
  artifacts?: Array<{
    artifact_id: string;
    kind: ToolArtifactReference["kind"];
    filename?: string | null;
    media_type: string;
    byte_count: number;
    observed_byte_count: number;
    sha256: string;
    searchable: boolean;
    truncated: boolean;
  }>;
  receipt?: JsonObject;
  step?: number;
  approval?: JsonObject;
  approval_id?: string;
  server_id?: string;
  tool_name?: string;
  provider_id?: string;
  model?: string;
  delta?: string;
  detail?: string;
  payload?: JsonObject;
  harness_session_id?: string;
  harness_turn_id?: string;
  queued_at?: string;
  admitted_at?: string;
  queue_position?: number | null;
  capacity_lane?: "direct" | "background";
}

interface WireHarnessActivityEventPage extends JsonObject {
  events: WireChatStreamEvent[];
  next_sequence: number;
}

interface WireHarnessTurn extends WireEntity {
  status: HarnessTurnDetail["status"];
  origin: HarnessTurnDetail["origin"];
  harness_session_id: string;
  chat_session_id?: string | null;
  run_id?: string | null;
  error?: string | null;
  response?: string | null;
  metadata?: JsonObject;
}

interface WireChatSession extends WireEntity {
  engagement_id: string;
  title: string;
  notebook_path?: string | null;
  backend?: "provider" | "harness";
  provider_profile_id?: string | null;
  harness_profile_id?: string | null;
  harness_session_id?: string | null;
  parent_session_id?: string | null;
  forked_from_message_id?: string | null;
  model?: string | null;
  metadata?: JsonObject;
}

interface WireRuntimeHold {
  reason?: string | null;
  placed_at: string;
}

function mapRuntimeHold(value: WireRuntimeHold | null | undefined): RuntimeHold | undefined {
  return value ? { reason: value.reason ?? undefined, placedAt: value.placed_at } : undefined;
}

interface WireHarnessProfile extends WireEntity {
  name: string;
  kind: HarnessProfile["kind"];
  connection_mode: HarnessProfile["connectionMode"];
  transport: HarnessProfile["transport"];
  executable?: string | null;
  home_directory?: string | null;
  endpoint?: string | null;
  auth_mode: HarnessProfile["authMode"];
  secret_ref?: string | null;
  default_model?: string | null;
  permission_mode?: HarnessProfile["permissionMode"];
  tool_routing?: HarnessProfile["toolRouting"];
  enabled: boolean;
  hold?: WireRuntimeHold | null;
  privacy?: {
    local_only?: boolean;
    permits_sensitive_data?: boolean;
    auto_share_tool_results?: boolean;
  };
  native_capabilities?: {
    workspace_access?: "none" | "read" | "write";
    shell?: boolean;
    web_search?: boolean;
    web_fetch?: boolean;
    browser?: boolean;
    computer_use?: boolean;
    image_generation?: boolean;
    skills?: boolean;
    subagents?: boolean;
  };
  capabilities?: {
    authentication_state?: "verified" | "failed" | "unverified";
    mcp?: boolean;
    session_state?: "verified" | "failed" | "unverified";
    turn_state?: "verified" | "failed" | "unverified";
    last_successful_turn_at?: string | null;
    last_turn_failure_reason?: string | null;
    exercised_capabilities?: string[];
    checked_at?: string | null;
    harness_version?: string | null;
    protocol_version?: string | null;
    detail?: string | null;
    models?: string[];
    model_options?: Array<{
      model: string;
      image_input?: boolean;
      reasoning_efforts?: Array<{ id: string; label: string; description?: string }>;
      default_reasoning_effort?: string | null;
      service_tiers?: Array<{ id: string; label: string; description?: string }>;
      default_service_tier?: string | null;
      cyber_access_programs?: Array<"standard" | "daybreakBlue" | "daybreakRed"> | null;
    }>;
    activity_replay?: boolean;
    reasoning_summaries?: boolean;
    plans?: boolean;
    planning_mode?: boolean;
    goal_monitoring?: boolean;
    skill_invocation?: boolean;
    modes?: string[];
    live_command_output?: boolean;
    file_diffs?: boolean;
    detailed_usage?: boolean;
    interactions?: boolean;
    hooks?: boolean;
    subagent_activity?: boolean;
    subagent_control?: boolean;
    checkpoint_rewind?: boolean;
    steering?: boolean;
    interruption?: boolean;
  };
}

interface WireHarnessInteraction extends WireEntity {
  harness_turn_id: string;
  status: HarnessInteraction["status"];
  kind: HarnessInteraction["kind"];
  prompt: string;
  questions?: JsonObject[];
  response_schema?: JsonObject;
  contains_secret?: boolean;
}

interface WireMcpServerProfile extends WireEntity {
  name: string;
  metadata?: JsonObject;
  description?: string | null;
  transport: McpServerProfile["transport"];
  command?: string | null;
  arguments?: string[];
  url?: string | null;
  auth_mode: McpServerProfile["authMode"];
  bearer_secret_ref?: string | null;
  header_secret_refs?: Record<string, string>;
  environment_secret_refs?: Record<string, string>;
  enabled: boolean;
  required: boolean;
  trusted_stdio: boolean;
  default_approval: McpServerProfile["defaultApproval"];
  tool_overrides?: Record<string, McpServerProfile["defaultApproval"]>;
  capabilities?: {
    checked_at?: string | null;
    failed_at?: string | null;
    detail?: string | null;
    tools?: Array<{
      name: string;
      description?: string;
      read_only?: boolean;
      destructive?: boolean;
      open_world?: boolean;
      credentialed?: boolean | null;
    }>;
  };
}

interface WireHarnessSession extends WireEntity {
  engagement_id: string;
  harness_profile_id: string;
  display_name?: string | null;
  model: string;
  status: HarnessSessionSummary["status"];
  mcp_server_ids?: string[];
  metadata?: JsonObject;
  last_activity_at: string;
}

interface WireHarnessSessionActivity extends JsonObject {
  commands?: HarnessSessionActivity["commands"];
  commands_discovered?: boolean;
  session_id: string;
  session_status: HarnessSessionSummary["status"];
  busy: boolean;
  live: boolean;
  turn_id?: string | null;
  turn_status?: HarnessSessionActivity["turnStatus"] | null;
  turn_origin?: HarnessSessionActivity["turnOrigin"] | null;
  last_turn_id?: string | null;
  last_turn_status?: HarnessSessionActivity["lastTurnStatus"] | null;
  last_turn_origin?: HarnessSessionActivity["lastTurnOrigin"] | null;
  started_at?: string | null;
  last_activity_at: string;
  detail: string;
  mode?: string | null;
  plan?: Array<{
    id: string;
    title: string;
    status: "pending" | "in_progress" | "completed" | "blocked";
  }>;
  goal?: {
    objective: string;
    status: "pending" | "running" | "complete" | "blocked" | "failed" | "paused" | "usage_limited" | "budget_limited";
    progress?: number | null;
    current_step?: string | null;
    elapsed_ms?: number | null;
    token_budget?: number | null;
    tokens_used?: number | null;
    child_agents?: number;
  } | null;
}

interface WireChatTurn extends WireEntity {
  session_id: string;
  started_at?: string;
  status: ChatTurn["status"];
  queued_at?: string | null;
  admitted_at?: string | null;
  queue_position?: number | null;
  capacity_lane?: "direct" | "background" | null;
  admission_reason?: string | null;
  content?: string;
  reasoning?: string;
  approval_id?: string | null;
  harness_turn_id?: string | null;
  tool_call_ids?: string[];
  tool_calls?: Array<{
    tool_call_id: string;
    capability: string;
    display_name?: string | null;
    status: string;
    arguments?: Record<string, unknown>;
    summary?: string | null;
  }>;
  error?: string | null;
  recovery_blocked?: boolean;
  unresolved_tool_call_ids?: string[];
  unresolved_hook_execution_ids?: string[];
  results_url?: string | null;
  process_id?: string | null;
  wait_kind?: "process" | "subagents" | "reply" | null;
  wait_summary?: string | null;
  subagent_ids?: string[];
  recoverable?: boolean;
}

interface WirePersistedChatMessage extends WireEntity {
  engagement_id: string;
  session_id: string;
  sequence: number;
  role: "user" | "assistant" | "system";
  content: string;
  reasoning?: string;
  content_blocks?: Array<{
    type: "text" | "code" | "image" | "artifact" | "citation" | "activity";
    text?: string | null;
    language?: string | null;
    artifact_id?: string | null;
    media_type?: string | null;
    alt?: string | null;
    activity_id?: string | null;
    metadata?: JsonObject;
  }>;
  source_message_id?: string | null;
  provider_profile_id?: string | null;
  model?: string | null;
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    reasoning_tokens?: number;
  } | null;
  elapsed_ms?: number | null;
  approval_wait_ms?: number | null;
  finish_reason?: string | null;
  provider_request_id?: string | null;
  citations?: WireChatCitation[];
  metadata?: JsonObject;
}

interface WireExecutionLimits extends JsonObject {
  cpu_count: number;
  memory_mb: number;
  pids: number;
  timeout_seconds: number;
  output_bytes_per_stream: number;
}

interface WireExecutionRuntime extends JsonObject {
  language: "bash" | "sh" | "python";
  interpreter: string;
  arguments?: string[];
  runtime_digest: string;
  image: string;
  runner_profile_id: string;
  runner_profile_revision: number;
  runner_runtime: "docker" | "podman";
  runner_isolation: string;
  runner_executable: string;
  runner_platform: string;
  runner_context?: string | null;
  runner_socket?: string | null;
}

interface WireExecutionNetwork extends JsonObject {
  mode: "none" | "scoped";
  target?: string | null;
  ports?: number[];
  resolved_addresses?: string[];
  scope_policy_id?: string | null;
  scope_policy_revision?: number | null;
}

interface WireExecutionOrigin extends JsonObject {
  kind: "assistant_message" | "rerun" | "selection";
  message_id?: string | null;
  block_ordinal?: number | null;
  block_sha256?: string | null;
  selection_start_byte?: number | null;
  selection_end_byte?: number | null;
  execution_id?: string | null;
  source_kind?: string | null;
  source_id?: string | null;
  source_label?: string | null;
  source_sha256?: string | null;
}

interface WireOperatorExecution extends WireEntity {
  engagement_id: string;
  operator_id: string;
  origin: WireExecutionOrigin;
  language: "bash" | "sh" | "python";
  source_sha256: string;
  source_artifact_id: string;
  source_preview?: string;
  runtime: WireExecutionRuntime;
  network: WireExecutionNetwork;
  limits: WireExecutionLimits;
  workspace: "/workspace";
  policy_decision: string;
  status: OperatorExecution["status"];
  error_code?: string | null;
  error_detail?: string | null;
  queued_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  exit_code?: number | null;
  output_truncated?: boolean;
  evidence_id?: string | null;
  workspace_changes?: Array<{
    path: string;
    change: "added" | "modified" | "deleted";
    size?: number | null;
  }>;
}

interface WireExecutionPreflight extends JsonObject {
  allowed: boolean;
  error_code?: string | null;
  detail: string;
  canonical_language?: "bash" | "sh" | "python" | null;
  source_sha256?: string | null;
  runtime?: WireExecutionRuntime | null;
  network?: WireExecutionNetwork | null;
  limits: WireExecutionLimits;
  workspace: "/workspace";
  policy_rule?: string | null;
  preview_fingerprint?: string | null;
  preview_token?: string | null;
  expires_at?: string | null;
}

interface WireExecutionCapabilities extends JsonObject {
  engagement_id: string;
  ready: boolean;
  runtimes: Array<{
    language: "bash" | "sh" | "python";
    aliases: string[];
    offline: boolean;
    scoped_network: boolean;
    unrestricted_network: boolean;
    detail?: string | null;
  }>;
  limits: WireExecutionLimits;
  workspace: "/workspace";
}

interface WireContainerTerminalCapabilities extends JsonObject {
  engagement_id: string;
  ready: boolean;
  detail?: string | null;
  error_code?: string | null;
  workspace_entries?: number | null;
  workspace_max_entries?: number | null;
  source_image: string;
  installed_packages: string[];
  network: WireContainerTerminalNetwork;
  security: WireContainerTerminalSecurity;
  workspace: "/workspace";
  limits: WireExecutionLimits;
  idle_timeout_seconds: number;
  fresh_container: true;
}

interface WireContainerTerminalRuntime extends JsonObject {
  source_image: string;
  base_image: string;
  base_image_digest: string;
  image: string;
  image_digest: string;
  installed_packages: string[];
  interpreter: string;
  arguments: string[];
  runner_profile_id: string;
  runner_profile_revision: number;
  runner_runtime: "docker" | "podman";
  runner_isolation: string;
  runner_executable: string;
  runner_platform: string;
  runner_context?: string | null;
}

interface WireContainerTerminalNetwork extends JsonObject {
  mode: "unrestricted" | "vpn";
  runtime_network: "bridge" | "private_namespace";
  vpn_profile_id?: string | null;
  vpn_profile_revision?: number | null;
  vpn_profile_name?: string | null;
  published_ports: Array<{ port: number; protocol: "tcp" | "udp" }>;
}

interface WireContainerTerminalSecurity extends JsonObject {
  container_user: "root";
  root_filesystem: "writable";
  linux_capabilities: string[];
  no_new_privileges: boolean;
  host_network: boolean;
  runtime_socket: boolean;
  host_shell: boolean;
}

interface WireContainerTerminalPreflight extends JsonObject {
  allowed: boolean;
  error_code?: string | null;
  detail: string;
  runtime?: WireContainerTerminalRuntime | null;
  network: WireContainerTerminalNetwork;
  security: WireContainerTerminalSecurity;
  limits: WireExecutionLimits;
  workspace: "/workspace";
  policy_rule?: string | null;
  preview_fingerprint?: string | null;
  preview_token?: string | null;
  expires_at?: string | null;
  idle_timeout_seconds: number;
  fresh_container: true;
}

interface WireContainerTerminalSession extends JsonObject {
  session_id: string;
  created_at: string;
  websocket_ticket: string;
  ticket_expires_at: string;
  websocket_path: string;
  reconnect_grace_seconds: number;
  replay_max_bytes: number;
  last_sequence: number;
}

interface WireContainerTerminalRecovery extends JsonObject {
  active: boolean;
  session?: WireContainerTerminalSession | null;
  runtime?: WireContainerTerminalRuntime | null;
  network?: WireContainerTerminalNetwork | null;
}

interface WireContainerTerminalRecoveryList extends JsonObject {
  sessions: Array<{
    session: WireContainerTerminalSession;
    runtime: WireContainerTerminalRuntime;
    network?: WireContainerTerminalNetwork | null;
  }>;
}

interface WireContainerTerminalCapacity extends JsonObject {
  active_sessions: number;
  available_sessions: number;
  max_active_sessions: number;
}

interface WireContainerTerminalPublicIpStatus extends JsonObject {
  address: string;
  observed_at: string;
  stale: boolean;
}

interface WireWorkspaceListing extends JsonObject {
  engagement_id: string;
  path: string;
  entries: Array<{
    path: string;
    name: string;
    kind: "file" | "directory" | "symlink" | "other";
    size: number;
    modified_at: string;
  }>;
  offset: number;
  next_offset?: number | null;
  total: number;
}

interface WireWorkspaceSearchResult extends JsonObject {
  engagement_id: string;
  query: string;
  mode: "files" | "text";
  matches: Array<{
    path: string;
    kind: "path" | "content";
    line?: number | null;
    column?: number | null;
    preview: string;
  }>;
  scanned_files: number;
  unsearched_count?: number;
  unsearched_files?: string[];
  truncated: boolean;
}

interface WireSourceControlStatus extends JsonObject {
  engagement_id: string;
  state: SourceControlStatus["state"];
  branch?: string | null;
  head?: string | null;
  files: Array<{
    path: string;
    index_status: SourceControlStatus["files"][number]["indexStatus"];
    worktree_status: SourceControlStatus["files"][number]["worktreeStatus"];
    original_path?: string | null;
  }>;
  truncated: boolean;
  detail: string;
}

interface WireSourceControlDiff extends JsonObject {
  engagement_id: string;
  path: string;
  staged: boolean;
  text: string;
  truncated: boolean;
  head?: string | null;
}

interface WireWorkspacePreview extends JsonObject {
  engagement_id: string;
  path: string;
  text: string;
  bytes_returned: number;
  truncated: boolean;
  preview_sha256: string;
  first_line?: number;
  starts_inside_line?: boolean;
  match_offset?: number | null;
}

interface WireRunnerProfile extends JsonObject {
  id: string;
  name: string;
  runtime_type?: RunnerProfile["runtimeType"];
  runtime?: RunnerProfile["runtimeType"];
  executable: string;
  context?: string | null;
  socket?: string | null;
  platform?: string;
  isolation_mode?: RunnerProfile["isolationMode"];
  isolation?: RunnerProfile["isolationMode"];
  state?: RunnerProfile["state"];
  enabled?: boolean;
  healthy?: boolean;
  last_checked_at?: string | null;
  last_health_at?: string | null;
  detail?: string | null;
  last_health_detail?: string | null;
  seccomp_profile?: string | null;
  revision?: number;
}

interface WireEngagementScope extends JsonObject {
  id?: string;
  engagement_id: string;
  allowed_cidrs?: string[];
  allowed_domains?: string[];
  allowed_urls?: string[];
  allowed_ports?: number[];
  allow_all_targets?: boolean;
  bypass_permissions?: boolean;
  not_before?: string | null;
  not_after?: string | null;
  prohibited_actions?: string[];
  local_only?: boolean;
  tool_suggestions?: boolean;
  on_demand_tools?: boolean;
  always_loaded_tools?: string[];
  max_concurrency?: number;
  grants?: Array<{
    risk_classes?: string[];
    tool_names?: string[];
    targets?: string[];
    granted_at?: string;
    expires_at?: string;
    granted_by?: string;
  }>;
  revision?: number;
}

interface WireScopeToolCandidate extends JsonObject {
  name: string;
  server_id: string;
  server_name: string;
  tool_name: string;
  description?: string;
}

interface WireScopeImport extends WireEntity {
  engagement_id: string;
  artifact_id: string;
  filename: string;
  source_type: string;
  source_sha256: string;
  base_scope_revision: number;
  status: ScopeImport["status"];
  candidates?: Array<{
    id: string;
    target_type: "cidr" | "domain" | "url";
    classification: "allowed" | "excluded" | "ambiguous";
    raw_value: string;
    normalized_value?: string | null;
    source_location?: string;
    source_excerpt?: string;
    warnings?: string[];
  }>;
  warnings?: string[];
  provenance?: {
    backend_kind?: "provider" | "harness";
    provider_profile_id: string;
    harness_profile_id?: string | null;
    model: string;
    prompt_version: string;
    source_sha256: string;
    generated_at: string;
    provider_request_ids?: string[];
  } | null;
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
    reasoning_tokens?: number;
  };
  error_detail?: string | null;
  applied_candidate_ids?: string[];
  applied_scope_policy_id?: string | null;
  applied_scope_revision?: number | null;
}

export interface ProjectViewLease {
  leaseId: string;
  projectId: string;
  expiresAt: string;
  renewAfterSeconds: number;
  runtime: { state: "ready" | "starting" | "held"; reason?: string };
}

export interface ApiClientOptions {
  baseUrl?: string;
  token?: string | (() => string | undefined);
  fetch?: typeof globalThis.fetch;
}

// Core's own limits for a first Kali build and a web search download.
const IMAGE_BUILD_WAIT_MS = 5_400_000;
const IMAGE_DOWNLOAD_WAIT_MS = 1_200_000;

export class ApiError extends Error {
  readonly status: number;
  readonly requestId?: string;
  readonly details?: unknown;
  readonly errorId?: string;
  readonly code?: string;
  readonly feature?: string;
  readonly retryable?: boolean;
  readonly helpArticle?: string;
  readonly operationId?: string;
  readonly reasonCode?: string;
  readonly operatorDetail?: string;
  readonly impact?: string;
  readonly remediationId?: string;
  readonly recoveryAction?: string;
  readonly recoveryDestination?: string;
  /** How long Core asked the client to wait before repeating the request. */
  readonly retryAfterMs?: number;

  constructor(
    message: string,
    status: number,
    requestId?: string,
    details?: unknown,
    retryAfterMs?: number,
  ) {
    const envelope =
      details && typeof details === "object"
        ? (details as Record<string, unknown>)
        : undefined;
    const errorId = stringField(envelope?.error_id);
    const correlatedRequestId = requestId ?? stringField(envelope?.request_id);
    const reference = errorId ?? correlatedRequestId;
    super(reference ? `${message} Reference: ${reference}.` : message);
    this.name = "ApiError";
    this.status = status;
    this.requestId = correlatedRequestId;
    this.details = details;
    this.errorId = errorId;
    this.code = stringField(envelope?.code);
    this.feature = stringField(envelope?.feature);
    this.retryable =
      typeof envelope?.retryable === "boolean" ? envelope.retryable : undefined;
    this.helpArticle = stringField(envelope?.help_article);
    this.operationId = stringField(envelope?.operation_id);
    this.reasonCode = stringField(envelope?.reason_code);
    this.operatorDetail = stringField(envelope?.operator_detail);
    this.impact = stringField(envelope?.impact);
    this.remediationId = stringField(envelope?.remediation_id);
    this.recoveryAction = stringField(envelope?.recovery_action);
    this.recoveryDestination = stringField(envelope?.recovery_destination);
    this.retryAfterMs = retryAfterMs;
    rememberDiagnosticErrorPresentation(reference, {
      retryable: this.retryable,
      code: this.code,
      reasonCode: this.reasonCode,
      operatorDetail: this.operatorDetail,
      impact: this.impact,
      remediationId: this.remediationId,
    });
  }
}

function normalizeBaseUrl(value?: string): string {
  const origin =
    value?.trim() || globalThis.location?.origin || "http://127.0.0.1";
  const withoutSlash = origin.replace(/\/+$/, "");
  return withoutSlash.endsWith("/api/v1")
    ? withoutSlash
    : `${withoutSlash}/api/v1`;
}

function numberField(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function stringField(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function objectOptions(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return { ...(value as Record<string, unknown>) };
}

function configuredDefaultModel(value?: string): string | undefined {
  return value?.trim() || undefined;
}

function configuredModelAllowlist(
  values: string[] | undefined,
  defaultModel?: string,
): string[] {
  const selected = [
    ...new Set((values ?? []).map((value) => value.trim()).filter(Boolean)),
  ];
  return selected.length && defaultModel
    ? [...new Set([defaultModel, ...selected])]
    : selected;
}

function normalizedIdentifiers(values?: string[]): string[] {
  return [
    ...new Set(
      (values ?? []).map((value) => value.trim().toUpperCase()).filter(Boolean),
    ),
  ];
}

function page<T>(items: T[]): Page<T> {
  return { items, total: items.length };
}

const MAX_LIST_LIMIT = 1_000;
// The notebook worker sends events of up to 2 MB, plus Core's event envelope.
const NOTEBOOK_EVENT_FRAME_LIMIT = 4 * 1024 * 1024;
/** Evidence records read per page; Evidence lists load further pages on request. */
export const EVIDENCE_PAGE_SIZE = 200;
/** Longest provider call Core may make while preparing a turn before it answers. */
const CHAT_ACCEPTANCE_TIMEOUT_MS = 15 * 60_000;
const CHAT_RECONNECT_HEADER_TIMEOUT_MS = 45_000;
/** A request Core never received after this long reached nobody; its local record is cleared. */
const UNRECEIVED_REQUEST_RETENTION_MS = 60 * 60_000;
/**
 * Core queues every provider turn before it admits it, and a free slot admits
 * it within milliseconds. A wait is reported only once it lasts this long, so
 * a turn that starts at once never shows a queue position.
 */
const CHAT_QUEUE_NOTICE_DELAY_MS = 400;

function engagementQuery(engagementId: string, offset: number): string {
  return `engagement_id=${encodeURIComponent(engagementId)}&limit=${MAX_LIST_LIMIT}&offset=${offset}`;
}

function globalListPath(resource: string, offset: number): string {
  return `${resource}?limit=${MAX_LIST_LIMIT}&offset=${offset}`;
}

function mapEngagement(value: WireEngagement): EngagementSummary {
  return {
    id: value.id,
    name: value.name,
    description: value.description ?? "",
    clientName: value.client_name ?? undefined,
    status: value.status,
    tags: value.tags ?? [],
    workEnabled: value.work_enabled === true,
    workStages: (value.work_stages ?? []).map((stage) => ({ key: stage.key, label: stage.label, flagWhenEmpty: stage.flag_when_empty === true, ...(stage.criteria ? { criteria: stage.criteria } : {}) })),
    workKinds: (value.work_kinds ?? []).map((kind) => ({ key: kind.key, label: kind.label, description: kind.description ?? "", parentKind: kind.parent_kind ?? null, firstStage: kind.first_stage ?? null, lastStage: kind.last_stage ?? null })),
    workOutcomes: (value.work_outcomes ?? []).map((outcome) => ({ key: outcome.key, label: outcome.label, final: outcome.final !== false, tone: (["green", "red", "orange", "blue", "muted"].includes(outcome.tone ?? "") ? outcome.tone : "muted") as WorkOutcomeTone })),
    revision: typeof value.revision === "number" ? value.revision : undefined,
    parentEngagementId: value.parent_engagement_id ?? undefined,
    workspacePath: value.workspace_path ?? undefined,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    scopeAssetCount: numberField(value.metadata?.scope_asset_count),
    assistantDefaults: value.assistant_defaults ? mapAssistantDefaults(value.assistant_defaults) : undefined,
    priority: value.metadata?.priority === "high" ? "high" : undefined,
  };
}

function mapAssistantDefaults(value: WireAssistantDefaults): AssistantDefaults {
  return {
    backend: value.backend,
    providerId: value.provider_id,
    harnessId: value.harness_id,
    model: value.model,
    reasoningEffort: value.reasoning_effort,
    harnessReasoningEffort: value.harness_reasoning_effort,
    harnessServiceTier: value.harness_service_tier,
    harnessMode: value.harness_mode,
    mcpServerIds: value.mcp_server_ids,
    mcpContextMode: value.mcp_context_mode ?? "on_demand",
    hookIds: value.hook_ids,
    allowSubagents: value.allow_subagents,
    subagentProviderId: value.subagent_provider_id,
    subagentHarnessId: value.subagent_harness_profile_id,
    subagentModel: value.subagent_model,
    maxActiveSubagents: value.max_active_subagents,
    subagentReasoningEffort: value.subagent_reasoning_effort,
    allowAgentMessaging: value.allow_agent_messaging,
  };
}

const assistantDefaultWireKeys: Record<keyof AssistantDefaults, keyof WireAssistantDefaults> = {
  backend: "backend",
  providerId: "provider_id",
  harnessId: "harness_id",
  model: "model",
  reasoningEffort: "reasoning_effort",
  harnessReasoningEffort: "harness_reasoning_effort",
  harnessServiceTier: "harness_service_tier",
  harnessMode: "harness_mode",
  mcpServerIds: "mcp_server_ids",
  mcpContextMode: "mcp_context_mode",
  hookIds: "hook_ids",
  allowSubagents: "allow_subagents",
  subagentProviderId: "subagent_provider_id",
  subagentHarnessId: "subagent_harness_profile_id",
  subagentModel: "subagent_model",
  maxActiveSubagents: "max_active_subagents",
  subagentReasoningEffort: "subagent_reasoning_effort",
  allowAgentMessaging: "allow_agent_messaging",
};

function mapTerminalRecordingTools(
  value: WireTerminalRecordingTools,
): TerminalRecordingTools {
  return {
    engagementId: value.engagement_id,
    inventoryStatus: value.inventory_status,
    runtimeImageDigest: value.runtime_image_digest ?? undefined,
    manifestSha256: value.manifest_sha256 ?? undefined,
    defaultTools: value.default_tools,
    customTools: value.custom_tools,
    disabledTools: value.disabled_tools,
    effectiveTools: value.effective_tools,
    revision: value.revision,
    updatedAt: value.updated_at ?? undefined,
  };
}

function mapRun(value: WireAgentRun): AgentRunSummary {
  const rawRuntimeOptions = value.runtime_snapshot?.runtime_options;
  const runtimeOptions = rawRuntimeOptions && typeof rawRuntimeOptions === "object" && !Array.isArray(rawRuntimeOptions)
    ? rawRuntimeOptions as JsonObject
    : undefined;
  const stages = Array.isArray(value.metadata?.stages)
    ? value.metadata.stages.flatMap((item) => {
        if (!item || typeof item !== "object" || Array.isArray(item)) return [];
        const stage = item as JsonObject;
        return typeof stage.title === "string" && typeof stage.objective === "string"
          ? [{ title: stage.title, objective: stage.objective }]
          : [];
      })
    : [];
  const rawRecovery = value.metadata?.restart_recovery;
  const recovery = rawRecovery && typeof rawRecovery === "object" && !Array.isArray(rawRecovery)
    ? rawRecovery as JsonObject
    : undefined;
  const effects = Array.isArray(recovery?.effects)
    ? recovery.effects.flatMap((item) => {
        if (!item || typeof item !== "object" || Array.isArray(item)) return [];
        const effect = item as JsonObject;
        return typeof effect.tool_call_id === "string" && typeof effect.tool_name === "string"
          ? [{
              toolCallId: effect.tool_call_id,
              toolName: effect.tool_name,
              riskClass: typeof effect.risk_class === "string" ? effect.risk_class : "unknown",
              statusAtRestart: typeof effect.status_at_restart === "string" ? effect.status_at_restart : "unknown",
            }]
          : [];
      })
    : [];
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    title: typeof value.metadata?.name === "string" && value.metadata.name.trim() ? value.metadata.name : value.objective,
    status: value.status,
    startedAt: value.started_at ?? undefined,
    updatedAt: value.updated_at,
    completedTasks: numberField(value.metadata?.completed_tasks),
    totalTasks: numberField(value.metadata?.total_tasks),
    spentUsd:
      typeof value.metadata?.spent_usd === "number"
        ? value.metadata.spent_usd
        : undefined,
    backend: value.backend ?? "native",
    harnessProfileId: value.harness_profile_id ?? undefined,
    harnessSessionId: value.harness_session_id ?? undefined,
    model: value.supervisor_model ?? undefined,
    reasoningEffort: typeof runtimeOptions?.reasoning_effort === "string" ? runtimeOptions.reasoning_effort : undefined,
    serviceTier: typeof runtimeOptions?.service_tier === "string" ? runtimeOptions.service_tier : undefined,
    objective: value.objective,
    finalSummary: typeof value.metadata?.final_summary === "string" ? value.metadata.final_summary : undefined,
    supervisorChatSessionId: typeof value.metadata?.supervisor_chat_session_id === "string" ? value.metadata.supervisor_chat_session_id : undefined,
    retryOfRunId: typeof value.metadata?.retry_of_run_id === "string" ? value.metadata.retry_of_run_id : undefined,
    remoteMcpConfirmed: value.runtime_snapshot?.remote_mcp_confirmed === true,
    scheduledFor: typeof value.metadata?.scheduled_for === "string" ? value.metadata.scheduled_for : undefined,
    repeatIntervalSeconds: typeof value.metadata?.repeat_interval_seconds === "number" ? value.metadata.repeat_interval_seconds : undefined,
    recurrenceError: typeof value.metadata?.recurrence_error === "string" ? value.metadata.recurrence_error : undefined,
    stages,
    restartRecovery: recovery
      ? {
          required: recovery.required === true,
          automatic: recovery.automatic === true,
          state: typeof recovery.state === "string" ? recovery.state : undefined,
          reason: typeof recovery.reason === "string" ? recovery.reason : undefined,
          unresolvedToolCallIds: Array.isArray(recovery.unresolved_tool_call_ids)
            ? recovery.unresolved_tool_call_ids.filter((item): item is string => typeof item === "string")
            : [],
          effects,
        }
      : undefined,
  };
}

function mapApprovalStatus(value: string): ApprovalSummary["status"] {
  if (value === "edited") return "approved";
  if (
    ["pending", "approved", "rejected", "expired", "cancelled"].includes(value)
  ) {
    return value as ApprovalSummary["status"];
  }
  return "cancelled";
}

function mapApproval(value: WireApproval): ApprovalSummary {
  const request = value.exact_request ?? {};
  const command =
    Array.isArray(request.argv) &&
    request.argv.every((item) => typeof item === "string")
      ? (request.argv as string[])
      : undefined;
  return {
    id: value.id,
    runId: value.run_id,
    engagementId: value.engagement_id,
    origin: value.origin ?? "mission",
    status: mapApprovalStatus(value.status),
    risk: mapRiskClass(value.risk_class),
    toolName: stringField(request.tool_name) ?? "Tool request",
    agentName: value.requested_by,
    target: value.target ?? "No network target",
    rationale: value.policy_rationale,
    expectedEffects:
      (value.expected_effects ?? []).join("; ") || "No effects declared",
    arguments:
      request.arguments && typeof request.arguments === "object"
        ? (request.arguments as JsonObject)
        : {},
    command,
    image: stringField(request.image),
    runtimeDigest: stringField(request.runtime_digest),
    credentialClass: value.credential_class ?? undefined,
    expiresAt: value.expires_at ?? undefined,
    createdAt: value.requested_at ?? value.created_at,
    argumentEditing: request.argument_editing !== false,
  };
}

function mapRiskClass(value: string): ApprovalSummary["risk"] {
  if (value === "credential_use") return "credentialed";
  if (["high_impact_action", "persistent_change"].includes(value)) return "high_impact";
  if (value === "destructive_change") return "destructive_change";
  if (["network_action", "workspace_write", "scope_change"].includes(value))
    return "active";
  return "passive";
}

const assetKinds = new Set<AssetSummary["kind"]>([
  "host",
  "domain",
  "url",
  "cloud",
  "repository",
  "other",
]);

function mapAsset(value: WireAsset): AssetSummary {
  const kind = assetKinds.has(value.asset_type as AssetSummary["kind"])
    ? (value.asset_type as AssetSummary["kind"])
    : "other";
  return {
    id: value.id,
    engagementId: value.engagement_id,
    displayName: value.name || value.hostname || value.address || value.id,
    kind,
    address: value.address ?? undefined,
    hostname: value.hostname ?? undefined,
    criticality: value.criticality ?? "medium",
    exposure:
      value.exposed === true
        ? "external"
        : value.exposed === false
          ? "internal"
          : "unknown",
    tags: value.tags ?? [],
    findingCount:
      typeof value.metadata?.finding_count === "number"
        ? value.metadata.finding_count
        : undefined,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
  };
}

const findingStatuses = new Set<FindingSummary["status"]>([
  "candidate",
  "validated",
  "confirmed",
  "accepted_risk",
  "false_positive",
  "remediated",
  "retest_passed",
  "retest_failed",
]);

function mapFinding(value: WireFinding): FindingSummary {
  const normalizedStatus = value.status.replaceAll(
    "-",
    "_",
  ) as FindingSummary["status"];
  return {
    id: value.id,
    engagementId: value.engagement_id,
    title: value.title,
    description: value.description ?? "",
    severity: value.severity,
    severityRationale: value.severity_rationale ?? "",
    status: findingStatuses.has(normalizedStatus)
      ? normalizedStatus
      : "candidate",
    assetIds: value.asset_ids ?? [],
    evidenceIds: value.evidence_ids ?? [],
    affectedAssetCount: value.asset_ids?.length ?? 0,
    evidenceCount: value.evidence_ids?.length ?? 0,
    cveIds: value.cve_ids ?? [],
    cweIds: value.cwe_ids ?? [],
    verifierId: value.verifier_id ?? undefined,
    verifiedAt: value.verified_at ?? undefined,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapTemplateOption(value: WireReportTemplateOption): ReportTemplateOption {
  return { value: value.value, label: value.label, ...(value.group ? { group: value.group } : {}) };
}

export function mapReportTemplateSpec(value: WireReportTemplateSpec): ReportTemplateSpec {
  return {
    format: value.format,
    name: value.name,
    version: value.version ?? "1",
    description: value.description ?? "",
    fields: (value.fields ?? []).map((field) => ({
      key: field.key,
      label: field.label,
      kind: field.kind,
      required: field.required ?? false,
      minLength: field.min_length ?? undefined,
      maxLength: field.max_length ?? undefined,
      options: (field.options ?? []).map(mapTemplateOption),
      optionsBy: field.options_by
        ? {
            field: field.options_by.field,
            map: Object.fromEntries(
              Object.entries(field.options_by.map).map(([key, options]) => [key, options.map(mapTemplateOption)]),
            ),
          }
        : undefined,
      default: field.default ?? undefined,
      locked: field.locked ?? false,
      help: field.help ?? "",
      portalLabel: field.portal_label ?? undefined,
      multiple: field.multiple ?? false,
      maxFileSizeBytes: field.max_file_size_bytes ?? undefined,
      assembledFromSections: field.assembled_from_sections ?? false,
    })),
    sections: (value.sections ?? []).map((section) => ({
      key: section.key,
      heading: section.heading,
      guidance: section.guidance ?? "",
      required: section.required ?? false,
      maxLength: section.max_length ?? undefined,
      scaffold: section.scaffold ?? "",
      targetField: section.target_field ?? undefined,
    })),
    assembly: Object.fromEntries(
      Object.entries(value.assembly ?? {}).map(([key, plan]) => [
        key,
        { sections: plan.sections, headingStyle: plan.heading_style ?? "plain", separator: plan.separator ?? "\n\n" },
      ]),
    ),
    source: value.source ?? {},
    limitEnforcement: value.limit_enforcement ?? "sign_off",
  };
}

function mapReportTemplate(value: WireReportTemplate): ReportTemplate {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    isDefault: value.is_default ?? false,
    spec: mapReportTemplateSpec(value.spec),
    rawSpec: value.spec as unknown as Record<string, unknown>,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapReportProposedEdit(value: WireReportProposedEdit): ReportProposedEdit {
  return {
    id: value.id,
    sectionKey: value.section_key ?? undefined,
    fieldKey: value.field_key ?? undefined,
    original: value.original ?? "",
    proposed: value.proposed,
    request: value.request ?? "",
    sources: value.sources ?? [],
    createdBy: value.created_by ?? "butler",
    createdAt: value.created_at,
    baseRevision: value.base_revision,
  };
}

function mapReport(value: WireReport): ReportSummary {
  return {
    templateId: value.template_id ?? undefined,
    template: value.template_snapshot ? mapReportTemplateSpec(value.template_snapshot) : undefined,
    fieldValues: value.field_values ?? {},
    sections: (value.sections ?? []).map((section) => ({
      key: section.key,
      heading: section.heading,
      body: section.body ?? "",
    })),
    goalSessionIds: value.goal_session_ids ?? [],
    limitEnforcement: value.limit_enforcement ?? undefined,
    proposedEdits: (value.proposed_edits ?? []).map(mapReportProposedEdit),
    metadata: value.metadata ?? {},
    id: value.id,
    engagementId: value.engagement_id,
    title: value.title,
    status: value.status,
    executiveSummary: value.executive_summary ?? "",
    findingIds: value.finding_ids ?? [],
    observationIds: value.observation_ids ?? [],
    noteTransforms: (value.note_transforms ?? []).map(mapReportNoteTransform),
    artifactIds: value.artifact_ids ?? [],
    executiveSummaryProvenance: value.executive_summary_provenance
      ? mapAIWritingProvenance(value.executive_summary_provenance)
      : undefined,
    signedOffBy: value.signed_off_by ?? undefined,
    signedOffAt: value.signed_off_at ?? undefined,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapAIWritingProvenance(value: WireAIWritingProvenance) {
  return {
    backendKind: value.backend_kind ?? "provider",
    providerProfileId: value.provider_profile_id,
    harnessProfileId: value.harness_profile_id ?? undefined,
    model: value.model,
    promptVersion: value.prompt_version,
    sourceSha256: value.source_sha256,
    instruction: value.instruction,
    generatedAt: value.generated_at,
    providerRequestId: value.provider_request_id ?? undefined,
  };
}

function mapReportNoteTransform(
  value: WireReportNoteTransform,
): ReportNoteTransform {
  return {
    observationId: value.observation_id,
    sourceRevision: value.source_revision,
    title: value.title,
    body: value.body,
    provenance: mapAIWritingProvenance(value.provenance),
  };
}

function writingProvenanceBody(
  value: ReportNoteTransform["provenance"],
): JsonObject {
  return {
    backend_kind: value.backendKind ?? "provider",
    provider_profile_id: value.providerProfileId,
    harness_profile_id: value.harnessProfileId,
    model: value.model,
    prompt_version: value.promptVersion,
    source_sha256: value.sourceSha256,
    instruction: value.instruction,
    generated_at: value.generatedAt,
    provider_request_id: value.providerRequestId,
  };
}

function reportNoteTransformBody(value: ReportNoteTransform): JsonObject {
  return {
    observation_id: value.observationId,
    source_revision: value.sourceRevision,
    title: value.title,
    body: value.body,
    provenance: writingProvenanceBody(value.provenance),
  };
}

function mapObservation(value: WireObservation): ObservationSummary {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    observationType: value.observation_type,
    title: value.title,
    body: value.body ?? "",
    assetIds: value.asset_ids ?? [],
    serviceIds: value.service_ids ?? [],
    evidenceIds: value.evidence_ids ?? [],
    source: value.source ?? undefined,
    confidence: value.confidence ?? 1,
    metadata: value.metadata ?? {},
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapReportRender(value: WireReportRender): ReportRender {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    reportId: value.report_id,
    reportRevision: value.report_revision,
    inputFingerprint: value.input_fingerprint,
    templateVersion: value.template_version,
    rendererVersion: value.renderer_version,
    status: value.status,
    warnings: value.warnings ?? [],
    generatedAt: value.generated_at ?? undefined,
    errorDetail: value.error_detail ?? undefined,
    revision: value.revision,
  };
}

function mapEngagementExport(value: WireEngagementExport): EngagementExport {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    status: value.status,
    includeArtifactFiles: value.include_artifact_files,
    attempts: value.attempts,
    phase: value.phase ?? undefined,
    recordsWritten: value.records_written,
    filesWritten: value.files_written,
    filesTotal: value.files_total ?? undefined,
    sizeBytes: value.size_bytes ?? undefined,
    recordCount: value.record_count ?? undefined,
    fileCount: value.file_count ?? undefined,
    excludedEntityKinds: value.excluded_entity_kinds ?? [],
    startedAt: value.started_at ?? undefined,
    completedAt: value.completed_at ?? undefined,
    errorDetail: value.error_detail ?? undefined,
    revision: value.revision,
  };
}

function mapGeneratedDraft(value: WireGeneratedDraft): GeneratedDraft {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    executionId: value.execution_id,
    providerProfileId: value.provider_profile_id,
    model: value.model,
    promptVersion: value.prompt_version,
    contextFingerprint: value.context_fingerprint,
    status: value.status,
    content: value.content
      ? {
          title: value.content.title,
          summary: value.content.summary ?? "",
          observations: value.content.observations ?? [],
          potentialFindings: (value.content.potential_findings ?? []).map(
            (item) => ({
              title: item.title,
              rationale: item.rationale ?? "",
            }),
          ),
          evidenceIds: value.content.evidence_ids ?? [],
          nextStep: value.content.next_step ? {
            title: value.content.next_step.title,
            rationale: value.content.next_step.rationale ?? "",
            command: value.content.next_step.command,
            language: value.content.next_step.language ?? "bash",
            networkTarget: value.content.next_step.network_target ?? undefined,
            networkPorts: value.content.next_step.network_ports ?? [],
          } : undefined,
        }
      : undefined,
    observationId: value.observation_id ?? undefined,
    providerRequestId: value.provider_request_id ?? undefined,
    errorDetail: value.error_detail ?? undefined,
    metadata: value.metadata ?? {},
    revision: value.revision,
  };
}

function wireDraftContent(content: GeneratedDraftContent): JsonObject {
  return {
    title: content.title,
    summary: content.summary,
    observations: content.observations,
    potential_findings: content.potentialFindings.map((item) => ({
      title: item.title,
      rationale: item.rationale,
    })),
    evidence_ids: content.evidenceIds,
    next_step: content.nextStep ? {
      title: content.nextStep.title, rationale: content.nextStep.rationale,
      command: content.nextStep.command, language: content.nextStep.language,
      network_target: content.nextStep.networkTarget, network_ports: content.nextStep.networkPorts,
    } : null,
  };
}

function mapEvidence(value: WireEvidence): EvidenceSummary {
  const metadata = value.metadata ?? {};
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    evidenceType: value.evidence_type,
    title: value.title,
    description: value.description ?? "",
    artifactId: value.artifact_id ?? undefined,
    findingId: value.finding_id ?? undefined,
    executionId: value.execution_id ?? undefined,
    assetIds: value.asset_ids ?? [],
    sha256: value.sha256 ?? undefined,
    capturedAt: value.captured_at,
    capturedBy: value.captured_by ?? undefined,
    sourceVersion: value.source_version ?? undefined,
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    metadata: {
      ...metadata,
      filename: stringField(metadata.filename),
      mediaType: stringField(metadata.media_type),
      size: typeof metadata.size === "number" ? metadata.size : undefined,
      source: stringField(metadata.source),
    },
  };
}

function mapOperatorProfile(value: WireOperatorProfile): OperatorProfile {
  return {
    id: value.id,
    displayName: value.display_name,
    email: value.email ?? undefined,
    role: value.role ?? undefined,
    active: value.active,
    activatedAt: value.activated_at ?? undefined,
    metadata: value.metadata ?? {},
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapProvider(value: WireProvider): ProviderHealth {
  const capabilities = Object.entries(value.capabilities ?? {})
    .filter(([, supported]) => supported)
    .map(([name]) => name.replaceAll("_", " "));
  const isGateway = ["gateway", "openrouter", "orcarouter", "litellm"].some((name) =>
    value.provider_type.toLowerCase().includes(name),
  );
  const metadata = value.metadata ?? {};
  const defaultModel = stringField(metadata.default_model);
  const effectiveDefaultModel = defaultModel ?? value.model_allowlist?.[0];
  const state: ProviderHealth["state"] =
    value.enabled === false ? "offline" : "unchecked";
  return {
    id: value.id,
    revision: value.revision,
    name: value.name,
    providerType: value.provider_type,
    kind: value.is_local ? "local" : isGateway ? "gateway" : "commercial",
    local: value.is_local === true,
    state,
    enabled: value.enabled !== false,
    hold: mapRuntimeHold(value.hold),
    endpoint: value.endpoint ?? undefined,
    // A stored profile carries no runtime catalog, so the allowed models stand in
    // until a health check discovers the real list. Folding one of these records
    // into a checked provider goes through providerWithDiscoveredModels, which
    // keeps that discovery instead of emptying the operator's model picker.
    models: value.model_allowlist ?? [],
    availableModels: value.model_allowlist ?? [],
    modelAllowlist: value.model_allowlist ?? [],
    defaultModel,
    effectiveDefaultModel,
    credentialEnv: value.secret_ref?.startsWith("env:")
      ? value.secret_ref.slice(4)
      : undefined,
    credentialRef: value.secret_ref ?? undefined,
    openrouterManagementSecretRef:
      value.openrouter_management_secret_ref ?? undefined,
    permitsSensitiveData: value.privacy?.permits_sensitive_data === true,
    autoShareToolResults: value.privacy?.auto_share_tool_results === true,
    retention: value.privacy?.retention ?? undefined,
    residency: value.privacy?.residency ?? [],
    options: objectOptions(metadata.options),
    metadata,
    modelCount: value.model_allowlist?.length ?? 0,
    privacy: value.privacy?.local_only
      ? "local_only"
      : value.privacy?.residency?.length
        ? "regional"
        : "cloud",
    capabilities,
    capabilityVerifications: Object.fromEntries(
      Object.entries(value.capability_verifications ?? {}).map(
        ([model, result]) => [
          model,
          {
            model: result.model,
            status: result.status,
            checkedAt: result.checked_at,
            contractVersion: result.contract_version,
            failureDetail: result.failure_detail ?? undefined,
          },
        ],
      ),
    ),
    message:
      value.enabled === false
        ? "Provider profile is disabled."
        : "Profile loaded; run a health check to discover available models.",
  };
}

function mapModelDescriptor(model: WireModelDescriptor): ModelDescriptor {
  return {
    id: model.id,
    name: model.name,
    description: model.description ?? null,
    canonicalSlug: model.canonical_slug ?? null,
    contextWindow: model.context_window ?? null,
    maxOutputTokens: model.max_output_tokens ?? null,
    inputModalities: model.input_modalities ?? [],
    outputModalities: model.output_modalities ?? [],
    supportedParameters: model.supported_parameters ?? [],
    pricing: model.pricing ?? {},
    ...(model.expiration_date ? { expirationDate: model.expiration_date } : {}),
  };
}

function mapProviderRuntimeHealth(
  value: WireProviderRuntimeHealth,
): ProviderRuntimeHealth {
  return {
    providerId: value.provider_id,
    healthy: value.healthy,
    models: value.models ?? [],
    ...(value.model_descriptors ? { modelDescriptors: value.model_descriptors.map(mapModelDescriptor) } : {}),
    unlistedModels: value.unlisted_models ?? [],
    ...(value.unlisted_model_descriptors ? { unlistedModelDescriptors: value.unlisted_model_descriptors.map(mapModelDescriptor) } : {}),
    detail: value.detail ?? undefined,
    ...(value.credential_verified != null ? { credentialVerified: value.credential_verified } : {}),
    ...(value.catalog_source ? { catalogSource: value.catalog_source } : {}),
    ...(value.key_expires_at ? { keyExpiresAt: value.key_expires_at } : {}),
    ...(value.key_limit_remaining != null ? { keyLimitRemaining: value.key_limit_remaining } : {}),
    ...(value.provider_revision != null ? { providerRevision: value.provider_revision } : {}),
  };
}

function mapOpenRouterCreditSnapshot(
  value: WireOpenRouterCreditSnapshot,
): OpenRouterCreditSnapshot {
  return {
    providerId: value.provider_id,
    status: value.status,
    checkedAt: value.checked_at,
    observedAt: value.observed_at ?? undefined,
    totalCreditsUsd: value.total_credits_usd ?? undefined,
    totalUsageUsd: value.total_usage_usd ?? undefined,
    remainingUsd: value.remaining_usd ?? undefined,
    reasonCode: value.reason_code ?? undefined,
  };
}

function mapProviderCatalog(
  value: WireProviderCatalogEntry,
): ProviderCatalogEntry {
  return {
    flavor: value.flavor,
    adapter: value.adapter,
    displayName: value.display_name,
    local: value.local,
    defaultBaseUrl: value.default_base_url ?? undefined,
    suggestedKeyEnv: value.suggested_key_env ?? undefined,
    supportTier: value.support_tier,
    notes: value.notes ?? undefined,
  };
}

function mapLocalProviderDetection(
  value: WireLocalProviderDetection,
): LocalProviderDetection {
  return {
    flavor: value.flavor,
    displayName: value.display_name,
    endpoint: value.endpoint,
    models: value.models ?? [],
  };
}

function mapKnowledgeSource(value: WireKnowledgeSource): KnowledgeSource {
  const metadata = value.metadata ?? {};
  return {
    id: value.id,
    engagementId: value.engagement_id,
    name: value.name,
    sourceType: value.source_type,
    artifactId: value.artifact_id ?? undefined,
    status: value.status,
    citation: value.citation ?? undefined,
    documentCount: numberField(value.document_count),
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    metadata: {
      ...metadata,
      filename: stringField(metadata.filename),
      mediaType: stringField(metadata.media_type),
      size: typeof metadata.size === "number" ? metadata.size : undefined,
      sha256: stringField(metadata.sha256),
      chunkCount:
        typeof metadata.chunk_count === "number"
          ? metadata.chunk_count
          : undefined,
      indexedAt: stringField(metadata.indexed_at),
      origin: stringField(metadata.origin),
      sourceUrl: stringField(metadata.source_url),
      fetchedAt: stringField(metadata.fetched_at),
    },
  };
}

function mapLibraryItem(value: WireLibraryItem): LibraryItem {
  const metadata = value.metadata ?? {};
  return {
    id: value.id,
    revision: value.revision,
    name: value.name,
    sourceType: value.source_type,
    artifactId: value.artifact_id ?? undefined,
    status: value.status,
    citation: value.citation ?? undefined,
    documentCount: numberField(value.document_count),
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    metadata: {
      ...metadata,
      filename: stringField(metadata.filename),
      mediaType: stringField(metadata.media_type),
      size: typeof metadata.size === "number" ? metadata.size : undefined,
      sha256: stringField(metadata.sha256),
      chunkCount:
        typeof metadata.chunk_count === "number"
          ? metadata.chunk_count
          : undefined,
      indexedAt: stringField(metadata.indexed_at),
      scope: stringField(metadata.scope),
    },
  };
}

function mapChatCitation(value: WireChatCitation): ChatCitation {
  return {
    sourceId: value.source_id,
    name: value.name,
    citation: value.citation ?? undefined,
    artifactId: value.artifact_id ?? undefined,
    chunkId: value.chunk_id,
    page: value.page ?? undefined,
    excerpt: value.excerpt,
  };
}

function mapChatCompletion(value: WireChatCompletion): ChatCompletionResponse {
  const inputTokens = numberField(value.usage?.input_tokens);
  const outputTokens = numberField(value.usage?.output_tokens);
  const contextInputTokens = numberField(value.context_usage?.input_tokens);
  const contextOutputTokens = numberField(value.context_usage?.output_tokens);
  return {
    turnId: value.turn_id ?? undefined,
    sessionId: value.session_id ?? undefined,
    backend: value.backend ?? "provider",
    providerId: value.provider_id ?? undefined,
    harnessProfileId: value.harness_profile_id ?? undefined,
    harnessSessionId: value.harness_session_id ?? undefined,
    harnessTurnId: value.harness_turn_id ?? undefined,
    model: value.model,
    message: {
      id: value.message.id ?? undefined,
      role: value.message.role,
      content: value.message.content,
      reasoning: value.message.reasoning || undefined,
    },
    usage: {
      inputTokens,
      outputTokens,
      totalTokens:
        typeof value.usage?.total_tokens === "number"
          ? value.usage.total_tokens
          : inputTokens + outputTokens,
      ...(typeof value.usage?.reasoning_tokens === "number" && value.usage.reasoning_tokens > 0 ? { reasoningTokens: value.usage.reasoning_tokens } : {}),
    },
    contextUsage: value.context_usage
      ? {
          inputTokens: contextInputTokens,
          outputTokens: contextOutputTokens,
          totalTokens:
            typeof value.context_usage.total_tokens === "number"
              ? value.context_usage.total_tokens
              : contextInputTokens + contextOutputTokens,
        }
      : undefined,
    elapsedMs: value.elapsed_ms ?? undefined,
    approvalWaitMs: value.approval_wait_ms ?? undefined,
    finishReason: value.finish_reason ?? undefined,
    providerRequestId: value.provider_request_id ?? undefined,
    citations: (value.citations ?? []).map(mapChatCitation),
    toolSuggestions: mapToolSuggestions(value.tool_suggestions),
    progressPrefixUtf16Length: value.progress_prefix_utf16_length ?? undefined,
    workSteps: Array.isArray(value.work_steps) ? value.work_steps : undefined,
  };
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

export function mapToolSuggestions(value: unknown): import("./types").ToolSuggestionSummary | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const row = value as JsonObject;
  const status = row.status === "suggested" || row.status === "no_tool_needed" || row.status === "unavailable" ? row.status : undefined;
  if (!status) return undefined;
  return {
    status,
    preloaded: stringList(row.preloaded),
    suggested: stringList(row.suggested),
    used: stringList(row.used),
    loadedByModel: stringList(row.loaded_by_model),
    unloadedCount: numberField(row.unloaded_count),
    onDemandCount: numberField(row.on_demand_count),
    model: stringField(row.model),
    latencyMs: typeof row.latency_ms === "number" ? row.latency_ms : undefined,
    error: stringField(row.error),
  };
}

export function mapVaultState(value: unknown): import("./types").VaultState {
  return value === "available" || value === "locked" ? value : "unavailable";
}

function mapWebSearchRuntime(value: Record<string, unknown>): import("./types").WebSearchRuntime {
  const test = value.last_test && typeof value.last_test === "object" ? value.last_test as Record<string, unknown> : undefined;
  const states = ["absent", "stopped", "starting", "ready", "failed"];
  const engines = Array.isArray(value.engines) ? value.engines.filter((item): item is string => typeof item === "string") : [];
  return {
    runtimeAvailable: value.runtime_available === true,
    runtimeDetail: typeof value.runtime_detail === "string" ? value.runtime_detail : "",
    containerState: (typeof value.container_state === "string" && states.includes(value.container_state)
      ? value.container_state
      : "absent") as import("./types").WebSearchRuntimeState,
    imageDigest: stringField(value.image_digest),
    port: typeof value.port === "number" ? value.port : undefined,
    engines: engines as import("./types").WebSearchEngine[],
    lastDetail: stringField(value.last_detail),
    projectsUsing: numberField(value.projects_using),
    lastTest: test && typeof test.tested_at === "string"
      ? {
          testedAt: test.tested_at,
          ok: test.ok === true,
          latencyMs: typeof test.latency_ms === "number" ? test.latency_ms : undefined,
          enginesAnswered: Array.isArray(test.engines_answered)
            ? test.engines_answered.filter((item): item is string => typeof item === "string")
            : [],
          error: stringField(test.error),
        }
      : undefined,
  };
}

function mapSavedCredential(value: Record<string, unknown>): import("./types").SavedCredential {
  return {
    name: String(value.name),
    description: typeof value.description === "string" ? value.description : "",
    placeholder: String(value.placeholder),
    available: value.available === true,
    revision: Number(value.revision),
    updatedAt: String(value.updated_at),
  };
}

function mapTypeSafeIntegration(value: Record<string, unknown>): import("./types").TypeSafeIntegration {
  const test = value.last_test && typeof value.last_test === "object" ? value.last_test as Record<string, unknown> : undefined;
  const source = value.source === "vault" || value.source === "session" || value.source === "environment" ? value.source : undefined;
  return {
    source,
    available: value.available === true,
    vaultAvailable: value.vault_available === true,
    vaultState: mapVaultState(value.vault_state),
    projectsUsing: numberField(value.projects_using),
    lastTest: test && typeof test.tested_at === "string"
      ? {
          testedAt: test.tested_at,
          ok: test.ok === true,
          latencyMs: typeof test.latency_ms === "number" ? test.latency_ms : undefined,
          model: stringField(test.model),
          error: stringField(test.error),
        }
      : undefined,
  };
}

function mapContextSource(
  value: WireContextSourceReference,
): ContextSourceReference {
  return {
    sourceKind: value.source_kind,
    sourceId: value.source_id,
    sequence: value.sequence ?? undefined,
  };
}

function mapContextMemory(value: WireContextMemory): ContextMemory {
  const items = (values?: WireContextMemoryItem[]) =>
    (values ?? []).map((item) => ({
      text: item.text,
      sources: (item.sources ?? []).map(mapContextSource),
    }));
  return {
    objective: value.objective ?? undefined,
    summary: value.summary,
    userRequests: items(value.user_requests),
    currentState: items(value.current_state),
    confirmedFacts: items(value.confirmed_facts),
    decisions: items(value.decisions),
    constraints: items(value.constraints),
    attempts: items(value.attempts),
    corrections: items(value.corrections),
    references: items(value.references),
    openQuestions: items(value.open_questions),
    evidenceIds: value.evidence_ids ?? [],
    artifactIds: value.artifact_ids ?? [],
  };
}

// Unknown or missing values read as undefined so an older Core, or a newer one
// with a quality this client does not know, still renders its snapshot.
function contextQuality(value: unknown): ContextSnapshotQuality | undefined {
  return value === "complete" || value === "salvaged" || value === "degraded" ? value : undefined;
}

// An older Core omits it and a newer one may add values; neither is guessed at.
function contextWindowLimit(value: unknown): ContextWindowLimit | undefined {
  return value === "model" || value === "configured" || value === "route" || value === "fallback" ? value : undefined;
}

function mapContextWorkingNotes(
  value: WireContextWorkingNotes | null | undefined,
): ContextWorkingNotes | undefined {
  if (!value || typeof value.content !== "string" || !value.content.trim()) return undefined;
  return {
    content: value.content,
    revision: numberField(value.revision),
    updatedAt: value.updated_at ?? "",
    turnId: value.turn_id ?? undefined,
  };
}

function mapContextSnapshot(value: WireContextSnapshot): ContextSnapshot {
  const inputTokens = numberField(value.usage?.input_tokens);
  const outputTokens = numberField(value.usage?.output_tokens);
  return {
    id: value.id,
    ownerType: value.owner_type,
    ownerId: value.owner_id,
    version: value.version,
    status: value.status,
    compactedThrough: value.compacted_through,
    memory: value.memory ? mapContextMemory(value.memory) : undefined,
    sourceReferences: (value.source_references ?? []).map(mapContextSource),
    providerId: value.provider_profile_id,
    model: value.model,
    promptVersion: value.prompt_version,
    usage: {
      inputTokens,
      outputTokens,
      totalTokens:
        typeof value.usage?.total_tokens === "number"
          ? value.usage.total_tokens
          : inputTokens + outputTokens,
      ...(typeof value.usage?.reasoning_tokens === "number" && value.usage.reasoning_tokens > 0 ? { reasoningTokens: value.usage.reasoning_tokens } : {}),
    },
    costUsd: numberField(value.cost_usd),
    error: value.error ?? undefined,
    quality: contextQuality(value.quality) ?? "complete",
    droppedItems: numberField(value.dropped_items),
    createdAt: value.created_at,
  };
}

function mapContextStatus(value: WireContextStatus): ContextStatus {
  const compactionInputTokens = numberField(
    value.compaction_usage?.input_tokens,
  );
  const compactionOutputTokens = numberField(
    value.compaction_usage?.output_tokens,
  );
  return {
    ownerType: value.owner_type,
    ownerId: value.owner_id,
    status: value.status,
    contextWindow: value.context_window,
    maxOutputTokens: value.max_output_tokens,
    targetInputTokens: value.target_input_tokens,
    compactedInputTarget: value.compacted_input_target ?? undefined,
    capacitySource: value.capacity_source ?? undefined,
    capacityEstimated: value.capacity_estimated === true,
    metadataRevision: value.metadata_revision ?? undefined,
    routeLimitsRequired: value.route_limits_required === true,
    routeLimitsVerified: value.route_limits_verified === true,
    eligibleRouteCount: value.eligible_route_count ?? undefined,
    routeContextWindow: value.route_context_window ?? undefined,
    routeInputLimit: value.route_input_limit ?? undefined,
    bindingLimit: value.binding_limit === "ceiling" ? "ceiling" : contextWindowLimit(value.binding_limit),
    windowLimit: contextWindowLimit(value.window_limit),
    inputCapacity: typeof value.input_capacity === "number" && value.input_capacity > 0 ? value.input_capacity : undefined,
    inputLimitBinds: value.input_limit_binds === true,
    estimatedInputTokens: numberField(value.estimated_input_tokens),
    estimateCalibration: typeof value.estimate_calibration === "number" && Number.isFinite(value.estimate_calibration)
      ? value.estimate_calibration
      : undefined,
    lastProviderRequest: value.last_provider_request ? {
      instructions: numberField(value.last_provider_request.instructions),
      conversation: numberField(value.last_provider_request.conversation),
      toolSchemas: numberField(value.last_provider_request.tool_schemas),
      toolResults: numberField(value.last_provider_request.tool_results),
      other: numberField(value.last_provider_request.other),
      estimatedTotal: numberField(value.last_provider_request.estimated_total),
      reportedInputTokens: value.last_provider_request.reported_input_tokens ?? undefined,
      reportedCachedInputTokens: value.last_provider_request.reported_cached_input_tokens ?? undefined,
      attempt: numberField(value.last_provider_request.attempt),
    } : undefined,
    compactedThrough: numberField(value.compacted_through),
    sourceReferences: (value.source_references ?? []).map(mapContextSource),
    compactionUsage: {
      inputTokens: compactionInputTokens,
      outputTokens: compactionOutputTokens,
      totalTokens:
        typeof value.compaction_usage?.total_tokens === "number"
          ? value.compaction_usage.total_tokens
          : compactionInputTokens + compactionOutputTokens,
    },
    compactionCostUsd: numberField(value.compaction_cost_usd),
    snapshot: value.snapshot ? mapContextSnapshot(value.snapshot) : undefined,
    quality: contextQuality(value.quality) ?? (value.snapshot ? contextQuality(value.snapshot.quality) : undefined),
    workingNotes: mapContextWorkingNotes(value.working_notes),
  };
}

function mapExecutionLimits(value: WireExecutionLimits) {
  return {
    cpuCount: value.cpu_count,
    memoryMb: value.memory_mb,
    pids: value.pids,
    timeoutSeconds: value.timeout_seconds,
    outputBytesPerStream: value.output_bytes_per_stream,
  };
}

function mapExecutionRuntime(value: WireExecutionRuntime) {
  return {
    language: value.language,
    interpreter: value.interpreter,
    arguments: value.arguments ?? [],
    runtimeDigest: value.runtime_digest,
    image: value.image,
    runnerProfileId: value.runner_profile_id,
    runnerProfileRevision: value.runner_profile_revision,
    runnerRuntime: value.runner_runtime,
    runnerIsolation: value.runner_isolation,
    runnerExecutable: value.runner_executable,
    runnerPlatform: value.runner_platform,
    runnerContext: value.runner_context ?? undefined,
    runnerSocket: value.runner_socket ?? undefined,
  };
}

function mapExecutionNetwork(value: WireExecutionNetwork) {
  return {
    mode: value.mode,
    target: value.target ?? undefined,
    ports: value.ports ?? [],
    resolvedAddresses: value.resolved_addresses ?? [],
    scopePolicyId: value.scope_policy_id ?? undefined,
    scopePolicyRevision: value.scope_policy_revision ?? undefined,
  };
}

function mapExecutionOrigin(value: WireExecutionOrigin) {
  return {
    kind: value.kind,
    messageId: value.message_id ?? undefined,
    blockOrdinal: value.block_ordinal ?? undefined,
    blockSha256: value.block_sha256 ?? undefined,
    selectionStartByte: value.selection_start_byte ?? undefined,
    selectionEndByte: value.selection_end_byte ?? undefined,
    executionId: value.execution_id ?? undefined,
    sourceKind: value.source_kind ?? undefined,
    sourceId: value.source_id ?? undefined,
    sourceLabel: value.source_label ?? undefined,
    sourceSha256: value.source_sha256 ?? undefined,
  };
}

function mapOperatorExecution(value: WireOperatorExecution): OperatorExecution {
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    operatorId: value.operator_id,
    origin: mapExecutionOrigin(value.origin),
    language: value.language,
    sourceSha256: value.source_sha256,
    sourceArtifactId: value.source_artifact_id,
    sourcePreview: value.source_preview ?? "",
    runtime: mapExecutionRuntime(value.runtime),
    network: mapExecutionNetwork(value.network),
    limits: mapExecutionLimits(value.limits),
    workspace: value.workspace,
    policyDecision: value.policy_decision,
    status: value.status,
    errorCode: value.error_code ?? undefined,
    errorDetail: value.error_detail ?? undefined,
    queuedAt: value.queued_at,
    startedAt: value.started_at ?? undefined,
    completedAt: value.completed_at ?? undefined,
    exitCode: value.exit_code ?? undefined,
    outputTruncated: value.output_truncated === true,
    evidenceId: value.evidence_id ?? undefined,
    workspaceChanges: (value.workspace_changes ?? []).map((change) => ({
      path: change.path,
      change: change.change,
      size: change.size ?? undefined,
    })),
  };
}

function mapExecutionPreflight(
  value: WireExecutionPreflight,
): ExecutionPreflight {
  return {
    allowed: value.allowed,
    errorCode: value.error_code ?? undefined,
    detail: value.detail,
    canonicalLanguage: value.canonical_language ?? undefined,
    sourceSha256: value.source_sha256 ?? undefined,
    runtime: value.runtime ? mapExecutionRuntime(value.runtime) : undefined,
    network: value.network ? mapExecutionNetwork(value.network) : undefined,
    limits: mapExecutionLimits(value.limits),
    workspace: value.workspace,
    policyRule: value.policy_rule ?? undefined,
    previewFingerprint: value.preview_fingerprint ?? undefined,
    previewToken: value.preview_token ?? undefined,
    expiresAt: value.expires_at ?? undefined,
  };
}

function terminalBody(value: ContainerTerminalRequest): JsonObject {
  return {
    engagement_id: value.engagementId,
    columns: value.columns,
    rows: value.rows,
    published_ports: value.publishedPorts ?? [],
  };
}

function mapContainerTerminalRuntime(value: WireContainerTerminalRuntime) {
  return {
    sourceImage: value.source_image,
    baseImage: value.base_image,
    baseImageDigest: value.base_image_digest,
    image: value.image,
    imageDigest: value.image_digest,
    installedPackages: value.installed_packages,
    interpreter: value.interpreter,
    arguments: value.arguments,
    runnerProfileId: value.runner_profile_id,
    runnerProfileRevision: value.runner_profile_revision,
    runnerRuntime: value.runner_runtime,
    runnerIsolation: value.runner_isolation,
    runnerExecutable: value.runner_executable,
    runnerPlatform: value.runner_platform,
    runnerContext: value.runner_context ?? undefined,
  };
}

function mapContainerTerminalNetwork(value: WireContainerTerminalNetwork) {
  return {
    mode: value.mode,
    runtimeNetwork: value.runtime_network,
    vpnProfileId: value.vpn_profile_id ?? undefined,
    vpnProfileRevision: value.vpn_profile_revision ?? undefined,
    vpnProfileName: value.vpn_profile_name ?? undefined,
    publishedPorts: value.published_ports,
  };
}

function mapContainerTerminalSecurity(value: WireContainerTerminalSecurity) {
  return {
    containerUser: value.container_user,
    rootFilesystem: value.root_filesystem,
    linuxCapabilities: value.linux_capabilities,
    noNewPrivileges: value.no_new_privileges,
    hostNetwork: value.host_network,
    runtimeSocket: value.runtime_socket,
    hostShell: value.host_shell,
  };
}

function mapContainerTerminalPreflight(
  value: WireContainerTerminalPreflight,
): ContainerTerminalPreflight {
  return {
    allowed: value.allowed,
    errorCode: value.error_code ?? undefined,
    detail: value.detail,
    runtime: value.runtime
      ? mapContainerTerminalRuntime(value.runtime)
      : undefined,
    network: mapContainerTerminalNetwork(value.network),
    security: mapContainerTerminalSecurity(value.security),
    limits: mapExecutionLimits(value.limits),
    workspace: value.workspace,
    policyRule: value.policy_rule ?? undefined,
    previewFingerprint: value.preview_fingerprint ?? undefined,
    previewToken: value.preview_token ?? undefined,
    expiresAt: value.expires_at ?? undefined,
    idleTimeoutSeconds: value.idle_timeout_seconds,
    freshContainer: value.fresh_container,
  };
}

function mapContainerTerminalSession(
  value: WireContainerTerminalSession,
): ContainerTerminalSession {
  return {
    sessionId: value.session_id,
    createdAt: value.created_at,
    websocketTicket: value.websocket_ticket,
    ticketExpiresAt: value.ticket_expires_at,
    websocketPath: value.websocket_path,
    reconnectGraceSeconds: value.reconnect_grace_seconds,
    replayMaxBytes: value.replay_max_bytes,
    lastSequence: value.last_sequence,
  };
}

function executionBody(value: ExecutionRequest): JsonObject {
  return {
    engagement_id: value.engagementId,
    language: value.language,
    source: value.source,
    origin: {
      kind: value.origin.kind,
      message_id: value.origin.messageId,
      block_ordinal: value.origin.blockOrdinal,
      block_sha256: value.origin.blockSha256,
      selection_start_byte: value.origin.selectionStartByte,
      selection_end_byte: value.origin.selectionEndByte,
      execution_id: value.origin.executionId,
      source_kind: value.origin.sourceKind,
      source_id: value.origin.sourceId,
      source_label: value.origin.sourceLabel,
      source_sha256: value.origin.sourceSha256,
    },
    network: {
      mode: value.network.mode,
      target: value.network.target,
      ports: value.network.ports,
    },
  };
}

function mapWorkspaceListing(value: WireWorkspaceListing): WorkspaceListing {
  return {
    engagementId: value.engagement_id,
    path: value.path,
    entries: value.entries.map((entry) => ({
      path: entry.path,
      name: entry.name,
      kind: entry.kind,
      size: entry.size,
      modifiedAt: entry.modified_at,
    })),
    offset: value.offset,
    nextOffset: value.next_offset ?? undefined,
    total: value.total,
  };
}

function mapWorkspaceSearchResult(value: WireWorkspaceSearchResult): WorkspaceSearchResult {
  return {
    engagementId: value.engagement_id,
    query: value.query,
    mode: value.mode,
    matches: value.matches.map((match) => ({
      path: match.path,
      kind: match.kind,
      line: match.line ?? undefined,
      column: match.column ?? undefined,
      preview: match.preview,
    })),
    scannedFiles: value.scanned_files,
    unsearchedCount: value.unsearched_count,
    unsearchedFiles: value.unsearched_files,
    truncated: value.truncated,
  };
}

function mapSourceControlStatus(value: WireSourceControlStatus): SourceControlStatus {
  return {
    engagementId: value.engagement_id,
    state: value.state,
    branch: value.branch ?? undefined,
    head: value.head ?? undefined,
    files: value.files.map((file) => ({
      path: file.path,
      indexStatus: file.index_status,
      worktreeStatus: file.worktree_status,
      originalPath: file.original_path ?? undefined,
    })),
    truncated: value.truncated,
    detail: value.detail,
  };
}

function mapSourceControlDiff(value: WireSourceControlDiff): SourceControlDiff {
  return {
    engagementId: value.engagement_id,
    path: value.path,
    staged: value.staged,
    text: value.text,
    truncated: value.truncated,
    head: value.head ?? undefined,
  };
}

function mapWorkspacePreview(value: WireWorkspacePreview): WorkspacePreview {
  return {
    engagementId: value.engagement_id,
    path: value.path,
    text: value.text,
    bytesReturned: value.bytes_returned,
    truncated: value.truncated,
    previewSha256: value.preview_sha256,
    firstLine: value.first_line ?? 1,
    startsInsideLine: value.starts_inside_line ?? false,
    matchOffset: value.match_offset ?? undefined,
  };
}

export function chatRequestBody(
  body: ChatCompletionRequest,
  stream: boolean,
): JsonObject {
  return {
    backend: body.backend ?? "provider",
    ...(body.controlAssistant ? { control_assistant: true } : {}),
    provider_id: body.providerId,
    harness_profile_id: body.harnessProfileId,
    harness_session_id: body.harnessSessionId,
    mcp_server_ids: body.mcpServerIds ?? [],
    ...(body.backend !== "harness" && body.mcpContextMode
      ? { mcp_context_mode: body.mcpContextMode } : {}),
    // Omit optional newer fields when unused so a desktop app stays compatible
    // with a slightly older remote Core, whose request models forbid extras.
    ...(body.hookIds?.length ? { hook_ids: body.hookIds } : {}),
    ...(body.reasoningEffort ? { reasoning_effort: body.reasoningEffort } : {}),
    ...(body.allowSubagents ? { allow_subagents: true } : {}),
    ...(body.allowSubagents && body.subagentReasoningEffort ? { subagent_reasoning_effort: body.subagentReasoningEffort } : {}),
    ...(body.allowAgentMessaging !== undefined ? { allow_agent_messaging: body.allowAgentMessaging } : {}),
    ...(body.allowSubagents && body.subagentProviderId && body.subagentModel
      ? { subagent_provider_id: body.subagentProviderId, subagent_model: body.subagentModel }
      : {}),
    ...(body.allowSubagents && body.subagentHarnessId && body.subagentModel
      ? { subagent_harness_profile_id: body.subagentHarnessId, subagent_model: body.subagentModel }
      : {}),
    ...(body.allowSubagents && body.maxActiveSubagents ? { max_active_subagents: body.maxActiveSubagents } : {}),
    ...(body.pendingProviderSubagent ? {
      pending_provider_subagent: {
        provider_profile_id: body.pendingProviderSubagent.providerId,
        ...(body.pendingProviderSubagent.harnessId ? { harness_profile_id: body.pendingProviderSubagent.harnessId } : {}),
        model: body.pendingProviderSubagent.model,
        ...(body.pendingProviderSubagent.maxActive ? { max_active: body.pendingProviderSubagent.maxActive } : {}),
        ...(body.pendingProviderSubagent.reasoningEffort ? { reasoning_effort: body.pendingProviderSubagent.reasoningEffort } : {}),
      },
    } : {}),
    ...(body.sshEnvironmentIds !== undefined ? { ssh_environment_ids: body.sshEnvironmentIds } : {}),
    engagement_id: body.engagementId,
    session_id: body.sessionId,
    goal_id: body.goalId,
    model: body.model || undefined,
    messages: body.messages.map((message) => ({
      id: message.id,
      role: message.role,
      content: message.content,
      content_blocks: (message.contentBlocks ?? []).map((block) => ({
        type: block.type,
        text: block.text,
        language: block.language,
        artifact_id: block.artifactId,
        media_type: block.mediaType,
        alt: block.alt,
        activity_id: block.activityId,
        metadata: block.metadata ?? {},
      })),
    })),
    context_attachments: (body.contextAttachments ?? []).map((item) => ({
      source_kind: item.sourceKind,
      source_id: item.sourceId,
      source_label: item.sourceLabel,
      text: item.text,
      sha256: item.sha256,
      truncated: item.truncated,
    })),
    max_output_tokens: body.maxOutputTokens,
    temperature: body.temperature,
    include_knowledge: body.includeKnowledge ?? true,
    allow_cloud_knowledge: body.allowCloudKnowledge ?? false,
    tools_enabled: body.toolsEnabled ?? false,
    ...(body.planningEnabled !== undefined ? { planning_enabled: body.planningEnabled } : {}),
    max_artifact_queries: body.maxArtifactQueries ?? null,
    allow_cloud_tool_results: body.allowCloudToolResults ?? false,
    harness_mode: body.harnessMode,
    harness_reasoning_effort: body.harnessReasoningEffort,
    harness_service_tier: body.harnessServiceTier,
    harness_cyber_access_program: body.harnessCyberAccessProgram,
    harness_skill: body.harnessSkill
      ? { name: body.harnessSkill.name, path: body.harnessSkill.path }
      : undefined,
    runtime_switch_confirmation: body.runtimeSwitchConfirmation,
    skill: body.skill
      ? { name: body.skill.name, path: body.skill.path }
      : undefined,
    stream,
  };
}

function mapPendingRuntimeSwitch(value: unknown): import("./types").PendingRuntimeSwitch | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const pending = value as JsonObject;
  const binding = pending.binding && typeof pending.binding === "object" && !Array.isArray(pending.binding)
    ? pending.binding as JsonObject : undefined;
  if (!binding || (binding.backend !== "provider" && binding.backend !== "harness")
      || (pending.status !== "waiting_for_idle" && pending.status !== "needs_review")
      || typeof pending.id !== "string" || typeof binding.model !== "string") return undefined;
  const profileId = binding.backend === "provider" ? binding.provider_profile_id : binding.harness_profile_id;
  if (typeof profileId !== "string") return undefined;
  const settings = Object.fromEntries((Array.isArray(pending.metadata_changes) ? pending.metadata_changes : []).flatMap(change => {
    if (!change || typeof change !== "object" || !Array.isArray(change.path)
      || change.path.length !== 2 || change.path[0] !== "assistant_config"
      || typeof change.path[1] !== "string" || change.after_present !== true) return [];
    return [[change.path[1].replace(/_([a-z])/g, (_: string, letter: string) => letter.toUpperCase()), change.after]];
  }));
  return {id: pending.id, status: pending.status, backend: binding.backend,
    profileId, model: binding.model, reason: typeof pending.reason === "string" ? pending.reason : undefined,
    ...(Object.keys(settings).length ? {settings} : {})};
}

function mapChatSession(value: WireChatSession): ChatSessionSummary {
  const savedConfig = value.metadata?.assistant_config;
  const assistantConfig = savedConfig && typeof savedConfig === "object" && !Array.isArray(savedConfig)
    ? mapChatAssistantConfig(savedConfig as JsonObject) : undefined;
  return {
    id: value.id,
    engagementId: value.engagement_id,
    title: value.metadata?.control_assistant === true && value.title === "Nebula assistant" ? "Butler" : value.title,
    notebookPath: value.notebook_path ?? undefined,
    initialTitleState: typeof value.metadata?.initial_title_state === "string"
      ? value.metadata.initial_title_state as ChatSessionSummary["initialTitleState"] : undefined,
    messageCount: typeof value.metadata?.message_count === "number" ? value.metadata.message_count : undefined,
    backend: value.backend ?? "provider",
    providerId: value.provider_profile_id ?? undefined,
    harnessProfileId: value.harness_profile_id ?? undefined,
    harnessSessionId: value.harness_session_id ?? undefined,
    parentSessionId: value.parent_session_id ?? undefined,
    isSubagent: typeof value.metadata?.subagent_id === "string" && value.metadata.subagent_id.length > 0,
    isSideChat: value.metadata?.side_chat === true,
    isControlAssistant: value.metadata?.control_assistant === true,
    isButlerThread: value.metadata?.butler_thread === true,
    isButlerInitiated: value.metadata?.butler_initiated === true,
    butlerRecoveryCaseId: typeof value.metadata?.butler_recovery_case_id === "string" && value.metadata.butler_recovery_case_id
      ? value.metadata.butler_recovery_case_id : undefined,
    butlerCaseStatus: parseButlerCaseStatus(value.metadata?.butler_case_status),
    workStage: parseChatWorkStage(value.metadata?.work_stage),
    assistantConfig,
    pendingRuntimeSwitch: mapPendingRuntimeSwitch(value.metadata?.pending_runtime_switch),
    planningEnabled: assistantConfig?.planningEnabled ?? value.metadata?.planning_enabled === true,
    inheritedMessageCount: typeof value.metadata?.inherited_message_count === "number"
      ? value.metadata.inherited_message_count : undefined,
    forkedFromMessageId: value.forked_from_message_id ?? undefined,
    model: value.model ?? undefined,
    toolsEnabled: value.metadata?.tools_enabled === true,
    mcpServerIds: Array.isArray(value.metadata?.mcp_server_ids) ? value.metadata.mcp_server_ids.map(String) : [],
    mcpContextMode: value.metadata?.mcp_context_mode === "always_loaded" ? "always_loaded" : "on_demand",
    hookIds: Array.isArray(value.metadata?.hook_ids) ? value.metadata.hook_ids.map(String) : [],
    reasoningEffort: REASONING_EFFORTS.includes(value.metadata?.reasoning_effort as ReasoningEffort)
      ? (value.metadata?.reasoning_effort as ReasoningEffort)
      : undefined,
    ...chatSessionSubagents(value.metadata),
    allowAgentMessaging: value.metadata?.allow_agent_messaging === true,
    archivedAt: typeof value.metadata?.archived_at === "string" ? value.metadata.archived_at : undefined,
    pinned: value.metadata?.pinned === true,
    flagColor: ["red", "orange", "yellow", "green", "blue", "purple"].includes(String(value.metadata?.flag_color))
      ? value.metadata?.flag_color as ChatSessionSummary["flagColor"] : undefined,
    priority: value.metadata?.priority === "high" ? "high" : undefined,
    runtimePin: runtimePinOf(value.metadata),
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
  };
}

function mapChatAssistantConfig(value: JsonObject): ChatAssistantConfig | undefined {
  if ((value.backend !== "provider" && value.backend !== "harness") || typeof value.profile_id !== "string" || typeof value.model !== "string") return undefined;
  return {
    backend: value.backend,
    profileId: value.profile_id,
    model: value.model,
    reasoningEffort: value.reasoning_effort as ChatAssistantConfig["reasoningEffort"],
    harnessReasoningEffort: typeof value.harness_reasoning_effort === "string" ? value.harness_reasoning_effort : undefined,
    harnessServiceTier: typeof value.harness_service_tier === "string" ? value.harness_service_tier : undefined,
    harnessMode: typeof value.harness_mode === "string" ? value.harness_mode : undefined,
    harnessCyberAccessProgram: value.harness_cyber_access_program as ChatAssistantConfig["harnessCyberAccessProgram"],
    mcpServerIds: Array.isArray(value.mcp_server_ids) ? value.mcp_server_ids.map(String) : [],
    excludedMcpServerIds: Array.isArray(value.excluded_mcp_server_ids) ? value.excluded_mcp_server_ids.map(String) : [],
    mcpContextMode: value.mcp_context_mode === "always_loaded" ? "always_loaded" : "on_demand",
    hookIds: Array.isArray(value.hook_ids) ? value.hook_ids.map(String) : [],
    includeKnowledge: value.include_knowledge !== false,
    allowCloudKnowledge: value.allow_cloud_knowledge === true,
    toolsEnabled: value.tools_enabled === true,
    planningEnabled: value.planning_enabled === true,
    allowSubagents: value.allow_subagents === true,
    allowAgentMessaging: value.allow_agent_messaging === true,
    maxActiveSubagents: typeof value.max_active_subagents === "number" ? value.max_active_subagents : undefined,
    subagentProviderId: typeof value.subagent_provider_id === "string" ? value.subagent_provider_id : undefined,
    subagentHarnessProfileId: typeof value.subagent_harness_profile_id === "string" ? value.subagent_harness_profile_id : undefined,
    subagentModel: typeof value.subagent_model === "string" ? value.subagent_model : undefined,
    subagentReasoningEffort: value.subagent_reasoning_effort as ChatAssistantConfig["subagentReasoningEffort"],
  };
}

function mapGoalNoteResult(value: Record<string, any>): GoalNoteResult {
  const delivery = value.delivery;
  return {
    goal: mapChatGoal(value.goal ?? {}),
    noteId: String(value.note_id),
    delivery: delivery === "next_step" || delivery === "running_turn" ? delivery : "next_turn",
  };
}

/** An entry kept from an earlier block names another original and is ignored, as in Core. */
function mapOperatorBlockReason(goal: Record<string, any>): OperatorBlockReason | undefined {
  const entry = goal.metadata?.operator_block_reason;
  if (goal.status !== "blocked" || !entry || typeof entry.text !== "string" || !entry.text
    || entry.original !== goal.blocked_reason) return undefined;
  return {
    text: entry.text,
    author: typeof entry.author === "string" ? entry.author : "operator",
    editedAt: typeof entry.edited_at === "string" ? entry.edited_at : undefined,
  };
}

function mapGoalNotes(value: unknown): GoalSupervisorNote[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item: unknown) => {
    if (!item || typeof item !== "object") return [];
    const note = item as Record<string, unknown>;
    return typeof note.id === "string" && typeof note.text === "string"
      ? [{
        id: note.id,
        text: note.text,
        author: typeof note.author === "string" ? note.author : "operator",
        createdAt: typeof note.created_at === "string" ? note.created_at : "",
        standing: note.standing !== false,
        ...(typeof note.edited_by === "string" ? { editedBy: note.edited_by } : {}),
        ...(typeof note.edited_at === "string" ? { editedAt: note.edited_at } : {}),
      }]
      : [];
  });
}

function mapChatGoal(value: Record<string, any>): ChatGoal {
  return {
    id: String(value.id),
    engagementId: String(value.engagement_id),
    sessionId: String(value.session_id),
    objective: String(value.objective),
    completionCriteria: Array.isArray(value.completion_criteria) ? value.completion_criteria.map(String) : [],
    plan: Array.isArray(value.plan) ? value.plan.map(String) : [],
    resumeInstruction: typeof value.resume_instruction === "string" ? value.resume_instruction : undefined,
    currentStep: Number(value.current_step ?? 0),
    activePlanIndex: typeof value.active_plan_index === "number" ? value.active_plan_index : undefined,
    status: value.status as ChatGoal["status"],
    tokenBudget: typeof value.token_budget === "number" ? value.token_budget : undefined,
    timeBudgetSeconds: typeof value.time_budget_seconds === "number" ? value.time_budget_seconds : undefined,
    stepBudget: typeof value.step_budget === "number" ? value.step_budget : undefined,
    childBudget: typeof value.child_budget === "number" ? value.child_budget : undefined,
    elapsedSeconds: Number(value.elapsed_seconds ?? 0),
    // Core banks elapsed time on a transition, so a running goal's active
    // stretch is only readable from when it started.
    activeSince: typeof value.active_since === "string" ? value.active_since : undefined,
    childrenStarted: Number(value.children_started ?? 0),
    usage: {
      inputTokens: Number(value.usage?.input_tokens ?? 0),
      outputTokens: Number(value.usage?.output_tokens ?? 0),
      totalTokens: Number(value.usage?.total_tokens ?? 0),
    },
    usageUnknown: value.metadata?.usage_unknown === true,
    usageEstimated: value.metadata?.usage_estimated === true,
    linkedTurnIds: Array.isArray(value.linked_turn_ids) ? value.linked_turn_ids.map(String) : [],
    blockedReason: typeof value.blocked_reason === "string" ? value.blocked_reason : undefined,
    operatorBlockReason: mapOperatorBlockReason(value),
    completionRequiresReview: value.completion_requires_review === true,
    // Core keeps the proposal only while the goal is blocked awaiting review.
    completionProposal: value.status === "blocked" && value.metadata?.completion_proposal
      && typeof value.metadata.completion_proposal.completion_summary === "string"
      ? {
        summary: value.metadata.completion_proposal.completion_summary,
        evidence: Array.isArray(value.metadata.completion_proposal.completion_evidence)
          ? value.metadata.completion_proposal.completion_evidence : [],
        proposedAt: typeof value.metadata.completion_proposal.proposed_at === "string"
          ? value.metadata.completion_proposal.proposed_at : undefined,
      }
      : undefined,
    completionSummary: typeof value.completion_summary === "string" ? value.completion_summary : undefined,
    completionEvidence: Array.isArray(value.completion_evidence) ? value.completion_evidence : [],
    parentGoalId: typeof value.parent_goal_id === "string" ? value.parent_goal_id : undefined,
    childSessionIds: Array.isArray(value.child_session_ids) ? value.child_session_ids.map(String) : [],
    handoffSourceSessionId: typeof value.metadata?.handoff_source_session_id === "string" ? value.metadata.handoff_source_session_id : undefined,
    handoffTargetSessionId: typeof value.metadata?.handoff_target_session_id === "string" ? value.metadata.handoff_target_session_id : undefined,
    handoffReason: typeof value.metadata?.handoff_reason === "string" ? value.metadata.handoff_reason : undefined,
    heldByProject: typeof value.metadata?.project_hold_id === "string",
    supervisorNotes: mapGoalNotes(value.supervisor_notes),
    archivedSupervisorNotes: mapGoalNotes(value.metadata?.pruned_supervisor_notes),
    executionWaiting: value.execution && typeof value.execution.detail === "string" && ["starting", "held", "closing"].includes(value.execution.reason)
      ? { reason: value.execution.reason, detail: value.execution.detail }
      : undefined,
    skillSnapshots: Array.isArray(value.skill_snapshots) ? value.skill_snapshots.flatMap((item: unknown) => {
      if (!item || typeof item !== "object") return [];
      const snapshot = item as Record<string, unknown>;
      return typeof snapshot.name === "string" && typeof snapshot.path === "string"
        && (snapshot.source === "project" || snapshot.source === "installed")
        && typeof snapshot.sha256 === "string"
        ? [{
          name: snapshot.name,
          path: snapshot.path,
          source: snapshot.source,
          root: typeof snapshot.root === "string" ? snapshot.root : undefined,
          sha256: snapshot.sha256,
        }]
        : [];
    }) : [],
    revision: Number(value.revision),
  };
}

function mapHarnessProfile(value: WireHarnessProfile): HarnessProfile {
  return {
    id: value.id,
    name: value.name,
    kind: value.kind,
    connectionMode: value.connection_mode,
    transport: value.transport,
    executable: value.executable ?? undefined,
    homeDirectory: value.home_directory ?? undefined,
    endpoint: value.endpoint ?? undefined,
    authMode: value.auth_mode,
    secretRef: value.secret_ref ?? undefined,
    defaultModel: value.default_model ?? undefined,
    permissionMode: value.permission_mode === "unrestricted" ? "unrestricted" : "managed",
    toolRouting: value.tool_routing === "nebula" ? "nebula" : "native",
    hold: mapRuntimeHold(value.hold),
    authenticationState: value.capabilities?.authentication_state ?? "unverified",
    sessionState: value.capabilities?.session_state ?? "unverified",
    turnState: value.capabilities?.turn_state ?? "unverified",
    lastSuccessfulTurnAt: value.capabilities?.last_successful_turn_at ?? undefined,
    lastTurnFailureReason: value.capabilities?.last_turn_failure_reason ?? undefined,
    exercisedCapabilities: value.capabilities?.exercised_capabilities ?? [],
    models: value.capabilities?.models ?? [],
    modelOptions: (value.capabilities?.model_options ?? []).map((option) => ({
      model: option.model,
      imageInput: option.image_input === true,
      reasoningEfforts: (option.reasoning_efforts ?? []).map((item) => ({
        id: item.id,
        label: item.label,
        description: item.description ?? "",
      })),
      defaultReasoningEffort: option.default_reasoning_effort ?? undefined,
      serviceTiers: (option.service_tiers ?? []).map((item) => ({
        id: item.id,
        label: item.label,
        description: item.description ?? "",
      })),
      defaultServiceTier: option.default_service_tier ?? undefined,
      cyberAccessPrograms: Array.isArray(option.cyber_access_programs)
        ? option.cyber_access_programs.filter((item): item is "standard" | "daybreakBlue" | "daybreakRed" =>
          item === "standard" || item === "daybreakBlue" || item === "daybreakRed")
        : undefined,
    })),
    enabled: value.enabled,
    localOnly: value.privacy?.local_only === true,
    permitsSensitiveData: value.privacy?.permits_sensitive_data === true,
    autoShareToolResults: value.privacy?.auto_share_tool_results === true,
    nativeCapabilities: {
      workspaceAccess: value.native_capabilities?.workspace_access ?? "none",
      shell: value.native_capabilities?.shell === true,
      webSearch: value.native_capabilities?.web_search === true,
      webFetch: value.native_capabilities?.web_fetch === true,
      browser: value.native_capabilities?.browser === true,
      computerUse: value.native_capabilities?.computer_use === true,
      imageGeneration: value.native_capabilities?.image_generation === true,
      skills: value.native_capabilities?.skills === true,
      subagents: value.native_capabilities?.subagents === true,
    },
    healthy: Boolean(
      value.capabilities?.checked_at && !value.capabilities?.detail
      && value.capabilities?.authentication_state === "verified"
      && value.capabilities?.last_turn_failure_reason !== "quota_exhausted",
    ),
    version:
      value.capabilities?.harness_version ??
      value.capabilities?.protocol_version ??
      undefined,
    detail: value.capabilities?.detail ?? undefined,
    capabilities: {
      mcp: value.capabilities?.mcp !== false,
      activityReplay: value.capabilities?.activity_replay === true,
      reasoningSummaries: value.capabilities?.reasoning_summaries === true,
      plans: value.capabilities?.plans === true,
      planningMode: value.capabilities?.planning_mode === true,
      goalMonitoring: value.capabilities?.goal_monitoring === true,
      skillInvocation: value.capabilities?.skill_invocation === true,
      modes: value.capabilities?.modes ?? [],
      liveCommandOutput: value.capabilities?.live_command_output === true,
      fileDiffs: value.capabilities?.file_diffs === true,
      detailedUsage: value.capabilities?.detailed_usage === true,
      interactions: value.capabilities?.interactions === true,
      hooks: value.capabilities?.hooks === true,
      subagentActivity: value.capabilities?.subagent_activity === true,
      subagentControl: value.capabilities?.subagent_control === true,
      checkpointRewind: value.capabilities?.checkpoint_rewind === true,
      steering: value.capabilities?.steering === true,
      interruption: value.capabilities?.interruption === true,
    },
    revision: value.revision,
  };
}

function mapHarnessInteraction(
  value: WireHarnessInteraction,
): HarnessInteraction {
  return {
    id: value.id,
    harnessTurnId: value.harness_turn_id,
    status: value.status,
    kind: value.kind,
    prompt: value.prompt,
    questions: value.questions ?? [],
    responseSchema: value.response_schema ?? {},
    containsSecret: value.contains_secret === true,
    createdAt: value.created_at,
  };
}

interface WireMcpImportEntry {
  source_name: string;
  name?: string | null;
  action: McpImportEntry["action"];
  transport?: McpServerProfile["transport"] | null;
  command?: string | null;
  arguments?: string[];
  url?: string | null;
  profile_id?: string | null;
  secrets?: { target: string; source: McpImportSecret["source"]; reference?: string | null }[];
  changes?: { field: string; before?: string | null; after?: string | null }[];
  enabled?: boolean;
  default_approval?: McpServerProfile["defaultApproval"] | null;
  needs_trust?: boolean;
  needs_probe?: boolean;
  warnings?: string[];
  error?: string | null;
}

interface WireMcpImportReport {
  dry_run: boolean;
  entries: WireMcpImportEntry[];
  created: number;
  updated?: number;
  unchanged?: number;
  replaced: number;
  skipped: number;
  invalid: number;
}

function mapMcpImportReport(value: WireMcpImportReport): McpImportReport {
  return {
    dryRun: value.dry_run,
    created: value.created,
    updated: value.updated ?? 0,
    unchanged: value.unchanged ?? 0,
    replaced: value.replaced,
    skipped: value.skipped,
    invalid: value.invalid,
    entries: value.entries.map((entry) => ({
      sourceName: entry.source_name,
      name: entry.name ?? undefined,
      action: entry.action,
      transport: entry.transport ?? undefined,
      command: entry.command ?? undefined,
      arguments: entry.arguments ?? [],
      url: entry.url ?? undefined,
      profileId: entry.profile_id ?? undefined,
      secrets: (entry.secrets ?? []).map((secret) => ({
        target: secret.target,
        source: secret.source,
        reference: secret.reference ?? undefined,
      })),
      changes: (entry.changes ?? []).map((change) => ({
        field: change.field,
        before: change.before ?? undefined,
        after: change.after ?? undefined,
      })),
      enabled: entry.enabled === true,
      defaultApproval: entry.default_approval ?? undefined,
      needsTrust: entry.needs_trust === true,
      needsProbe: entry.needs_probe === true,
      warnings: entry.warnings ?? [],
      error: entry.error ?? undefined,
    })),
  };
}

interface WireSshEnvironment {
  id: string;
  revision: number;
  alias: string;
  display_name?: string;
  enabled: boolean;
  notes?: string;
  working_directory?: string | null;
  command_approval: SshEnvironment["commandApproval"];
  last_probe?: {
    status: NonNullable<SshEnvironment["lastProbe"]>["status"];
    latency_ms?: number | null;
    system?: string;
    os_version?: string;
    arch?: string;
    model?: string;
    tools?: string[];
    passwordless_sudo?: boolean | null;
    detail?: string;
    memory_runner?: SshMemoryRunnerState;
    memory_runner_detail?: string;
    memory_capacity_bytes?: number | null;
    memory_enforcement?: SshMemoryEnforcement;
    checked_at: string;
  } | null;
}

interface WireSshEnvironmentDiscovery {
  config_path: string;
  config_exists: boolean;
  ssh_available: boolean;
  files_read?: string[];
  skipped_patterns?: string[];
  skipped_match_blocks?: number;
  errors?: string[];
  read_at: string;
  hosts: Array<{
    alias: string;
    aliases?: string[];
    comment?: string;
    source?: string | null;
    line?: number | null;
    in_config: boolean;
    resolved?: { hostname: string; user: string; port: number; identity_files?: string[]; options?: Record<string, string> } | null;
    resolve_error?: string | null;
    environment?: WireSshEnvironment | null;
  }>;
}

export function mapSshEnvironment(value: WireSshEnvironment): SshEnvironment {
  const probe = value.last_probe;
  const displayName = value.display_name ?? "";
  return {
    id: value.id,
    revision: value.revision,
    alias: value.alias,
    displayName,
    label: displayName.trim() || value.alias,
    enabled: value.enabled,
    notes: value.notes ?? "",
    workingDirectory: value.working_directory ?? undefined,
    commandApproval: value.command_approval,
    lastProbe: probe ? {
      status: probe.status,
      latencyMs: probe.latency_ms ?? undefined,
      system: probe.system ?? "",
      osVersion: probe.os_version ?? "",
      arch: probe.arch ?? "",
      model: probe.model ?? "",
      tools: probe.tools ?? [],
      passwordlessSudo: probe.passwordless_sudo ?? undefined,
      detail: probe.detail ?? "",
      memoryRunner: probe.memory_runner ?? "",
      memoryRunnerDetail: probe.memory_runner_detail ?? "",
      memoryCapacityBytes: probe.memory_capacity_bytes ?? undefined,
      memoryEnforcement: probe.memory_enforcement ?? "",
      checkedAt: probe.checked_at,
    } : undefined,
  };
}

function mapSshEnvironmentDiscovery(value: WireSshEnvironmentDiscovery): SshEnvironmentDiscovery {
  return {
    configPath: value.config_path,
    configExists: value.config_exists,
    sshAvailable: value.ssh_available,
    filesRead: value.files_read ?? [],
    skippedPatterns: value.skipped_patterns ?? [],
    skippedMatchBlocks: value.skipped_match_blocks ?? 0,
    errors: value.errors ?? [],
    readAt: value.read_at,
    hosts: value.hosts.map((host): SshEnvironmentHost => ({
      alias: host.alias,
      aliases: host.aliases ?? [host.alias],
      comment: host.comment ?? "",
      source: host.source ?? undefined,
      line: host.line ?? undefined,
      inConfig: host.in_config,
      resolved: host.resolved ? {
        hostname: host.resolved.hostname,
        user: host.resolved.user,
        port: host.resolved.port,
        identityFiles: host.resolved.identity_files ?? [],
        options: host.resolved.options ?? {},
      } : undefined,
      resolveError: host.resolve_error ?? undefined,
      environment: host.environment ? mapSshEnvironment(host.environment) : undefined,
    })),
  };
}

function mapMcpServer(value: WireMcpServerProfile): McpServerProfile {
  return {
    id: value.id,
    projectId: typeof value.metadata?.engagement_id === "string" ? value.metadata.engagement_id : undefined,
    name: value.name,
    description: value.description || undefined,
    transport: value.transport,
    command: value.command ?? undefined,
    arguments: value.arguments ?? [],
    url: value.url ?? undefined,
    authMode: value.auth_mode,
    bearerSecretRef: value.bearer_secret_ref ?? undefined,
    headerSecretRefs: value.header_secret_refs ?? {},
    environmentSecretRefs: value.environment_secret_refs ?? {},
    enabled: value.enabled,
    required: value.required,
    trustedStdio: value.trusted_stdio,
    defaultApproval: value.default_approval,
    toolOverrides: value.tool_overrides ?? {},
    tools: (value.capabilities?.tools ?? []).map((tool) => ({
      name: tool.name,
      description: tool.description ?? "",
      readOnly: tool.read_only === true,
      destructive: tool.destructive !== false,
      openWorld: tool.open_world !== false,
      credentialed: tool.credentialed ?? undefined,
      approval: value.tool_overrides?.[tool.name] ?? value.default_approval,
    })),
    checkedAt: value.capabilities?.checked_at ?? undefined,
    probeFailedAt: value.capabilities?.failed_at ?? undefined,
    detail: value.capabilities?.detail ?? undefined,
    revision: value.revision,
  };
}

function mapHarnessSession(value: WireHarnessSession): HarnessSessionSummary {
  const displayName = typeof value.display_name === "string"
    ? value.display_name.trim()
    : "";
  return {
    id: value.id,
    engagementId: value.engagement_id,
    harnessProfileId: value.harness_profile_id,
    displayName: displayName || "Unattached session",
    model: value.model,
    reasoningEffort: typeof value.metadata?.runtime_options === "object"
      && value.metadata.runtime_options
      && !Array.isArray(value.metadata.runtime_options)
      && typeof (value.metadata.runtime_options as JsonObject).reasoning_effort === "string"
        ? String((value.metadata.runtime_options as JsonObject).reasoning_effort)
        : undefined,
    serviceTier: typeof value.metadata?.runtime_options === "object"
      && value.metadata.runtime_options
      && !Array.isArray(value.metadata.runtime_options)
      && typeof (value.metadata.runtime_options as JsonObject).service_tier === "string"
        ? String((value.metadata.runtime_options as JsonObject).service_tier)
        : undefined,
    cyberAccessProgram: typeof value.metadata?.runtime_options === "object"
      && value.metadata.runtime_options
      && !Array.isArray(value.metadata.runtime_options)
      && ["standard", "daybreakBlue", "daybreakRed"].includes(String((value.metadata.runtime_options as JsonObject).cyber_access_program))
        ? (value.metadata.runtime_options as JsonObject).cyber_access_program as "standard" | "daybreakBlue" | "daybreakRed"
        : undefined,
    status: value.status,
    mcpServerIds: value.mcp_server_ids ?? [],
    lastActivityAt: value.last_activity_at,
  };
}

interface WireChatSessionActivity {
  session_id: string;
  state: ChatSessionActivity["state"];
  turn_id?: string | null;
  confirmed?: boolean;
  unconfirmed_since?: string | null;
}

/** Core reports ``confirmed: false`` only for a working turn its auditor could not prove. */
export function mapChatSessionActivity(item: WireChatSessionActivity): ChatSessionActivity {
  return {
    sessionId: item.session_id,
    state: item.state,
    turnId: item.turn_id ?? undefined,
    ...(item.state === "working" && item.confirmed === false && item.unconfirmed_since
      ? { unconfirmedSince: item.unconfirmed_since }
      : {}),
  };
}

function mapHarnessSessionActivity(
  value: WireHarnessSessionActivity,
): HarnessSessionActivity {
  return {
    sessionId: value.session_id,
    sessionStatus: value.session_status,
    commands: value.commands,
    commandsDiscovered: value.commands_discovered ?? false,
    busy: value.busy,
    live: value.live,
    turnId: value.turn_id ?? undefined,
    turnStatus: value.turn_status ?? undefined,
    turnOrigin: value.turn_origin ?? undefined,
    lastTurnId: value.last_turn_id ?? undefined,
    lastTurnStatus: value.last_turn_status ?? undefined,
    lastTurnOrigin: value.last_turn_origin ?? undefined,
    startedAt: value.started_at ?? undefined,
    lastActivityAt: value.last_activity_at,
    detail: value.detail,
    mode: value.mode ?? undefined,
    plan: value.plan ?? [],
    goal: value.goal ? {
      objective: value.goal.objective,
      status: value.goal.status,
      progress: value.goal.progress ?? undefined,
      currentStep: value.goal.current_step ?? undefined,
      elapsedMs: value.goal.elapsed_ms ?? undefined,
      tokenBudget: value.goal.token_budget ?? undefined,
      tokensUsed: value.goal.tokens_used ?? undefined,
      childAgents: value.goal.child_agents ?? 0,
    } : undefined,
  };
}

function mapChatTurn(value: WireChatTurn): ChatTurn {
  return {
    id: value.id,
    sessionId: value.session_id,
    startedAt: value.started_at ?? undefined,
    revision: value.revision,
    status: value.status,
    queuedAt: value.queued_at ?? undefined,
    admittedAt: value.admitted_at ?? undefined,
    queuePosition: value.queue_position ?? undefined,
    capacityLane: value.capacity_lane ?? undefined,
    admissionReason: value.admission_reason ?? undefined,
    content: value.content ?? "",
    reasoning: value.reasoning ?? "",
    approvalId: value.approval_id ?? undefined,
    harnessTurnId: value.harness_turn_id ?? undefined,
    toolCallIds: value.tool_call_ids ?? [],
    toolCalls: (value.tool_calls ?? []).map((call) => ({
      toolCallId: call.tool_call_id,
      capability: call.capability,
      displayName: call.display_name ?? undefined,
      status: call.status,
      arguments: call.arguments ?? {},
      summary: call.summary ?? undefined,
    })),
    error: value.error ?? undefined,
    recoveryBlocked: value.recovery_blocked === true,
    unresolvedToolCallIds: value.unresolved_tool_call_ids ?? [],
    unresolvedHookExecutionIds: value.unresolved_hook_execution_ids ?? [],
    resultsUrl: typeof value.results_url === "string" ? value.results_url : undefined,
    processId: typeof value.process_id === "string" ? value.process_id : undefined,
    waitKind: value.wait_kind === "process" || value.wait_kind === "subagents" || value.wait_kind === "reply" ? value.wait_kind : undefined,
    waitSummary: typeof value.wait_summary === "string" && value.wait_summary ? value.wait_summary : undefined,
    subagentIds: Array.isArray(value.subagent_ids) ? value.subagent_ids.filter((id): id is string => typeof id === "string") : [],
    // A Core that does not report it resumed every interrupted turn it kept.
    recoverable: value.recoverable !== false,
  };
}

/**
 * A provider chat remembers its delegation flag; a harness chat remembers the
 * provider model its subagents run on, and has delegation exactly when set.
 * Either may carry a running-at-once limit; without one there is no limit.
 */
function chatSessionSubagents(
  metadata: Record<string, unknown> | undefined,
): Pick<ChatSessionSummary, "allowSubagents" | "subagentProviderId" | "subagentHarnessId" | "subagentModel" | "subagentLimit" | "subagentReasoningEffort"> {
  const setting = metadata?.provider_subagent;
  const savedEffort = metadata?.subagent_reasoning_effort;
  const subagentReasoningEffort = SUBAGENT_EFFORTS.includes(savedEffort as SubagentEffort)
    ? savedEffort as SubagentEffort : undefined;
  if (setting && typeof setting === "object") {
    const { provider_profile_id: providerId, harness_profile_id: harnessId, model, max_active: limit, reasoning_effort: settingEffort } = setting as Record<string, unknown>;
    if ((typeof providerId === "string" || typeof harnessId === "string") && typeof model === "string") {
      return { allowSubagents: true, subagentProviderId: typeof providerId === "string" ? providerId : undefined, subagentHarnessId: typeof harnessId === "string" ? harnessId : undefined, subagentModel: model, subagentLimit: subagentLimit(limit), subagentReasoningEffort: SUBAGENT_EFFORTS.includes(settingEffort as SubagentEffort) ? settingEffort as SubagentEffort : subagentReasoningEffort };
    }
  }
  return { allowSubagents: metadata?.allow_subagents === true, subagentLimit: subagentLimit(metadata?.max_active_subagents), subagentReasoningEffort };
}

interface WireChatSubagent {
  id: string;
  name: string;
  task: string;
  status: string;
  parent_session_id: string;
  parent_turn_id: string;
  parent_backend?: string;
  child_session_id: string;
  child_turn_id?: string | null;
  provider_profile_id?: string | null;
  harness_profile_id?: string | null;
  model?: string | null;
  capabilities?: {
    tool_names?: string[];
    mcp_server_ids?: string[];
    hook_ids?: string[];
    include_knowledge?: boolean;
    command_runtime?: boolean;
    allow_subagents?: boolean;
    max_active_subagents?: number | null;
    skills?: { name: string; path: string }[];
  } | null;
  goal?: { objective: string; completion_criteria?: string[]; status?: string; summary?: string } | null;
  step_count?: number;
  recent_steps?: { tool?: string; detail?: string; status?: string }[];
  approval?: { id: string; status?: string; tool?: string; detail?: string; risk_class?: string | null; rationale?: string | null } | null;
  usage?: { input_tokens?: number; output_tokens?: number; total_tokens?: number; reasoning_tokens?: number };
  started_at: string;
  finished_at?: string | null;
  elapsed_seconds?: number;
  result?: string;
  error?: string | null;
  result_message_id?: string | null;
}

const SUBAGENT_STATUSES: ChatSubagentStatus[] = [
  "running", "waiting_approval", "recovering", "completed", "failed", "stopped", "interrupted",
];

function mapChatSubagent(value: WireChatSubagent): ChatSubagentView {
  return {
    id: value.id,
    name: value.name,
    task: value.task,
    // An unknown status is reported as running rather than silently dropped:
    // a delegated child that Core still tracks must stay visible.
    status: SUBAGENT_STATUSES.includes(value.status as ChatSubagentStatus)
      ? (value.status as ChatSubagentStatus)
      : "running",
    parentSessionId: value.parent_session_id,
    parentTurnId: value.parent_turn_id,
    parentBackend: value.parent_backend === "harness" ? "harness" : "provider",
    childSessionId: value.child_session_id,
    childTurnId: value.child_turn_id ?? undefined,
    providerProfileId: value.provider_profile_id ?? undefined,
    harnessProfileId: value.harness_profile_id ?? undefined,
    model: value.model ?? undefined,
    capabilities: value.capabilities ? {
      toolNames: value.capabilities.tool_names,
      mcpServerIds: value.capabilities.mcp_server_ids,
      hookIds: value.capabilities.hook_ids,
      includeKnowledge: value.capabilities.include_knowledge,
      commandRuntime: value.capabilities.command_runtime,
      allowSubagents: value.capabilities.allow_subagents,
      maxActiveSubagents: value.capabilities.max_active_subagents,
      skills: value.capabilities.skills,
    } : undefined,
    goal: value.goal ? {
      objective: value.goal.objective,
      completionCriteria: value.goal.completion_criteria ?? [],
      status: value.goal.status === "met" || value.goal.status === "blocked" || value.goal.status === "not_met" ? value.goal.status : "active",
      summary: value.goal.summary ?? "",
    } : undefined,
    stepCount: value.step_count ?? 0,
    recentSteps: (value.recent_steps ?? []).map((step) => ({
      tool: step.tool ?? "",
      detail: step.detail ?? "",
      status: step.status ?? "",
    })),
    approval: value.approval
      ? {
        id: value.approval.id,
        status: value.approval.status ?? "pending",
        tool: value.approval.tool ?? "",
        detail: value.approval.detail ?? "",
        riskClass: value.approval.risk_class ?? undefined,
        rationale: value.approval.rationale ?? undefined,
      }
      : undefined,
    usage: {
      inputTokens: value.usage?.input_tokens ?? 0,
      outputTokens: value.usage?.output_tokens ?? 0,
      totalTokens: value.usage?.total_tokens ?? 0,
    },
    startedAt: value.started_at,
    finishedAt: value.finished_at ?? undefined,
    elapsedSeconds: value.elapsed_seconds ?? 0,
    result: value.result ?? "",
    error: value.error ?? undefined,
    resultMessageId: value.result_message_id ?? undefined,
  };
}

interface WireStructuredResultSummary {
  id: string;
  engagement_id: string;
  title: string;
  summary: string;
  producer: string;
  origin: string;
  labels: string[];
  created_at: string;
  updated_at: string;
  revision: number;
  stats: {
    byte_size: number;
    node_count: number;
    max_depth: number;
    root_type: StructuredResultStats["rootType"];
    top_level_count: number;
  };
  has_hints: boolean;
  preview: { key: string; value: unknown; truncated: boolean }[];
  stream?: string | null;
  stream_label?: string | null;
  sequence: number;
  chat_session_id?: string | null;
  tool_call_id?: string | null;
}

interface WireStructuredResult extends Omit<WireStructuredResultSummary, "has_hints" | "preview"> {
  result: unknown;
  hints?: unknown;
  stats: WireStructuredResultSummary["stats"];
}

function mapStructuredResultSummary(value: WireStructuredResultSummary): StructuredResultSummary {
  // Deliberately tolerant: a published result is producer-shaped data, and a
  // Core that adds or renames a descriptive field must not stop one opening.
  const stats = value.stats ?? ({} as WireStructuredResultSummary["stats"]);
  return {
    id: value.id,
    projectId: value.engagement_id,
    title: value.title,
    summary: value.summary ?? "",
    producer: value.producer ?? "",
    origin: (["agent", "tool", "operator", "api"].includes(value.origin) ? value.origin : "api") as StructuredResultSummary["origin"],
    labels: value.labels ?? [],
    createdAt: value.created_at,
    updatedAt: value.updated_at,
    revision: value.revision,
    stats: {
      byteSize: stats.byte_size ?? 0,
      nodeCount: stats.node_count ?? 0,
      maxDepth: stats.max_depth ?? 0,
      rootType: stats.root_type ?? "null",
      topLevelCount: stats.top_level_count ?? 0,
    },
    hasHints: value.has_hints ?? false,
    preview: value.preview ?? [],
    stream: value.stream ?? undefined,
    streamLabel: value.stream_label || undefined,
    sequence: value.sequence ?? 1,
    chatSessionId: value.chat_session_id ?? undefined,
    toolCallId: value.tool_call_id ?? undefined,
  };
}

function mapStructuredResult(value: WireStructuredResult): StructuredResultRecord {
  return {
    ...mapStructuredResultSummary({ ...value, has_hints: value.hints !== null && value.hints !== undefined, preview: [] }),
    result: value.result,
    hints: value.hints ?? undefined,
  };
}

interface WireGuideProgress {
  guide_id: string;
  status: GuideProgressStatus;
  step_index: number;
  revision: number;
  completed_at?: string | null;
  updated_at: string;
}

function mapGuideProgress(value: WireGuideProgress): GuideProgress {
  return {
    guideId: value.guide_id,
    status: value.status,
    stepIndex: value.step_index,
    revision: value.revision,
    completedAt: value.completed_at ?? undefined,
    updatedAt: value.updated_at,
  };
}

function mapNativeHookExecutions(items: Array<{
  id: string;
  hook_id: string;
  event_name: string;
  status: NativeHookExecution["status"];
  side_effects: NativeHookExecution["sideEffects"];
  started_at: string;
  completed_at?: string | null;
  error?: string | null;
  late_outcome_status?: NativeHookExecution["lateOutcomeStatus"] | null;
  late_outcome_exit_code?: number | null;
  reconciliation?: Record<string, unknown> | null;
}>): NativeHookExecution[] {
  return items.map(item => ({
    id: item.id,
    hookId: item.hook_id,
    eventName: item.event_name,
    status: item.status,
    sideEffects: item.side_effects,
    startedAt: item.started_at,
    completedAt: item.completed_at ?? undefined,
    error: item.error ?? undefined,
    lateOutcomeStatus: item.late_outcome_status ?? undefined,
    lateOutcomeExitCode: item.late_outcome_exit_code ?? undefined,
    reconciliation: item.reconciliation ?? undefined,
  }));
}

function mapHarnessDetailedUsage(
  value?: JsonObject,
): HarnessDetailedUsage | undefined {
  if (!value) return undefined;
  const inputTokens = numberField(value.input_tokens);
  const outputTokens = numberField(value.output_tokens);
  return {
    inputTokens,
    outputTokens,
    totalTokens: numberField(value.total_tokens) || inputTokens + outputTokens,
    cachedInputTokens: numberField(value.cached_input_tokens),
    cacheCreationTokens: numberField(value.cache_creation_input_tokens),
    cacheReadTokens: numberField(value.cache_read_input_tokens),
    reasoningTokens: numberField(value.reasoning_output_tokens),
    costUsd: numberField(value.cost_usd),
    durationMs:
      typeof value.duration_ms === "number" ? value.duration_ms : undefined,
    apiDurationMs:
      typeof value.duration_api_ms === "number"
        ? value.duration_api_ms
        : undefined,
    turnCount: numberField(value.num_turns),
    contextUsedTokens:
      typeof value.context_used === "number" ? value.context_used : undefined,
    contextLimitTokens:
      typeof value.context_window === "number"
        ? value.context_window
        : undefined,
    modelUsage:
      value.model_usage &&
      typeof value.model_usage === "object" &&
      !Array.isArray(value.model_usage)
        ? (value.model_usage as Record<string, Record<string, unknown>>)
        : {},
    rateLimit:
      value.rate_limit &&
      typeof value.rate_limit === "object" &&
      !Array.isArray(value.rate_limit)
        ? (value.rate_limit as Record<string, unknown>)
        : {},
  };
}

function mapHarnessActivityEvent(
  value: WireChatStreamEvent,
): HarnessActivityEvent {
  const inputTokens = numberField(value.usage?.input_tokens);
  const outputTokens = numberField(value.usage?.output_tokens);
  return {
    schemaVersion: value.schema_version ?? "nebula.harness-activity/v1",
    id: value.id,
    sequence: value.sequence,
    type: value.type,
    vendor: value.vendor,
    harnessSessionId: value.harness_session_id,
    harnessTurnId: value.harness_turn_id,
    externalSessionId: value.external_session_id,
    externalTurnId: value.external_turn_id,
    itemId: value.item_id,
    parentItemId: value.parent_item_id,
    itemKind: value.item_kind,
    itemStatus: value.item_status,
    title: value.title,
    summary: value.summary,
    // The server a tool call reached, which names an MCP call in the ledger.
    serverId: value.server_id,
    approvalId: value.approval_id ?? undefined,
    stream: value.stream,
    delta: value.delta,
    message: typeof value.message === "string" ? value.message : undefined,
    usage: value.usage
      ? {
          inputTokens,
          outputTokens,
          totalTokens:
            numberField(value.usage.total_tokens) || inputTokens + outputTokens,
        }
      : undefined,
    detailedUsage: mapHarnessDetailedUsage(value.detailed_usage),
    artifactIds: value.artifact_ids ?? [],
    payload: value.payload ?? {},
    occurredAt: value.occurred_at,
    mode: value.mode ?? undefined,
    plan: value.plan ?? [],
    goal: value.goal ? {
      objective: value.goal.objective,
      status: value.goal.status,
      progress: value.goal.progress ?? undefined,
      currentStep: value.goal.current_step ?? undefined,
      elapsedMs: value.goal.elapsed_ms ?? undefined,
      tokenBudget: value.goal.token_budget ?? undefined,
      tokensUsed: value.goal.tokens_used ?? undefined,
      childAgents: value.goal.child_agents ?? 0,
    } : undefined,
  };
}

function mapPersistedChatMessage(
  value: WirePersistedChatMessage,
): PersistedChatMessage {
  const inputTokens = numberField(value.usage?.input_tokens);
  const outputTokens = numberField(value.usage?.output_tokens);
  return {
    id: value.id,
    engagementId: value.engagement_id,
    sessionId: value.session_id,
    sequence: value.sequence,
    role: value.role,
    content: value.content,
    metadata: value.metadata ?? {},
    reasoning: value.reasoning || undefined,
    contentBlocks: (value.content_blocks ?? []).map((block) => ({
      type: block.type,
      text: block.text ?? undefined,
      language: block.language ?? undefined,
      artifactId: block.artifact_id ?? undefined,
      mediaType: block.media_type ?? undefined,
      alt: block.alt ?? undefined,
      activityId: block.activity_id ?? undefined,
      metadata: block.metadata ?? {},
    })),
    sourceMessageId: value.source_message_id ?? undefined,
    providerId: value.provider_profile_id ?? undefined,
    model: value.model ?? undefined,
    usage: value.usage
      ? {
          inputTokens,
          outputTokens,
          totalTokens:
            typeof value.usage.total_tokens === "number"
              ? value.usage.total_tokens
              : inputTokens + outputTokens,
          ...(typeof value.usage.reasoning_tokens === "number" && value.usage.reasoning_tokens > 0 ? { reasoningTokens: value.usage.reasoning_tokens } : {}),
        }
      : undefined,
    elapsedMs: value.elapsed_ms ?? undefined,
    approvalWaitMs: value.approval_wait_ms ?? undefined,
    finishReason: value.finish_reason ?? undefined,
    providerRequestId: value.provider_request_id ?? undefined,
    citations: (value.citations ?? []).map(mapChatCitation),
    contextAttachments: Array.isArray(value.metadata?.context_attachments)
      ? value.metadata.context_attachments.flatMap((item) => {
          if (!item || typeof item !== "object" || Array.isArray(item))
            return [];
          const row = item as JsonObject;
          if (
            typeof row.source_kind !== "string" ||
            typeof row.source_label !== "string" ||
            typeof row.text !== "string" ||
            typeof row.sha256 !== "string"
          )
            return [];
          return [
            {
              sourceKind: row.source_kind,
              sourceId:
                typeof row.source_id === "string" ? row.source_id : undefined,
              sourceLabel: row.source_label,
              text: row.text,
              sha256: row.sha256,
              truncated: row.truncated === true,
            },
          ];
        })
      : [],
    harnessTurnId:
      typeof value.metadata?.harness_turn_id === "string"
        ? value.metadata.harness_turn_id
        : undefined,
    outcomeTurnId:
      value.metadata?.kind === "turn_outcome" &&
      typeof value.metadata.chat_turn_id === "string"
        ? value.metadata.chat_turn_id
        : undefined,
    replacedAt:
      typeof value.metadata?.retracted_at === "string"
        ? value.metadata.retracted_at
        : undefined,
    replacedGroupId:
      typeof value.metadata?.retraction_id === "string"
        ? value.metadata.retraction_id
        : undefined,
    toolSuggestions: mapToolSuggestions(value.metadata?.tool_suggestions),
    toolResults: Array.isArray(value.metadata?.tool_results)
      ? value.metadata.tool_results.flatMap((item) => {
          if (!item || typeof item !== "object" || Array.isArray(item)) return [];
          const row = item as JsonObject;
          if (typeof row.tool_call_id !== "string" || typeof row.capability !== "string") return [];
          return [{
            toolCallId: row.tool_call_id,
            capability: row.capability,
            displayName: typeof row.display_name === "string" ? row.display_name : undefined,
            status: typeof row.status === "string" ? row.status : "completed",
            summary: typeof row.summary === "string" ? row.summary : undefined,
            evidenceIds: Array.isArray(row.evidence_ids)
              ? row.evidence_ids.filter((id): id is string => typeof id === "string")
              : [],
            resultArtifactId: typeof row.result_artifact_id === "string" ? row.result_artifact_id : undefined,
            receipt: row,
          }];
        })
      : [],
    createdAt: value.created_at,
    updatedAt: value.updated_at,
  };
}

function wireItems<T>(value: T[] | { items?: T[]; entries?: T[] }): T[] {
  return Array.isArray(value) ? value : (value.items ?? value.entries ?? []);
}

function mapRunnerProfile(value: WireRunnerProfile): RunnerProfile {
  return {
    id: value.id,
    name: value.name,
    runtimeType: value.runtime_type ?? value.runtime ?? "podman",
    executable: value.executable,
    context: value.context ?? undefined,
    socket: value.socket ?? undefined,
    platform: value.platform ?? "unknown",
    isolationMode: value.isolation_mode ?? value.isolation ?? "unverified",
    state:
      value.state ??
      (value.healthy
        ? "ready"
        : value.enabled === false
          ? "unavailable"
          : value.last_health_at || value.last_checked_at
            ? "degraded"
            : "unchecked"),
    lastCheckedAt: value.last_checked_at ?? value.last_health_at ?? undefined,
    detail: value.detail ?? value.last_health_detail ?? undefined,
    seccompProfile: value.seccomp_profile ?? undefined,
    revision: numberField(value.revision),
  };
}

function mapEngagementScope(value: WireEngagementScope): EngagementScopePolicy {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    allowedCidrs: value.allowed_cidrs ?? [],
    allowedDomains: value.allowed_domains ?? [],
    allowedUrls: value.allowed_urls ?? [],
    allowedPorts: value.allowed_ports ?? [],
    allowAllTargets: value.allow_all_targets === true,
    bypassPermissions: value.bypass_permissions === true,
    notBefore: value.not_before ?? undefined,
    notAfter: value.not_after ?? undefined,
    prohibitedActions: value.prohibited_actions ?? [],
    localOnly: value.local_only !== false,
    toolSuggestions: value.tool_suggestions === true,
    onDemandTools: value.on_demand_tools !== false,
    webSearch: value.web_search === true,
    webSearchDisclosesScope: value.web_search_discloses_scope === true,
    alwaysLoadedTools: value.always_loaded_tools ?? [],
    maxConcurrency: numberField(value.max_concurrency) || 1,
    grants: (value.grants ?? []).map((grant) => ({
      riskClasses: grant.risk_classes ?? [],
      toolNames: grant.tool_names ?? [],
      targets: grant.targets ?? [],
      grantedAt: grant.granted_at ?? "",
      expiresAt: grant.expires_at ?? "",
      grantedBy: grant.granted_by ?? "",
    })),
    revision: numberField(value.revision),
  };
}

function mapScopeImport(value: WireScopeImport): ScopeImport {
  return {
    id: value.id,
    engagementId: value.engagement_id,
    artifactId: value.artifact_id,
    filename: value.filename,
    sourceType: value.source_type,
    sourceSha256: value.source_sha256,
    baseScopeRevision: numberField(value.base_scope_revision),
    status: value.status,
    candidates: (value.candidates ?? []).map((candidate) => ({
      id: candidate.id,
      targetType: candidate.target_type,
      classification: candidate.classification,
      rawValue: candidate.raw_value,
      normalizedValue: candidate.normalized_value ?? undefined,
      sourceLocation: candidate.source_location ?? "document",
      sourceExcerpt: candidate.source_excerpt ?? "",
      warnings: candidate.warnings ?? [],
    })),
    warnings: value.warnings ?? [],
    provenance: value.provenance
      ? {
          backendKind: value.provenance.backend_kind ?? "provider",
          providerProfileId: value.provenance.provider_profile_id,
          harnessProfileId: value.provenance.harness_profile_id ?? undefined,
          model: value.provenance.model,
          promptVersion: value.provenance.prompt_version,
          sourceSha256: value.provenance.source_sha256,
          generatedAt: value.provenance.generated_at,
          providerRequestIds: value.provenance.provider_request_ids ?? [],
        }
      : undefined,
    usage: {
      inputTokens: numberField(value.usage?.input_tokens),
      outputTokens: numberField(value.usage?.output_tokens),
      totalTokens: numberField(value.usage?.total_tokens),
    },
    errorDetail: value.error_detail ?? undefined,
    appliedCandidateIds: value.applied_candidate_ids ?? [],
    appliedScopePolicyId: value.applied_scope_policy_id ?? undefined,
    appliedScopeRevision: value.applied_scope_revision ?? undefined,
    revision: numberField(value.revision),
  };
}

function mapBrowserIdentity(value: WireBrowserIdentity): SecurityBrowserIdentity {
  return {
    id: value.id,
    name: value.name,
    description: value.description,
    color: value.color,
    storagePartition: value.storage_partition,
    ephemeral: value.ephemeral,
    isDefault: value.is_default,
    revokedAt: value.revoked_at ?? undefined,
    revision: value.revision,
  };
}

function mapBrowserSession(value: WireBrowserSession): SecurityBrowserSession {
  return {
    id: value.id,
    name: value.name,
    identityId: value.identity_id,
    runtimeKind: value.runtime_kind ?? undefined,
    status: value.status,
    captureMode: value.capture_mode,
    proxyEnabled: value.proxy_enabled,
    proxyTrustAcknowledged: value.proxy_trust_acknowledged === true,
    tabs: value.tabs.map((tab) => ({
      id: tab.id,
      url: tab.url ?? undefined,
      title: tab.title,
      position: tab.position,
      lastScopeState: tab.last_scope_state,
      lastScopeRevision: tab.last_scope_revision ?? undefined,
    })),
    activeTabId: value.active_tab_id ?? undefined,
    upstreamProxyEnabled: value.upstream_proxy_enabled,
    upstreamProxyUrl: value.upstream_proxy_url ?? undefined,
    upstreamProxyCredentialRef: value.upstream_proxy_credential_ref ?? undefined,
    interceptionEnabled: value.interception_enabled,
    deviceOwner: value.device_owner ?? undefined,
    lastSeenAt: value.last_seen_at,
    revision: value.revision,
  };
}

function mapBrowserExchange(value: WireBrowserExchange): SecurityBrowserExchange {
  return {
    id: value.id,
    sessionId: value.session_id,
    tabId: value.tab_id,
    identityId: value.identity_id,
    method: value.method,
    url: value.url,
    protocol: value.protocol,
    statusCode: value.status_code ?? undefined,
    requestHeaders: value.request_headers,
    responseHeaders: value.response_headers,
    requestBodyArtifactId: value.request_body_artifact_id ?? undefined,
    responseBodyArtifactId: value.response_body_artifact_id ?? undefined,
    requestBytes: value.request_bytes ?? undefined,
    responseBytes: value.response_bytes ?? undefined,
    durationMs: value.duration_ms ?? undefined,
    scopeState: value.scope_state,
    scopePolicyRevision: value.scope_policy_revision,
    startedAt: value.started_at,
    completedAt: value.completed_at ?? undefined,
    replayOfExchangeId: value.replay_of_exchange_id ?? undefined,
    error: value.error ?? undefined,
    blocked: value.blocked === true,
    truncated: value.truncated,
  };
}

function mapBrowserAction(value: WireBrowserAction): SecurityBrowserAction {
  return {
    id: value.id,
    sessionId: value.session_id,
    tabId: value.tab_id,
    identityId: value.identity_id,
    kind: value.kind,
    status: value.status,
    locator: value.locator,
    arguments: value.arguments,
    proposal: value.proposal,
    proposedBy: value.proposed_by,
    pageUrl: value.page_url,
    scopePolicyRevision: value.scope_policy_revision,
    actionSha256: value.action_sha256,
    approvedBy: value.approved_by ?? undefined,
    approvedAt: value.approved_at ?? undefined,
    expiresAt: value.expires_at,
    completedAt: value.completed_at ?? undefined,
    result: value.result,
    evidenceIds: value.evidence_ids,
    error: value.error ?? undefined,
    revision: value.revision,
  };
}

function mapBrowserWebSocketFrame(value: WireBrowserWebSocketFrame): SecurityBrowserWebSocketFrame {
  return {
    id: value.id,
    sessionId: value.session_id,
    exchangeId: value.exchange_id,
    direction: value.direction,
    opcode: value.opcode,
    payloadPreview: value.payload_preview,
    payloadSha256: value.payload_sha256,
    payloadBytes: value.payload_bytes,
    observedAt: value.observed_at,
    truncated: value.truncated,
  };
}

function mapBrowserHandoff(value: WireBrowserHandoff): SecurityBrowserHandoff {
  return {
    id: value.id,
    sessionId: value.session_id,
    requestedByDeviceId: value.requested_by_device_id,
    command: value.command,
    tabId: value.tab_id ?? undefined,
    url: value.url ?? undefined,
    status: value.status,
    expiresAt: value.expires_at,
    claimedByDeviceId: value.claimed_by_device_id ?? undefined,
    error: value.error ?? undefined,
    revision: value.revision,
  };
}

function mapBrowserAutomationLease(value: WireBrowserAutomationLease): SecurityBrowserAutomationLease {
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    runId: value.run_id,
    sessionId: value.session_id,
    identityId: value.identity_id,
    scopePolicyId: value.scope_policy_id,
    scopePolicyRevision: value.scope_policy_revision,
    targetUrls: value.target_urls,
    allowedRiskClasses: value.allowed_risk_classes,
    credentialRefs: value.credential_refs,
    maxCommands: value.max_commands,
    maxRequests: value.max_requests,
    maxBodyBytes: value.max_body_bytes,
    commandsUsed: value.commands_used,
    requestsUsed: value.requests_used,
    status: value.status,
    expiresAt: value.expires_at,
    lastHeartbeatAt: value.last_heartbeat_at,
    stopReason: value.stop_reason ?? undefined,
  };
}

function mapBrowserCommand(value: WireBrowserCommand): SecurityBrowserCommand {
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    runId: value.run_id,
    leaseId: value.lease_id,
    sessionId: value.session_id,
    tabId: value.tab_id,
    kind: value.kind,
    arguments: value.arguments,
    expectedPageUrl: value.expected_page_url ?? undefined,
    status: value.status,
    claimedByDeviceId: value.claimed_by_device_id ?? undefined,
    claimToken: value.claim_token ?? undefined,
    expiresAt: value.expires_at,
    result: value.result,
    evidenceIds: value.evidence_ids,
    error: value.error ?? undefined,
  };
}

function mapBrowserProxyRule(value: WireBrowserProxyRule): SecurityBrowserProxyRule {
  return {
    id: value.id,
    revision: value.revision,
    engagementId: value.engagement_id,
    runId: value.run_id,
    leaseId: value.lease_id,
    sessionId: value.session_id,
    match: value.match,
    action: value.action,
    priority: value.priority,
    enabled: value.enabled,
    expiresAt: value.expires_at,
    disabledReason: value.disabled_reason ?? undefined,
  };
}

function mapBrowserAutomationStatus(value: WireBrowserAutomationStatus): SecurityBrowserAutomationStatus {
  return {
    leases: value.leases.map(mapBrowserAutomationLease),
    commands: value.commands.map(mapBrowserCommand),
    rules: value.rules.map(mapBrowserProxyRule),
  };
}

function mapBrowserWorkspace(value: WireBrowserWorkspace): SecurityBrowserWorkspace {
  return {
    identities: value.identities.map(mapBrowserIdentity),
    sessions: value.sessions.map(mapBrowserSession),
    traffic: value.traffic.map(mapBrowserExchange),
    frames: value.frames.map(mapBrowserWebSocketFrame),
    actions: value.actions.map(mapBrowserAction),
    handoffs: value.handoffs.map(mapBrowserHandoff),
  };
}

function mapBrowserResearchWorkspace(value: WireBrowserResearchWorkspace): SecurityBrowserResearchWorkspace {
  return {
    siteNodes: value.site_nodes.map((item) => ({
      id: item.id,
      revision: item.revision,
      sessionId: item.session_id,
      identityId: item.identity_id,
      url: item.url,
      method: item.method,
      kind: item.kind,
      discoverySource: item.discovery_source,
      statusCode: item.status_code ?? undefined,
      parameterNames: item.parameter_names,
      contentType: item.content_type ?? undefined,
      lastExchangeId: item.last_exchange_id ?? undefined,
      evidenceIds: item.evidence_ids,
      firstSeenAt: item.first_seen_at,
      lastSeenAt: item.last_seen_at,
    })),
    crawlJobs: (value.crawl_jobs ?? []).map((item) => ({
      id: item.id,
      revision: item.revision,
      sessionId: item.session_id,
      identityId: item.identity_id,
      startUrl: item.start_url,
      state: item.state,
      maxDepth: item.max_depth,
      maxRequests: item.max_requests,
      maxConcurrency: item.max_concurrency,
      maxDurationSeconds: item.max_duration_seconds,
      maxBodyBytes: item.max_body_bytes,
      requestsCompleted: item.requests_completed,
      nodesDiscovered: item.nodes_discovered,
      checkpoint: item.checkpoint,
      frontier: item.frontier,
      visitedUrls: item.visited_urls,
      error: item.error ?? undefined,
    })),
    intercepts: value.intercepts.map((item) => ({
      id: item.id,
      revision: item.revision,
      sessionId: item.session_id,
      tabId: item.tab_id,
      transactionId: item.transaction_id,
      phase: item.phase,
      method: item.method,
      url: item.url,
      statusCode: item.status_code ?? undefined,
      headers: item.headers,
      editedMethod: item.edited_method ?? undefined,
      editedUrl: item.edited_url ?? undefined,
      editedHeaders: item.edited_headers ?? [],
      state: item.state,
      expiresAt: item.expires_at,
      error: item.error ?? undefined,
    })),
    repeaterTabs: value.repeater_tabs.map((item) => ({
      id: item.id,
      revision: item.revision,
      sessionId: item.session_id,
      identityId: item.identity_id,
      name: item.name,
      group: item.group,
      notes: item.notes,
      protocol: item.protocol,
      method: item.method,
      url: item.url,
      headers: item.headers,
      bodyTemplate: item.body_template,
      sourceExchangeId: item.source_exchange_id ?? undefined,
      historyExchangeIds: item.history_exchange_ids,
      evidenceIds: item.evidence_ids,
      state: item.state,
      requestCount: item.request_count,
      error: item.error ?? undefined,
    })),
    repeaterResults: (value.repeater_results ?? []).map((item) => ({
      id: item.id,
      revision: item.revision,
      tabId: item.tab_id,
      sequence: item.sequence,
      exchangeId: item.exchange_id ?? undefined,
      statusCode: item.status_code ?? undefined,
      responseHeaders: item.response_headers,
      responseBytes: item.response_bytes ?? undefined,
      durationMs: item.duration_ms ?? undefined,
      responseBodyArtifactId: item.response_body_artifact_id ?? undefined,
      error: item.error ?? undefined,
      createdAt: item.created_at,
    })),
    tokenAnalyses: value.token_analyses.map((item) => ({
      id: item.id,
      sessionId: item.session_id,
      name: item.name,
      sampleCount: item.sample_count,
      tokenLengthMin: item.token_length_min,
      tokenLengthMax: item.token_length_max,
      uniqueCount: item.unique_count,
      collisionCount: item.collision_count,
      shannonBitsPerCharacter: item.shannon_bits_per_character,
      characterFrequencies: item.character_frequencies,
    })),
  };
}

async function responseError(response: Response): Promise<ApiError> {
  const text = await response.text();
  let details: unknown = text;
  if (text) {
    try {
      details = JSON.parse(text);
    } catch (caughtError) {
      void logCaughtDiagnostic(
        "interface.client.caught_failure_01",
        "A handled interface operation failed.",
        caughtError,
        "client",
      );
      // Preserve a non-JSON Core/proxy response verbatim.
    }
  }
  const validationDetail = typeof details === "object" && details && "detail" in details
    ? details.detail
    : undefined;
  const validationMessage = Array.isArray(validationDetail)
    ? validationDetail.flatMap((issue) => {
        if (!issue || typeof issue !== "object") return [];
        const value = issue as Record<string, unknown>;
        const location = Array.isArray(value.loc)
          ? value.loc.filter((part) => typeof part === "string" || typeof part === "number").at(-1)
          : undefined;
        const field = typeof location === "string"
          ? location.replaceAll("_", " ")
          : "value";
        if (value.type === "string_too_long") {
          return [`The supplied ${field} exceeded its validated length limit.`];
        }
        return typeof value.msg === "string"
          ? [`The supplied ${field} is invalid: ${value.msg}`]
          : [];
      })[0]
    : undefined;
  const message = validationMessage ?? (
    typeof details === "object" && details && "message" in details
      ? String(details.message)
      : typeof details === "object" && details && "detail" in details
        ? typeof details.detail === "string"
          ? details.detail
          : JSON.stringify(details.detail)
        : text || `Nebula API request failed (${response.status})`
  );
  return new ApiError(
    message,
    response.status,
    response.headers.get("x-request-id") ?? undefined,
    details,
    parseRetryAfter(response.headers.get("Retry-After")),
  );
}

function mapSetupStatus(value: WireSetupStatus): SetupStatus {
  return {
    applicationStage: value.application_stage ?? "ready",
    stageDetail: value.stage_detail ?? "Nebula is ready.",
    stageStartedAt: value.stage_started_at ?? undefined,
    retryable: value.retryable ?? false,
    recoveryActions: (value.recovery_actions ?? []).map((action) => ({
      id: action.id,
      label: action.label,
      destination: action.destination ?? undefined,
    })),
    core: {
      status: value.core.status,
      detail: value.core.detail ?? undefined,
    },
    scratchProjectId: value.scratch_project_id ?? undefined,
    terminal: {
      status: value.terminal.status,
      runnerProfileId: value.terminal.runner_profile_id ?? undefined,
      candidates: (value.terminal.candidates ?? []).map((candidate) => ({
        candidateId: candidate.candidate_id ?? undefined,
        runnerProfileId: candidate.runner_profile_id ?? undefined,
        source: candidate.source,
        name: candidate.name,
        runtime: candidate.runtime,
        executable: candidate.executable,
        context: candidate.context ?? undefined,
        platform: candidate.platform,
        isolation: candidate.isolation,
        healthy: candidate.healthy,
        detail: candidate.detail ?? undefined,
      })),
      imagePreparation: {
        phase: value.terminal.image_preparation?.phase ?? "not_started",
        operationId:
          value.terminal.image_preparation?.operation_id ?? undefined,
        projectId: value.terminal.image_preparation?.project_id ?? undefined,
        progressPercent:
          value.terminal.image_preparation?.progress_percent ?? undefined,
        progressIndeterminate:
          value.terminal.image_preparation?.progress_indeterminate ?? false,
        canCancel: value.terminal.image_preparation?.can_cancel ?? false,
        canRetry: value.terminal.image_preparation?.can_retry ?? false,
        imageDigest:
          value.terminal.image_preparation?.image_digest ?? undefined,
        startedAt: value.terminal.image_preparation?.started_at ?? undefined,
        completedAt:
          value.terminal.image_preparation?.completed_at ?? undefined,
        detail: value.terminal.image_preparation?.detail ?? undefined,
      },
      detail: value.terminal.detail ?? undefined,
    },
    assistant: {
      status: value.assistant.status,
      providerProfileId: value.assistant.provider_profile_id ?? undefined,
      detail: value.assistant.detail ?? undefined,
    },
  };
}

function mapSetupControlResponse(
  value: WireSetupControlResponse,
): SetupControlResponse {
  return {
    operation: value.operation,
    accepted: value.accepted,
    idempotent: value.idempotent,
    operationId: value.operation_id ?? undefined,
    setup: mapSetupStatus(value.setup),
  };
}

export class ApiClient {
  readonly baseUrl: string;
  private readonly tokenSource?: ApiClientOptions["token"];
  private readonly fetchImpl: typeof globalThis.fetch;
  private pendingStore = new PendingRequestStore(ephemeralScope());
  private continuityInitialization?: Promise<ContinuityScope>;
  private readonly continuityListeners = new Set<() => void>();
  private readonly responseAttempts = new WeakMap<Response, PendingRequest>();
  /** Project reads waiting for a retired or starting project worker. */
  readonly projectRuntime = new ProjectRuntimeRecovery((path, signal) => this.probeProjectRuntime(path, signal));
  /** Core project holds for the projects a view is showing (#1232). */
  readonly projectHolds = new ProjectHoldWatch((path, init) => this.request(path, init));

  /** When Core last answered any request; see lastReachableAt(). */
  private lastReachable = 0;

  constructor(options: ApiClientOptions = {}) {
    this.baseUrl = normalizeBaseUrl(options.baseUrl);
    this.tokenSource = options.token;
    const fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.fetchImpl = async (input, init) => {
      const response = await fetchImpl(input, init);
      // Any answer below 500 proves Core is reachable; gateway and overload
      // statuses do not.
      if (response.status < 500) this.lastReachable = Date.now();
      return response;
    };
  }

  /**
   * Epoch milliseconds of the last response Core answered, or 0. Ordinary
   * traffic is reachability evidence, so the connection monitor need not poll.
   */
  lastReachableAt(): number {
    return this.lastReachable;
  }

  /**
   * Cheap reachability probe. Core answers without authentication, a database
   * session or a worker call, so a busy Core is not reported as lost. An older
   * Core without the route answers 404, which still proves it is reachable.
   */
  async liveness(signal?: AbortSignal): Promise<void> {
    const response = await this.fetchImpl(`${this.baseUrl}/health/live`, {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
      signal,
    });
    await response.body?.cancel().catch(() => { /* diagnostic-expected: the status alone answers the probe. */ });
    if (response.status >= 500) throw new Error(`Nebula Core liveness probe returned ${response.status}.`);
  }

  /**
   * Hold (or renew) this view's project lease: an open project view is the
   * demand that brings up an idle project's worker. Keyed by the view's own
   * lease ID, so a replay is a renewal; it is not a saved request.
   */
  async holdProjectView(projectId: string, leaseId: string, signal?: AbortSignal): Promise<ProjectViewLease> {
    const headers = this.authorizeHeaders(new Headers({ Accept: "application/json", "Content-Type": "application/json" }), "PUT");
    const response = await this.fetchImpl(`${this.baseUrl}/engagements/${encodeURIComponent(projectId)}/view-leases/${encodeURIComponent(leaseId)}`, {
      method: "PUT", headers, credentials: "same-origin", body: "{}", signal, cache: "no-store",
    });
    if (!response.ok) throw await responseError(response);
    const value = await response.json() as { lease_id: string; project_id: string; expires_at: string; renew_after_seconds: number; runtime?: { state?: string; reason?: string } };
    const state = value.runtime?.state;
    return {
      leaseId: value.lease_id,
      projectId: value.project_id,
      expiresAt: value.expires_at,
      renewAfterSeconds: Number.isFinite(value.renew_after_seconds) ? value.renew_after_seconds : 30,
      runtime: { state: state === "ready" || state === "held" ? state : "starting", reason: typeof value.runtime?.reason === "string" ? value.runtime.reason : undefined },
    };
  }

  /** Release this view's project lease; expiry is the backstop when this cannot run. */
  async releaseProjectView(projectId: string, leaseId: string): Promise<void> {
    const headers = this.authorizeHeaders(new Headers({ Accept: "application/json" }), "DELETE");
    const response = await this.fetchImpl(`${this.baseUrl}/engagements/${encodeURIComponent(projectId)}/view-leases/${encodeURIComponent(leaseId)}`, {
      method: "DELETE", headers, credentials: "same-origin", keepalive: true,
    });
    if (!response.ok && response.status !== 404) throw await responseError(response);
  }

  /** Repeat one project read without reporting it; only whether its runtime answered matters. */
  private async probeProjectRuntime(path: string, signal: AbortSignal): Promise<ProjectRuntimeProbeResult> {
    const response = await this.fetchImpl(`${this.baseUrl}/${path.replace(/^\//, "")}`, {
      headers: this.authorizeHeaders(new Headers({ Accept: "application/json" })),
      credentials: "same-origin",
      cache: "no-store",
      signal,
    });
    if (response.status !== 503) {
      await response.body?.cancel().catch(() => { /* diagnostic-expected: the probe needs only the status. */ });
      return { answered: true };
    }
    const error = await responseError(response);
    return isProjectRuntimeUnavailable(error)
      ? { answered: false, retryAfterMs: error.retryAfterMs, reason: projectRuntimeReason(error), detail: projectRuntimeDetail(error) }
      : { answered: true };
  }

  getContinuityScope(): ContinuityScope { return this.pendingStore.scope; }

  /** Resolve an authenticated storage namespace; never derive one from a token or URL. */
  initializeContinuity(): Promise<ContinuityScope> {
    // Also when this Core offers no storage identity: the text is on this device either way.
    if (!this.continuityInitialization && typeof indexedDB !== "undefined") void clearStoredPrivateText().catch(error => {
      logCaughtDiagnostic("interface.client.stored_request_text_not_cleared", "Request text saved by an older version could not be cleared from this browser.", error, "continuity-cleanup");
    });
    this.continuityInitialization ??= this.request<RuntimeIdentity>("runtime/identity").then(identity => {
      let scope: ContinuityScope;
      try { scope = identityScope(identity); }
      catch (error) {
        logCaughtDiagnostic("interface.client.continuity_identity_invalid", "Core returned an invalid storage identity. Recovery is limited to this window.", error, "continuity-identity");
        return this.pendingStore.scope;
      }
      this.pendingStore = new PendingRequestStore(scope);
      this.notifyContinuity();
      return scope;
    }).catch(error => {
      if (error instanceof ApiError && [404, 405].includes(error.status)) return this.pendingStore.scope;
      this.continuityInitialization = undefined;
      throw error;
    });
    return this.continuityInitialization;
  }

  subscribeContinuity(listener: () => void): () => void {
    this.continuityListeners.add(listener);
    return () => { this.continuityListeners.delete(listener); };
  }

  private notifyContinuity(): void { this.continuityListeners.forEach(listener => listener()); }

  getPendingRequests(): Promise<PendingRequest[]> { return this.pendingStore.list(); }

  async lookupRuntimeRequest(key: string, signal?: AbortSignal): Promise<RuntimeRequestStatus | undefined> {
    try { return await this.request<RuntimeRequestStatus>(`runtime/requests/lookup?idempotency_key=${encodeURIComponent(key)}`, {signal}); }
    catch (error) { if (error instanceof ApiError && error.status === 404) return undefined; throw error; }
  }

  /**
   * Reopening only reads saved work. It never submits a draft, decision, or resume.
   * Records Core has settled, and records Core never received that are past
   * UNRECEIVED_REQUEST_RETENTION_MS, are cleared; the rest are kept.
   */
  async reconcilePendingRequests(signal?: AbortSignal): Promise<PendingRequest[]> {
    const records = await this.pendingStore.list();
    const settled: string[] = [];
    for (const record of records) {
      if (signal?.aborted) break;
      let status: RuntimeRequestStatus | undefined;
      try {
        status = record.commandId
          ? await this.request<RuntimeRequestStatus>(`runtime/requests/${encodeURIComponent(record.commandId)}`, {signal})
          : await this.lookupRuntimeRequest(record.key, signal);
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
      }
      if (!status) {
        if (record.state !== "sending" && Date.now() - record.createdAt > UNRECEIVED_REQUEST_RETENTION_MS) settled.push(record.key);
        continue;
      }
      if (FINAL_REQUEST_STATES.has(status.state)) { settled.push(record.key); continue; }
      record.commandId = status.command_id;
      record.status = status;
      record.state = "accepted";
      await this.pendingStore.save(record);
    }
    await this.pendingStore.removeAll(settled);
    this.notifyContinuity();
    return this.pendingStore.list();
  }

  async dismissCompletedRequest(key: string): Promise<void> {
    const record = (await this.pendingStore.list()).find(item => item.key === key);
    if (record?.status?.state !== "succeeded") throw new Error("Check this request's outcome before dismissing it.");
    await this.pendingStore.remove(key);
    this.notifyContinuity();
  }

  private async prepareRequest(path: string, method: string, headers: Headers, body?: BodyInit | null): Promise<PendingRequest> {
    const record = await this.pendingStore.prepare(await requestIntent(path, method, headers, body), headers.get("Idempotency-Key") ?? undefined);
    headers.set("Idempotency-Key", record.key);
    this.notifyContinuity();
    return record;
  }

  private async saveReceipt(record: PendingRequest, response: Response, body?: unknown): Promise<void> {
    const id = receiptId(response, body);
    if (!id) return;
    record.commandId = id;
    const state = body && typeof body === "object" ? (body as {state?: string}).state : undefined;
    record.state = state === "uncertain" || state === "failed" ? state : "accepted";
    try { await this.pendingStore.save(record); }
    catch { throw new PendingRequestError("The request was accepted, but its receipt could not be saved. Keep this window open and check saved work.", record); }
    this.notifyContinuity();
  }

  private async resolveReceipt(response: Response, record: PendingRequest, signal?: AbortSignal | null, waitMs = 120_000): Promise<Response> {
    const deadline = Date.now() + waitMs;
    while (true) {
      const body = response.status === 202 || response.status === 409 ? await receiptBody(response) : undefined;
      await this.saveReceipt(record, response, body);
      if (!receiptPending(response, body)) return response;
      if (!record.commandId || Date.now() >= deadline) {
        throw new PendingRequestError("Core has not confirmed this request yet. It was not sent again; check the conversation before retrying.", record);
      }
      await waitForReceipt(response, signal ?? undefined);
      const headers = this.authorizeHeaders(new Headers({Accept: new Headers(record.headers).get("Accept") ?? "application/json"}));
      response = await this.fetchImpl(`${this.baseUrl}/runtime/requests/${encodeURIComponent(record.commandId)}/response`, {
        headers, method: "GET", credentials: "same-origin", signal,
      });
    }
  }

  private async completeRequest(record?: PendingRequest): Promise<void> {
    if (!record) return;
    try { await this.pendingStore.remove(record.key); }
    catch { throw new PendingRequestError("Core completed the request, but its local recovery record could not be cleared. Check saved work before trying again.", record); }
    this.notifyContinuity();
  }

  private async definitiveRejection(response: Response): Promise<boolean> {
    // Core saved this failure as the request's own answer. Sending the same
    // key again only replays it, so a retry must be a new request.
    if (response.status >= 400 && response.headers.get(REQUEST_STATE_HEADER)?.trim().toLowerCase() === "complete") return true;
    if (response.status < 400 || response.status >= 500 || [408, 429].includes(response.status)) return false;
    try {
      const value = await response.clone().json() as {state?: string};
      return value.state !== "uncertain" && value.state !== "failed";
    } catch {
      // diagnostic-expected: an unreadable rejection cannot prove nonacceptance; retain the request identity while send reports the HTTP failure.
      return false;
    }
  }

  storageDashboard(signal?: AbortSignal, options: {offset?: number; limit?: number} = {}): Promise<StorageDashboard> {
    const query = new URLSearchParams();
    if (options.offset !== undefined) query.set("offset", String(options.offset));
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    return this.request<StorageDashboard>(`storage${query.size ? `?${query}` : ""}`, { signal });
  }

  createStorageSource(body: Record<string, unknown>): Promise<{ source: StorageSource; token: string; webhook_url: string }> {
    return this.request("storage/sources", { method: "POST", body: JSON.stringify(body) });
  }

  updateStorageSource(source: StorageSource, changes: Record<string, unknown>): Promise<StorageSource> {
    return this.request(`storage/sources/${encodeURIComponent(source.id)}`, {
      method: "PATCH", body: JSON.stringify({ ...changes, expected_revision: source.revision }),
    });
  }

  rotateStorageSource(source: StorageSource): Promise<{ source: StorageSource; token: string }> {
    return this.request(`storage/sources/${encodeURIComponent(source.id)}/rotate`, {
      method: "POST", body: JSON.stringify({ expected_revision: source.revision }),
    });
  }

  revokeStorageSource(source: StorageSource): Promise<StorageSource> {
    return this.request(`storage/sources/${encodeURIComponent(source.id)}/revoke`, {
      method: "POST", body: JSON.stringify({ expected_revision: source.revision }),
    });
  }

  storageAction(id: string, step: "preview" | "approve" | "reconcile", digest?: string): Promise<StorageAction> {
    return this.request(`storage/actions/${encodeURIComponent(id)}/${step}`, {
      method: "POST", body: JSON.stringify(digest ? { digest } : {}),
    });
  }

  retryStorageDispatch(id: string): Promise<void> {
    return this.request(`storage/dispatches/${encodeURIComponent(id)}/retry`, { method: "POST" });
  }

  openBrowserCompanionStream(sessionId: string, tabId: string): WebSocket {
    const endpoint = new URL(`${this.baseUrl.replace(/\/$/, "")}/browser-companion/${encodeURIComponent(sessionId)}/tabs/${encodeURIComponent(tabId)}/stream`, globalThis.location.origin);
    endpoint.protocol = endpoint.protocol === "https:" ? "wss:" : "ws:";
    const protocols = ["nebula.browser.v1"];
    const token = this.getToken();
    if (token) protocols.push(websocketAuthProtocol(token));
    return new WebSocket(endpoint, protocols);
  }

  getToken(): string | undefined {
    return typeof this.tokenSource === "function"
      ? this.tokenSource()
      : this.tokenSource;
  }

  private authorizeHeaders(headers: Headers, method = "GET"): Headers {
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    if (!["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase())) {
      const csrf = pairedCsrfToken();
      if (csrf) headers.set("X-Nebula-CSRF", csrf);
    }
    return headers;
  }

  completeCode(
    engagementId: string,
    path: string,
    source: string,
    offset: number,
    signal?: AbortSignal,
  ): Promise<CodeCompletionItem[]> {
    return this.request<{ items: CodeCompletionItem[] }>("code/completions", {
      method: "POST",
      signal,
      body: JSON.stringify({ engagement_id: engagementId, path, source, offset }),
    }).then((value) => value.items);
  }

  async request<T>(path: string, init: RequestInit = {}, receiptWaitMs?: number, parse?: (text: string) => unknown): Promise<T> {
    const response = await this.send(path, init, false, receiptWaitMs);
    const value = response.status === 204 ? undefined as T : await this.parseJson<T>(response, init, parse);
    await this.completeRequest(this.responseAttempts.get(response));
    return value;
  }

  async watchWorkChanges(
    onChange: (kind: "work" | "projects") => void,
    onReady: () => void,
    signal: AbortSignal,
  ): Promise<void> {
    const headers = this.authorizeHeaders(new Headers({ Accept: "text/event-stream" }));
    const response = await this.fetchImpl(`${this.baseUrl}/work/events`, {
      headers,
      credentials: "same-origin",
      signal,
    });
    if (!response.ok) throw await responseError(response);
    if (!response.body) throw new Error("Core did not provide a Work event stream.");
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    try {
      while (!signal.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        pending += decoder.decode(value, { stream: true }).replaceAll("\r\n", "\n");
        let end = pending.indexOf("\n\n");
        while (end >= 0) {
          const frame = pending.slice(0, end);
          if (encodedBytes(frame) > 1024 * 1024) throw new Error("The event stream exceeded its safe frame size. Reconnect to read saved work.");
          pending = pending.slice(end + 2);
          const event = frame.split("\n").find((line) => line.startsWith("event: "))?.slice(7);
          if (event === "ready") onReady();
          if (event === "change") {
            const data = frame.split("\n").find((line) => line.startsWith("data: "))?.slice(6);
            const kind = data ? (JSON.parse(data) as { kind?: string }).kind : undefined;
            if (kind === "work" || kind === "projects") onChange(kind);
          }
          end = pending.indexOf("\n\n");
        }
        if (encodedBytes(pending) > 1024 * 1024) throw new Error("The event stream exceeded its safe frame size. Reconnect to read saved work.");
      }
    } finally {
      await reader.cancel().catch(() => { /* diagnostic-expected: a closed stream needs no further cancellation. */ });
    }
  }

  /**
   * A polled read that sends the validator it last received. Core answers
   * 304 Not Modified, with no body, when nothing changed; that resolves to
   * undefined so the caller keeps what it already shows.
   */
  async requestIfChanged<T>(
    path: string,
    etag: string | undefined,
    init: RequestInit = {},
  ): Promise<{ value: T; etag?: string } | undefined> {
    const headers = new Headers(init.headers);
    if (etag) headers.set("If-None-Match", etag);
    const response = await this.send(path, { ...init, headers }, true);
    if (response.status === 304) return undefined;
    const value = response.status === 204 ? undefined as T : await this.parseJson<T>(response, init);
    return { value, etag: response.headers.get("ETag") ?? undefined };
  }

  private async send(path: string, init: RequestInit, acceptNotModified = false, receiptWaitMs?: number): Promise<Response> {
    const headers = new Headers(init.headers);
    if (!headers.has("Accept")) headers.set("Accept", "application/json");
    if (init.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    const method = (init.method ?? "GET").toUpperCase();
    this.authorizeHeaders(headers, method);
    if (!headers.has("X-Nebula-Operation-ID")) {
      headers.set("X-Nebula-Operation-ID", newOperationId());
    }
    const write = !["GET", "HEAD", "OPTIONS"].includes(method);
    const pending = write
      ? await this.prepareRequest(path, method, headers, init.body) : undefined;

    let response: Response;
    // A write to a project whose worker is starting waits for it; the page says so.
    if (write) this.projectRuntime.writeStarted();
    try {
      response = await this.fetchImpl(
        `${this.baseUrl}/${path.replace(/^\//, "")}`,
        {
          ...init,
          headers,
          credentials: "same-origin",
        },
      );
      if (pending) response = await this.resolveReceipt(response, pending, init.signal, receiptWaitMs);
    } catch (error) {
      // A request the interface abandoned (view change, project switch, health
      // deadline) is a cancellation: Core was never shown to be unreachable.
      const cancelled = requestWasCancelled(error, init.signal);
      if (pending) {
        if (!pending.commandId) pending.state = "unconfirmed";
        await this.pendingStore.save(pending);
        this.notifyContinuity();
      }
      void logDiagnostic({
        level: cancelled ? "debug" : "error",
        eventCode: cancelled ? "interface.api.request_cancelled" : "interface.api.transport_failed",
        message: cancelled ? "The interface cancelled a Nebula Core request." : "The interface could not reach Nebula Core.",
        outcome: cancelled ? "cancelled" : "failure",
        stage: "request",
        retryable: !cancelled,
        safeFailureCause: cancelled ? "The caller abandoned the request before it completed." : "The local API transport was unavailable.",
        exception: error,
        metadata: { method: init.method ?? "GET" },
      });
      throw error;
    } finally {
      if (write) this.projectRuntime.writeSettled();
    }

    const read = method === "GET" || method === "HEAD";
    // A write may be what readmits an idle project's worker.
    if (!read) this.projectRuntime.nudge();
    if (!response.ok && !(acceptNotModified && response.status === 304)) {
      const rejected = await this.definitiveRejection(response);
      const error = await responseError(response);
      if (pending && rejected) {
        await this.completeRequest(pending);
      }
      // An idle project's worker has retired, or a readmitted one is starting.
      // The read is repeated when it is back; it is not an operation failure.
      // Core refused work because a project is held: show the hold now.
      if (error.code === "project_held") this.projectHolds.refreshAll();
      const runtimeAway = read && isProjectRuntimeUnavailable(error);
      if (runtimeAway) this.projectRuntime.unavailable(path, error.retryAfterMs, projectRuntimeReason(error), projectRuntimeDetail(error));
      else if (read) this.projectRuntime.answered(path);
      void logDiagnostic({
        level: runtimeAway ? "warning" : response.status >= 500 ? "error" : "warning",
        eventCode: "interface.api.request_failed",
        message: "A user interface API action could not complete.",
        outcome: response.status >= 500 ? "failure" : "denied",
        stage: "response",
        retryable: error.retryable,
        safeFailureCause:
          response.status >= 500
            ? "Nebula Core reported an operation failure."
            : "Nebula Core rejected the request safely.",
        exception: error,
        requestId: error.requestId,
        errorId: error.errorId,
        metadata: {
          method: init.method ?? "GET",
          http_status: response.status,
          code: error.code,
        },
      });
      throw error;
    }
    if (read) this.projectRuntime.answered(path);
    if (pending) this.responseAttempts.set(response, pending);
    return response;
  }

  private async parseJson<T>(response: Response, init: RequestInit, parse?: (text: string) => unknown): Promise<T> {
    try {
      return (parse ? parse(await response.text()) : await response.json()) as T;
    } catch (error) {
      const cancelled = requestWasCancelled(error, init.signal);
      void logDiagnostic({
        level: cancelled ? "debug" : "error",
        eventCode: cancelled ? "interface.api.request_cancelled" : "interface.api.response_parse_failed",
        message: cancelled ? "The interface cancelled a Nebula Core request." : "The interface could not parse a Nebula Core response.",
        outcome: cancelled ? "cancelled" : "failure",
        stage: "response-parse",
        retryable: !cancelled,
        safeFailureCause: cancelled ? "The caller abandoned the request while reading the response." : undefined,
        exception: error,
        metadata: {
          method: init.method ?? "GET",
          http_status: response.status,
        },
      });
      throw error;
    }
  }

  private async requestBlob(path: string, init: RequestInit, receiptWaitMs?: number): Promise<Blob> {
    const response = await this.send(path, init, false, receiptWaitMs);
    const result = await response.blob();
    await this.completeRequest(this.responseAttempts.get(response));
    return result;
  }

  listResourceRelations(
    projectId: string,
    resource?: ResourceRef,
    predicate?: RelationPredicate,
    signal?: AbortSignal,
  ): Promise<ResourceRelation[]> {
    const query = new URLSearchParams();
    if (resource) {
      query.set("resource_kind", resource.kind);
      query.set("resource_id", resource.id);
    }
    if (predicate) query.set("predicate", predicate);
    const suffix = query.size ? `?${query.toString()}` : "";
    return this.request<WireResourceRelation[]>(
      `projects/${encodeURIComponent(projectId)}/relations${suffix}`,
      { signal },
    ).then((items) => items.map(mapResourceRelation));
  }

  resolveResource(ref: ResourceRef, signal?: AbortSignal): Promise<ResourceResolution> {
    return this.request<WireResourceResolution>("resources/resolve", {
      method: "POST",
      signal,
      body: JSON.stringify(wireResourceRef(ref)),
    }).then((value) => ({
      ref: mapResourceRef(value.ref),
      label: value.label,
      state: value.state,
      actualProjectId: value.actual_project_id ?? undefined,
    }));
  }

  resolveResourceActions(
    resources: ResourceRef[],
    deviceId?: string,
    deviceCapabilities: string[] = [],
    signal?: AbortSignal,
  ): Promise<ActionDescriptor[]> {
    return this.request<WireActionDescriptor[]>("actions/resolve", {
      method: "POST",
      signal,
      body: JSON.stringify({
        resources: resources.map(wireResourceRef),
        device_id: deviceId,
        device_capabilities: deviceCapabilities,
      }),
    }).then((items) => items.map(mapActionDescriptor));
  }

  searchResources(request: {
    query: string;
    activeProject?: string;
    scope?: "active" | "all";
    resourceKinds?: ResourceKind[];
    cursor?: string;
    limit?: number;
  }, signal?: AbortSignal): Promise<SearchResponse> {
    const query = new URLSearchParams({ query: request.query, scope: request.scope ?? "active" });
    if (request.activeProject) query.set("active_project", request.activeProject);
    request.resourceKinds?.forEach((kind) => query.append("resource_kind", kind));
    if (request.cursor) query.set("cursor", request.cursor);
    query.set("limit", String(request.limit ?? 30));
    return this.request<WireSearchResponse>(`search?${query.toString()}`, { signal }).then((value) => ({
      items: value.items.map((item) => ({
        ref: mapResourceRef(item.ref), project: item.project, label: item.label,
        description: item.description, snippet: item.snippet, breadcrumb: item.breadcrumb,
        updatedAt: item.updated_at, score: item.score,
        actions: item.actions.map(mapActionDescriptor),
      })),
      nextCursor: value.next_cursor ?? undefined,
      partialIndex: value.partial_index,
    }));
  }

  createResourceRelation(
    projectId: string,
    source: ResourceRef,
    predicate: RelationPredicate,
    target: ResourceRef,
    attribution?: string,
    provenance: Record<string, unknown> = {},
  ): Promise<ResourceRelation> {
    return this.request<WireResourceRelation>(
      `projects/${encodeURIComponent(projectId)}/relations`,
      {
        method: "POST",
        body: JSON.stringify({
          source: wireResourceRef(source),
          predicate,
          target: wireResourceRef(target),
          attribution,
          provenance,
        }),
      },
    ).then(mapResourceRelation);
  }

  setResourceRelations(
    projectId: string,
    source: ResourceRef,
    predicate: RelationPredicate,
    targets: ResourceRef[],
    expectedSourceRevision?: number,
    attribution?: string,
    provenance: Record<string, unknown> = {},
  ): Promise<ResourceRelation[]> {
    return this.request<WireResourceRelation[]>(
      `projects/${encodeURIComponent(projectId)}/relations/set`,
      {
        method: "PUT",
        body: JSON.stringify({
          project_id: projectId,
          source: wireResourceRef(source),
          predicate,
          targets: targets.map(wireResourceRef),
          expected_source_revision: expectedSourceRevision,
          attribution,
          provenance,
        }),
      },
    ).then((items) => items.map(mapResourceRelation));
  }

  deleteResourceRelation(
    projectId: string,
    relationId: string,
    expectedRevision: number,
  ): Promise<void> {
    return this.request<void>(
      `projects/${encodeURIComponent(projectId)}/relations/${encodeURIComponent(relationId)}?expected_revision=${expectedRevision}`,
      { method: "DELETE" },
    );
  }

  createActionIntent(request: {
    projectId: string; resources: ResourceRef[]; actionId: string; requester: string;
    idempotencyKey: string; preferredDeviceId?: string; coreMutationCommitted?: boolean;
    metadata?: Record<string, unknown>;
  }): Promise<ActionIntent> {
    return this.request<WireActionIntent>("action-intents", {
      method: "POST",
      body: JSON.stringify({
        project_id: request.projectId,
        resources: request.resources.map(wireResourceRef),
        action_id: request.actionId,
        requester: request.requester,
        idempotency_key: request.idempotencyKey,
        preferred_device_id: request.preferredDeviceId,
        core_mutation_committed: request.coreMutationCommitted ?? false,
        metadata: request.metadata ?? {},
      }),
    }).then(mapActionIntent);
  }

  listActionIntents(projectId: string): Promise<ActionIntent[]> {
    return this.request<WireActionIntent[]>(
      `action-intents?project_id=${encodeURIComponent(projectId)}`,
    ).then((items) => items.map(mapActionIntent));
  }

  claimActionIntent(intentId: string, deviceId: string, expectedRevision: number): Promise<ActionIntent> {
    return this.request<WireActionIntent>(`action-intents/${encodeURIComponent(intentId)}/claim`, {
      method: "POST",
      body: JSON.stringify({ device_id: deviceId, expected_revision: expectedRevision }),
    }).then(mapActionIntent);
  }

  prepareActionIntent(intentId: string, deviceId: string, expectedRevision: number, preflightSucceeded: boolean, error?: string): Promise<ActionIntent> {
    return this.request<WireActionIntent>(`action-intents/${encodeURIComponent(intentId)}/prepare`, {
      method: "POST",
      body: JSON.stringify({ device_id: deviceId, expected_revision: expectedRevision, preflight_succeeded: preflightSucceeded, error }),
    }).then(mapActionIntent);
  }

  commitActionIntent(intentId: string, expectedRevision: number, coreMutationCommitted = false): Promise<ActionIntent> {
    return this.request<WireActionIntent>(`action-intents/${encodeURIComponent(intentId)}/commit`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: expectedRevision, core_mutation_committed: coreMutationCommitted }),
    }).then(mapActionIntent);
  }

  finishActionIntent(intentId: string, request: {
    deviceId: string; expectedRevision: number; succeeded: boolean;
    receipt?: Record<string, unknown>; resultRefs?: ResourceRef[]; error?: string;
    compensationSucceeded?: boolean;
  }): Promise<ActionIntent> {
    return this.request<WireActionIntent>(`action-intents/${encodeURIComponent(intentId)}/result`, {
      method: "POST",
      body: JSON.stringify({
        device_id: request.deviceId,
        expected_revision: request.expectedRevision,
        succeeded: request.succeeded,
        receipt: request.receipt,
        result_refs: (request.resultRefs ?? []).map(wireResourceRef),
        error: request.error,
        compensation_succeeded: request.compensationSucceeded,
      }),
    }).then(mapActionIntent);
  }

  cancelActionIntent(intentId: string, expectedRevision: number, reason?: string): Promise<ActionIntent> {
    return this.request<WireActionIntent>(`action-intents/${encodeURIComponent(intentId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: expectedRevision, reason }),
    }).then(mapActionIntent);
  }

  createHandoff(request: {
    projectId: string;
    sourceRefs?: ResourceRef[];
    actionId: string;
    targetRef?: ResourceRef;
    originDeviceId: string;
    sourceHashes?: Record<string, string>;
    sourceLabels?: Record<string, string>;
    transient?: boolean;
  }): Promise<HandoffEnvelope> {
    return this.request<WireHandoffEnvelope>("handoffs", {
      method: "POST",
      body: JSON.stringify({
        project_id: request.projectId,
        source_refs: (request.sourceRefs ?? []).map(wireResourceRef),
        action_id: request.actionId,
        target_ref: request.targetRef ? wireResourceRef(request.targetRef) : undefined,
        origin_device_id: request.originDeviceId,
        source_hashes: request.sourceHashes ?? {},
        source_labels: request.sourceLabels ?? {},
        transient: request.transient ?? false,
      }),
    }).then(mapHandoffEnvelope);
  }

  listHandoffs(projectId: string, signal?: AbortSignal): Promise<HandoffEnvelope[]> {
    return this.request<WireHandoffEnvelope[]>(
      `handoffs?project_id=${encodeURIComponent(projectId)}`,
      { signal },
    ).then((items) => items.map(mapHandoffEnvelope));
  }

  resolveHandoff(handoffId: string, deviceId?: string, signal?: AbortSignal): Promise<HandoffResolution> {
    const query = deviceId ? `?device_id=${encodeURIComponent(deviceId)}` : "";
    return this.request<{
      envelope: WireHandoffEnvelope;
      sources: Array<{ ref: WireResourceRef; state: HandoffResolution["sources"][number]["state"]; label: string }>;
      recovery: HandoffResolution["recovery"];
    }>(`handoffs/${encodeURIComponent(handoffId)}${query}`, { signal }).then((value) => ({
      envelope: mapHandoffEnvelope(value.envelope),
      sources: value.sources.map((item) => ({ ...item, ref: mapResourceRef(item.ref) })),
      recovery: value.recovery,
    }));
  }

  consumeHandoff(handoffId: string, expectedRevision: number, deviceId: string, idempotencyKey: string): Promise<HandoffEnvelope> {
    return this.request<WireHandoffEnvelope>(`handoffs/${encodeURIComponent(handoffId)}/consume`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: expectedRevision, device_id: deviceId, idempotency_key: idempotencyKey }),
    }).then(mapHandoffEnvelope);
  }

  cancelHandoff(handoffId: string, expectedRevision: number): Promise<HandoffEnvelope> {
    return this.request<WireHandoffEnvelope>(`handoffs/${encodeURIComponent(handoffId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ expected_revision: expectedRevision }),
    }).then(mapHandoffEnvelope);
  }

  /** Core's in-memory timings: slowest operations and recent slow ones. */
  performanceSnapshot(signal?: AbortSignal): Promise<PerformanceSnapshot> {
    return this.request<unknown>("diagnostics/performance", { signal }).then(mapPerformanceSnapshot);
  }

  /** p50/p95/max of each part of the newest finished chat turns. */
  turnTimingSummary(limit = 50, signal?: AbortSignal): Promise<TurnTimingSummary> {
    return this.request<unknown>(`diagnostics/performance/turns?limit=${encodeURIComponent(String(limit))}`, { signal }).then(mapTurnTimingSummary);
  }

  /** Where the turn that wrote this answer spent its time. */
  chatMessageTiming(sessionId: string, messageId: string, signal?: AbortSignal): Promise<TurnTiming> {
    return this.request<unknown>(
      `chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/timing`,
      { signal },
    ).then(mapTurnTiming);
  }

  diagnosticsSettings(signal?: AbortSignal): Promise<DiagnosticSettings> {
    return this.request<DiagnosticSettings>("diagnostics/settings", { signal });
  }

  updateDiagnosticsSettings(
    settings: DiagnosticSettings,
    expected?: DiagnosticSettings,
    signal?: AbortSignal,
  ): Promise<DiagnosticSettings> {
    return this.request<DiagnosticSettings>("diagnostics/settings", {
      method: "PUT",
      body: JSON.stringify({ ...settings, expected }),
      signal,
    });
  }

  diagnosticsFiles(
    signal?: AbortSignal,
  ): Promise<{ files: DiagnosticFile[]; health: DiagnosticStatus }> {
    return this.request<{ files: DiagnosticFile[]; health: DiagnosticStatus }>(
      "diagnostics/files",
      { signal },
    );
  }

  diagnosticErrors(
    feature?: string,
    after?: string,
    limit = 100,
    signal?: AbortSignal,
  ): Promise<DiagnosticRecord[]> {
    const parameters = new URLSearchParams({ limit: String(limit) });
    if (feature) parameters.set("feature", feature);
    if (after) parameters.set("after", after);
    return this.request<{ errors: DiagnosticRecord[] }>(
      `diagnostics/errors?${parameters}`,
      { signal },
    ).then((result) => result.errors);
  }

  resolveDiagnosticIncidents(
    records: DiagnosticRecord[],
    signal?: AbortSignal,
  ): Promise<DiagnosticIncident[]> {
    return this.request<DiagnosticIncident[]>("diagnostics/incidents/resolve", {
      method: "POST",
      body: JSON.stringify({ records }),
      signal,
    });
  }

  diagnosticIncident(
    errorId: string,
    signal?: AbortSignal,
  ): Promise<DiagnosticIncident> {
    return this.request<DiagnosticIncident>(
      `diagnostics/incidents/${encodeURIComponent(errorId)}`,
      { signal },
    );
  }

  runDiagnosticAction(
    errorId: string,
    actionId: string,
    confirmed: boolean,
    signal?: AbortSignal,
  ): Promise<DiagnosticActionResult> {
    return this.request<DiagnosticActionResult>(
      `diagnostics/incidents/${encodeURIComponent(errorId)}/actions/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        body: JSON.stringify({ confirmed, operator_id: "local-operator" }),
        signal,
      },
    );
  }

  diagnosticSensitiveDetail(
    errorId: string,
    action: "reveal" | "copy",
    signal?: AbortSignal,
  ): Promise<{ error_id: string; action: "reveal" | "copy"; detail: string }> {
    return this.request(
      `diagnostics/incidents/${encodeURIComponent(errorId)}/sensitive-detail`,
      {
        method: "POST",
        body: JSON.stringify({
          confirmed: true,
          action,
          operator_id: "local-operator",
        }),
        signal,
      },
    );
  }

  async exportDiagnostics(signal?: AbortSignal): Promise<Blob> {
    const headers = new Headers({
      Accept: "application/zip",
      "X-Nebula-Operation-ID": newOperationId(),
    });
    return this.requestBlob("diagnostics/export", {method: "POST", headers, signal});
  }

  private async listAll<T>(
    resource: string,
    signal?: AbortSignal,
    engagementId?: string,
  ): Promise<T[]> {
    const items: T[] = [];
    let offset = 0;
    while (true) {
      const path = engagementId
        ? `${resource}?${engagementQuery(engagementId, offset)}`
        : globalListPath(resource, offset);
      const batch = await this.request<T[]>(path, { signal });
      items.push(...batch);
      if (batch.length < MAX_LIST_LIMIT) return items;
      offset += batch.length;
    }
  }

  health(signal?: AbortSignal): Promise<HealthResponse> {
    return this.request<
      Partial<HealthResponse> & {
        api_version?: string;
        dialect?: string;
        api_ready?: boolean;
        api_state?: "ready" | "not_responding" | "unavailable";
        api_admission?: "held" | "stopping" | "starting" | null;
        recovery_path?: string;
        container_terminal?: "configured" | "unavailable";
        diagnostics?: { degraded?: boolean; browser_event_ingress?: "enabled" | "disabled" };
      }
    >("health", { signal }).then((health) => ({
      status: health.status === "degraded" ? "degraded" : "ok",
      version: health.version ?? health.api_version ?? "unknown",
      commit: health.commit,
      mode:
        health.mode ??
        (health.dialect?.startsWith("postgres") ? "team" : "local"),
      runner: health.runner ?? "unavailable",
      containerTerminal: health.container_terminal ?? "unavailable",
      diagnosticsDegraded: health.diagnostics?.degraded === true,
      browserDiagnosticIngress: health.diagnostics?.browser_event_ingress ?? "disabled",
      // The recovery screen is for held API admission. A promoted API worker
      // that is not answering keeps the workspace and its reconnect handling.
      apiReady: health.api_state === undefined ? health.api_ready : health.api_state !== "unavailable",
      apiState: health.api_state,
      apiAdmission: health.api_admission ?? undefined,
      recoveryPath: health.recovery_path,
    }));
  }

  setupStatus(signal?: AbortSignal, projectId?: string): Promise<SetupStatus> {
    const query = projectId === undefined ? "" : `?${new URLSearchParams({project_id: projectId})}`;
    return this.request<WireSetupStatus>(`setup/status${query}`, { signal }).then(value => {
      const status = mapSetupStatus(value);
      if (projectId !== undefined && status.terminal.imagePreparation.projectId
        && status.terminal.imagePreparation.projectId !== projectId) {
        throw new Error("Core returned image preparation for another Project. Refresh this Project's setup before continuing.");
      }
      return status;
    });
  }

  refreshSetupRuntime(signal?: AbortSignal): Promise<SetupStatus> {
    return this.request<WireSetupStatus>("setup/runtime/refresh", {
      method: "POST",
      signal,
    }).then(mapSetupStatus);
  }

  selectSetupRuntime(
    candidateId: string,
    signal?: AbortSignal,
  ): Promise<SetupControlResponse> {
    return this.request<WireSetupControlResponse>("setup/runtime/select", {
      method: "POST",
      body: JSON.stringify({ candidate_id: candidateId }),
      signal,
    }).then(mapSetupControlResponse);
  }

  prepareSetupImage(
    projectId?: string,
    signal?: AbortSignal,
  ): Promise<SetupControlResponse> {
    return this.setupImageOperation("prepare", projectId, signal);
  }

  retrySetupImage(
    projectId?: string,
    signal?: AbortSignal,
  ): Promise<SetupControlResponse> {
    return this.setupImageOperation("retry", projectId, signal);
  }

  cancelSetupImage(
    operationId: string,
    projectId: string,
    signal?: AbortSignal,
  ): Promise<SetupControlResponse> {
    return this.request<WireSetupControlResponse>("setup/image/cancel", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, operation_id: operationId }),
      signal,
    }).then(mapSetupControlResponse);
  }

  private setupImageOperation(
    operation: "prepare" | "retry",
    projectId?: string,
    signal?: AbortSignal,
  ): Promise<SetupControlResponse> {
    return this.request<WireSetupControlResponse>(`setup/image/${operation}`, {
      method: "POST",
      body: JSON.stringify(projectId ? { project_id: projectId } : {}),
      signal,
    }).then(mapSetupControlResponse);
  }

  /** Whether the OS vault can take a secret now; a locked vault cannot. */
  async credentialVaultStatus(signal?: AbortSignal): Promise<import("./types").CredentialVaultStatus> {
    const value = await this.request<Record<string, unknown>>("credentials/vault", { signal });
    const state = mapVaultState(value.state);
    return { state, available: state === "available" };
  }

  createCredential(
    secret: string,
    persistence: "vault" | "store" | "session" = "vault",
  ): Promise<CredentialStatus> {
    return this.request<{
      reference: string;
      persistence: CredentialStatus["persistence"];
      available: boolean;
      state: CredentialStatus["state"];
    }>("credentials", {
      method: "POST",
      body: JSON.stringify({ secret, persistence }),
    });
  }

  credentialStatus(
    reference: string,
    signal?: AbortSignal,
  ): Promise<CredentialStatus> {
    return this.request<CredentialStatus>(
      `credentials/${encodeURIComponent(reference)}/status`,
      { signal },
    );
  }

  async deleteCredential(reference: string): Promise<void> {
    await this.request<void>(`credentials/${encodeURIComponent(reference)}`, {
      method: "DELETE",
    });
  }

  listEngagements(signal?: AbortSignal): Promise<Page<EngagementSummary>> {
    return this.listAll<WireEngagement>("engagements", signal).then((items) =>
      page(items.map(mapEngagement)),
    );
  }

  getEngagementAssistantDefaults(id: string, signal?: AbortSignal): Promise<AssistantDefaults> {
    return this.request<WireAssistantDefaults>(`engagements/${encodeURIComponent(id)}/assistant-defaults`, { signal }).then(mapAssistantDefaults);
  }

  updateEngagementAssistantDefaults(id: string, changes: Partial<AssistantDefaults>): Promise<AssistantDefaults> {
    const wireChanges = Object.fromEntries(
      Object.entries(changes).map(([key, value]) => [assistantDefaultWireKeys[key as keyof AssistantDefaults], value]),
    );
    return this.request<WireAssistantDefaults>(`engagements/${encodeURIComponent(id)}/assistant-defaults`, {
      method: "PATCH",
      body: JSON.stringify({ changes: wireChanges }),
    }).then(mapAssistantDefaults);
  }

  getProjectLifecycle(id: string): Promise<{ id: string; name: string; status: EngagementSummary["status"]; revision: number; workspacePath?: string }> {
    return this.request<WireEngagement>(`engagements/${encodeURIComponent(id)}`).then(({ id: projectId, name, status, revision, workspace_path }) => ({
      id: projectId, name, status, revision, workspacePath: workspace_path ?? undefined,
    }));
  }

  relinkProjectWorkspace(id: string, path: string, expectedRevision: number): Promise<{ id: string; revision: number; workspacePath?: string }> {
    return this.request<WireEngagement>(`engagements/${encodeURIComponent(id)}/workspace/relink`, {
      method: "POST",
      body: JSON.stringify({ path, expected_revision: expectedRevision }),
    }).then(({ id: projectId, revision, workspace_path }) => ({
      id: projectId, revision, workspacePath: workspace_path ?? undefined,
    }));
  }

  async renameEngagementAtRevision(id: string, name: string, expectedRevision: number): Promise<EngagementSummary> {
    const saved = await this.request<WireEngagement>(`engagements/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ changes: { name }, expected_revision: expectedRevision }),
    });
    return mapEngagement(saved);
  }

  async deleteArchivedEngagement(id: string, expectedRevision?: number): Promise<void> {
    const path = `engagements/${encodeURIComponent(id)}`;
    try {
      const current = await this.request<WireEngagement>(path);
      if (current.status !== "archived") throw new Error("Archive the project before deleting it.");
      if (expectedRevision !== undefined && current.revision !== expectedRevision) throw new Error("Project changed. Read it again before deleting.");
      await this.request<void>(path, { method: "DELETE", headers: { "If-Match": String(current.revision) } });
    } catch (error) {
      // Another device, or a saved delete whose response was lost, already removed it.
      if (!(error instanceof ApiError && error.status === 404 && expectedRevision === undefined)) throw error;
    }
  }

  async setEngagementArchived(id: string, archived: boolean, expectedRevision?: number): Promise<EngagementSummary> {
    const path = `engagements/${encodeURIComponent(id)}`;
    const current = await this.request<WireEngagement>(path);
    if (expectedRevision !== undefined && current.revision !== expectedRevision) throw new Error("Project changed. Read it again before changing archive state.");
    if (current.status === (archived ? "archived" : "active")) return mapEngagement(current);
    return mapEngagement(await this.request<WireEngagement>(path, {
      method: "PATCH",
      body: JSON.stringify({ changes: { status: archived ? "archived" : "active" }, expected_revision: current.revision }),
    }));
  }

  /** Mark a whole project high or normal priority; every chat in it inherits it. */
  async setEngagementPriority(id: string, priority: "high" | "normal"): Promise<EngagementSummary> {
    return mapEngagement(await this.request<WireEngagement>(`engagements/${encodeURIComponent(id)}/priority`, {
      method: "PUT",
      body: JSON.stringify({ priority }),
    }));
  }

  createEngagement(body: EngagementCreateRequest): Promise<EngagementSummary> {
    return this.request<WireEngagement>("engagements", {
      method: "POST",
      body: JSON.stringify({
        name: body.name.trim(),
        description: body.description ?? "",
        client_name: body.clientName || null,
        status: body.status ?? "draft",
        tags: body.tags ?? [],
        workspace_path: body.workspacePath?.trim() || null,
        host_access_acknowledged: body.hostAccessAcknowledged === true,
        request_id: body.requestId ?? null,
        metadata: {},
      }),
    }).then(mapEngagement);
  }

  listOperatorProfiles(signal?: AbortSignal): Promise<OperatorProfile[]> {
    return this.request<WireOperatorProfile[]>("operator-profiles", {
      signal,
    }).then((items) => items.map(mapOperatorProfile));
  }

  getActiveOperatorProfile(signal?: AbortSignal): Promise<OperatorProfile> {
    return this.request<WireOperatorProfile>("operator-profiles/active", {
      signal,
    }).then(mapOperatorProfile);
  }

  createOperatorProfile(
    body: OperatorProfileCreateRequest,
  ): Promise<OperatorProfile> {
    return this.request<WireOperatorProfile>("operator-profiles", {
      method: "POST",
      body: JSON.stringify({
        display_name: body.displayName,
        email: body.email || null,
        role: body.role || null,
        metadata: body.metadata ?? {},
      }),
    }).then(mapOperatorProfile);
  }

  updateOperatorProfile(
    id: string,
    body: OperatorProfileUpdateRequest,
  ): Promise<OperatorProfile> {
    return this.request<WireOperatorProfile>(
      `operator-profiles/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          ...(body.displayName === undefined
            ? {}
            : { display_name: body.displayName }),
          ...(body.email === undefined ? {} : { email: body.email || null }),
          ...(body.role === undefined ? {} : { role: body.role || null }),
          ...(body.metadata === undefined ? {} : { metadata: body.metadata }),
          expected_revision: body.expectedRevision,
        }),
      },
    ).then(mapOperatorProfile);
  }

  activateOperatorProfile(
    id: string,
    expectedRevision?: number,
  ): Promise<OperatorProfile> {
    return this.request<WireOperatorProfile>(
      `operator-profiles/${encodeURIComponent(id)}/activate`,
      {
        method: "POST",
        body: JSON.stringify({ expected_revision: expectedRevision }),
      },
    ).then(mapOperatorProfile);
  }

  async deleteOperatorProfile(
    id: string,
    expectedRevision?: number,
  ): Promise<void> {
    const headers = new Headers();
    if (expectedRevision !== undefined)
      headers.set("If-Match", String(expectedRevision));
    await this.request<void>(`operator-profiles/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers,
    });
  }

  listRuns(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<AgentRunSummary>> {
    return this.listAll<WireAgentRun>("runs", signal, engagementId).then(
      (items) => page(items.map(mapRun)),
    );
  }

  createMission(body: MissionCreateRequest): Promise<AgentRunSummary> {
    return this.request<WireAgentRun>("missions", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        name: body.name,
        objective: body.objective,
        backend: body.backend ?? "native",
        provider_id: body.providerId,
        harness_profile_id: body.harnessProfileId,
        harness_session_id: body.harnessSessionId,
        mcp_server_ids: body.mcpServerIds ?? [],
        allow_subagents: body.allowSubagents === true,
        subagent_provider_id: body.subagentProviderId,
        subagent_model: body.subagentModel,
        model: body.model,
        harness_reasoning_effort: body.harnessReasoningEffort,
        harness_service_tier: body.harnessServiceTier,
        stages: body.stages ?? [],
        scheduled_for: body.scheduledFor,
        repeat_interval_seconds: body.repeatIntervalSeconds,
        max_duration_seconds: body.maxDurationSeconds,
        max_tokens: body.maxTokens,
        max_cost_usd: body.maxCostUsd,
        max_retries: body.maxRetries,
        max_tool_calls: body.maxToolCalls,
        max_artifact_queries: body.maxArtifactQueries,
        max_concurrency: body.maxConcurrency ?? 1,
        allow_cloud_tool_results: body.allowCloudToolResults === true,
        ...(body.browserAutonomy
          ? {
              browser_autonomy: {
                session_id: body.browserAutonomy.sessionId,
                targets: body.browserAutonomy.targets,
                allowed_risk_classes: body.browserAutonomy.allowedRiskClasses ?? ["passive", "network_action", "credential_use"],
                credential_refs: body.browserAutonomy.credentialRefs ?? [],
                duration_seconds: body.browserAutonomy.durationSeconds ?? 1800,
                max_commands: body.browserAutonomy.maxCommands ?? 100,
                max_requests: body.browserAutonomy.maxRequests ?? 1000,
                max_body_bytes: body.browserAutonomy.maxBodyBytes ?? 1048576,
              },
            }
          : {}),
      }),
    }).then(mapRun);
  }

  retryMission(id: string, allowCloudToolResults = false): Promise<AgentRunSummary> {
    return this.request<WireAgentRun>(`runs/${encodeURIComponent(id)}/retry`, {
      method: "POST",
      body: JSON.stringify({ allow_cloud_tool_results: allowCloudToolResults }),
    }).then(mapRun);
  }

  reconcileMissionEffect(
    id: string,
    body: { expectedRevision: number; toolCallId: string; outcome: "complete" | "failed"; detail: string },
  ): Promise<AgentRunSummary> {
    return this.request<WireAgentRun>(`runs/${encodeURIComponent(id)}/reconcile-effect`, {
      method: "POST",
      body: JSON.stringify({
        expected_revision: body.expectedRevision,
        tool_call_id: body.toolCallId,
        outcome: body.outcome,
        detail: body.detail,
      }),
    }).then(mapRun);
  }

  steerRun(id: string, text: string): Promise<void> {
    return this.request<void>(`runs/${encodeURIComponent(id)}/steer`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
  }

  discussRun(id: string): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `runs/${encodeURIComponent(id)}/discuss`,
      {
        method: "POST",
      },
    ).then(mapChatSession);
  }

  continueChatAsMission(
    sessionId: string,
    body: {
      objective?: string;
      maxDurationSeconds?: number | null;
      maxTokens?: number | null;
      maxCostUsd?: number | null;
      maxToolCalls?: number | null;
      allowCloudToolResults?: boolean;
    } = {},
  ): Promise<AgentRunSummary> {
    return this.request<WireAgentRun>(
      `chat/sessions/${encodeURIComponent(sessionId)}/continue-as-mission`,
      {
        method: "POST",
        body: JSON.stringify({
          objective: body.objective,
          max_duration_seconds: body.maxDurationSeconds,
          max_tokens: body.maxTokens,
          max_cost_usd: body.maxCostUsd,
          max_tool_calls: body.maxToolCalls,
          allow_cloud_tool_results: body.allowCloudToolResults === true,
        }),
      },
    ).then(mapRun);
  }

  listHarnesses(signal?: AbortSignal): Promise<HarnessProfile[]> {
    return this.listAll<WireHarnessProfile>("harnesses", signal).then((items) =>
      items
        .map(mapHarnessProfile)
        .filter((profile) => profile.kind === "codex_app_server" || profile.kind === "grok_acp" || profile.kind === "claude_agent_sdk"),
    );
  }

  getHarness(id: string, signal?: AbortSignal): Promise<HarnessProfile> {
    return this.request<WireHarnessProfile>(`harnesses/${encodeURIComponent(id)}`, {signal}).then(mapHarnessProfile);
  }

  createHarness(body: Record<string, unknown>): Promise<HarnessProfile> {
    return this.request<WireHarnessProfile>("harnesses", {
      method: "POST",
      body: JSON.stringify(body),
    }).then(mapHarnessProfile);
  }

  updateHarness(
    id: string,
    changes: Record<string, unknown>,
    expectedRevision: number,
  ): Promise<HarnessProfile> {
    return this.request<WireHarnessProfile>(
      `harnesses/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ changes, expected_revision: expectedRevision }),
      },
    ).then(mapHarnessProfile);
  }

  /** Record or revoke standing consent for sending tool results to a harness. */
  setHarnessToolResultSharing(
    profile: HarnessProfile,
    always: boolean,
  ): Promise<HarnessProfile> {
    return this.updateHarness(
      profile.id,
      {
        privacy: {
          local_only: profile.localOnly,
          permits_sensitive_data: profile.permitsSensitiveData,
          auto_share_tool_results: profile.permitsSensitiveData && always,
        },
      },
      profile.revision,
    );
  }

  checkHarness(id: string): Promise<HarnessProfile> {
    return this.request<Record<string, unknown>>(
      `harnesses/${encodeURIComponent(id)}/health`,
      {
        method: "POST",
      },
    )
      .then(() =>
        this.request<WireHarnessProfile>(`harnesses/${encodeURIComponent(id)}`),
      )
      .then(mapHarnessProfile);
  }

  testHarnessTurn(id: string): Promise<HarnessProfile> {
    return this.request<Record<string, unknown>>(
      `harnesses/${encodeURIComponent(id)}/test-turn`, { method: "POST" },
    ).then(() => this.request<WireHarnessProfile>(`harnesses/${encodeURIComponent(id)}`))
      .then(mapHarnessProfile);
  }

  listHarnessSkills(
    id: string,
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<HarnessSkillSummary[]> {
    return this.request<Array<{ name: string; path: string; source: "project" | "installed" }>>(
      `harnesses/${encodeURIComponent(id)}/skills?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    );
  }

  listSkills(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<HarnessSkillSummary[]> {
    return this.request<Array<{ name: string; path: string; source: "project" | "installed"; root: string }>>(
      `skills?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    );
  }

  listNativeHooks(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<NativeHookDescriptor[]> {
    return this.request<Array<{
      id: string;
      source: "project";
      path: string;
      manifest: {
        version: 1;
        name: string;
        description: string;
        events: string[];
        timeout_seconds: number;
        side_effects: "none" | "workspace" | "external";
        failure_policy: "continue" | "block";
      };
    }>>(`hooks?engagement_id=${encodeURIComponent(engagementId)}`, { signal }).then(
      items => items.map(item => ({
        id: item.id,
        source: item.source,
        path: item.path,
        manifest: {
          version: item.manifest.version,
          name: item.manifest.name,
          description: item.manifest.description,
          events: item.manifest.events,
          timeoutSeconds: item.manifest.timeout_seconds,
          sideEffects: item.manifest.side_effects,
          failurePolicy: item.manifest.failure_policy,
        },
      })),
    );
  }

  listGuideProgress(signal?: AbortSignal): Promise<GuideProgress[]> {
    return this.request<WireGuideProgress[]>("guides/progress", { signal }).then(items => items.map(mapGuideProgress));
  }

  saveGuideProgress(
    guideId: string,
    value: { status: GuideProgressStatus; stepIndex: number; expectedRevision: number },
  ): Promise<GuideProgress> {
    return this.request<WireGuideProgress>(`guides/progress/${encodeURIComponent(guideId)}`, {
      method: "PUT",
      body: JSON.stringify({ status: value.status, step_index: value.stepIndex, expected_revision: value.expectedRevision }),
    }).then(mapGuideProgress);
  }

  async resetGuideProgress(guideId: string): Promise<void> {
    await this.request<void>(`guides/progress/${encodeURIComponent(guideId)}`, { method: "DELETE" });
  }

  createGuideStarterFiles(engagementId: string, kind: GuideStarterKind, name = ""): Promise<GuideStarterFiles> {
    return this.request<GuideStarterFiles>("guides/starter-files", {
      method: "POST",
      body: JSON.stringify({ engagement_id: engagementId, kind, name }),
    });
  }

  getProjectInstructionsStatus(engagementId: string, signal?: AbortSignal): Promise<ProjectInstructionsStatus> {
    return this.request<{ filename: string; present: boolean; size_bytes: number; truncated: boolean; limit_bytes: number; error?: string | null }>(
      `project-instructions?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    ).then(value => ({
      filename: value.filename,
      present: value.present,
      sizeBytes: value.size_bytes,
      truncated: value.truncated,
      limitBytes: value.limit_bytes,
      error: value.error ?? undefined,
    }));
  }

  getSkillCatalog(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<SkillCatalogInfo> {
    return this.request<{ project_root: string; managed_root: string }>(
      `skills/catalog?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    ).then((value) => ({
      projectRoot: value.project_root,
      managedRoot: value.managed_root,
    }));
  }

  async deleteHarness(id: string, expectedRevision: number): Promise<void> {
    await this.request<void>(`harnesses/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "If-Match": String(expectedRevision) },
    });
  }

  listHarnessSessions(
    engagementId?: string,
    signal?: AbortSignal,
  ): Promise<HarnessSessionSummary[]> {
    return this.listAll<WireHarnessSession>(
      "harness-sessions",
      signal,
      engagementId,
    ).then((items) => items.map(mapHarnessSession));
  }

  listExternalHarnessSessions(
    id: string,
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ExternalHarnessSessionSummary[]> {
    return this.request<Array<{
      external_session_id: string;
      display_name: string;
      model?: string | null;
      updated_at?: string | null;
      internal_session_id?: string | null;
    }>>(
      `harnesses/${encodeURIComponent(id)}/external-sessions?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    ).then(items => items.map(item => ({
      externalSessionId: item.external_session_id,
      displayName: item.display_name,
      model: item.model ?? undefined,
      updatedAt: item.updated_at ?? undefined,
      internalSessionId: item.internal_session_id ?? undefined,
    })));
  }

  importExternalHarnessSession(
    id: string,
    body: {
      engagementId: string;
      externalSessionId: string;
      displayName: string;
      model?: string;
    },
  ): Promise<HarnessSessionSummary> {
    return this.request<WireHarnessSession>(
      `harnesses/${encodeURIComponent(id)}/external-sessions/import`,
      {
        method: "POST",
        body: JSON.stringify({
          engagement_id: body.engagementId,
          external_session_id: body.externalSessionId,
          display_name: body.displayName,
          model: body.model,
        }),
      },
    ).then(mapHarnessSession);
  }

  getHarnessSessionActivity(
    id: string,
    signal?: AbortSignal,
  ): Promise<HarnessSessionActivity> {
    return this.request<WireHarnessSessionActivity>(
      `harness-sessions/${encodeURIComponent(id)}/activity`,
      { signal },
    ).then(mapHarnessSessionActivity);
  }

  getHarnessTurnEvents(
    id: string,
    after = 0,
    signal?: AbortSignal,
    limit = 10_000,
  ): Promise<HarnessActivityEventPage> {
    return this.request<WireHarnessActivityEventPage>(
      `harness-turns/${encodeURIComponent(id)}/events?after=${after}&limit=${limit}`,
      { signal },
    ).then((value) => ({
      events: value.events.map(mapHarnessActivityEvent),
      nextSequence: value.next_sequence,
    }));
  }

  getHarnessTurn(id: string, signal?: AbortSignal): Promise<HarnessTurnDetail> {
    return this.request<WireHarnessTurn>(
      `harness-turns/${encodeURIComponent(id)}`,
      { signal },
    ).then((value) => ({
      id: value.id,
      status: value.status,
      origin: value.origin,
      harnessSessionId: value.harness_session_id,
      chatSessionId: value.chat_session_id ?? undefined,
      runId: value.run_id ?? undefined,
      error: value.error ?? undefined,
      response: value.response ?? undefined,
      retryOfTurnId:
        typeof value.metadata?.retry_of_turn_id === "string"
          ? value.metadata.retry_of_turn_id
          : undefined,
    }));
  }

  followHarnessTurnEvents(
    id: string,
    after: number,
    onEvent: (event: HarnessActivityEvent) => void,
    onComplete?: () => void,
    onError?: (error: Error) => void,
    onConnection?: (state: "connected" | "reconnecting") => void,
  ): () => void {
    let cursor = after;
    let socket: WebSocket | undefined;
    let stopped = false;
    let attempts = 0;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    let recovery: AbortController | undefined;
    const closeSocket = () => {
      clearTimeout(watchdog);
      const previous = socket;
      socket = undefined;
      previous?.close(1000, "viewer detached");
    };
    const detach = () => { stopped = true; recovery?.abort(); closeSocket(); };
    const fail = (error: Error) => { detach(); onError?.(error); };
    const retry = () => {
      if (stopped || recovery) return;
      closeSocket();
      // Keep reconnecting while the viewer is attached: Core owns the turn,
      // and a long outage (a deployment, a busy worker) must not end the view.
      onConnection?.("reconnecting");
      recovery = new AbortController();
      void waitForChatReconnect(attempts++, recovery.signal).then(() => {
        recovery = undefined;
        if (!stopped) connect();
      }).catch(() => { /* diagnostic-expected: viewer detachment cancels recovery. */ });
    };
    const touch = () => { clearTimeout(watchdog); watchdog = setTimeout(retry, 45_000); };
    const connect = () => {
      if (stopped) return;
      const endpoint = new URL(`${this.baseUrl.replace(/\/$/, "")}/harness-turns/${encodeURIComponent(id)}/events/ws`, globalThis.location?.origin ?? "http://127.0.0.1");
      endpoint.protocol = endpoint.protocol === "https:" ? "wss:" : "ws:";
      endpoint.searchParams.set("after", String(cursor));
      const protocols = ["nebula.harness-activity.v1"];
      const token = this.getToken();
      if (token) protocols.push(websocketAuthProtocol(token));
      let current: WebSocket;
      try { current = new WebSocket(endpoint, protocols); }
      catch { /* diagnostic-expected: constructor failure enters bounded viewer recovery. */ retry(); return; }
      socket = current;
      touch();
      current.addEventListener("open", () => { if (socket === current && !stopped) onConnection?.("connected"); });
      current.addEventListener("message", message => {
        if (socket !== current || stopped) return;
        touch();
        try {
          const frame = JSON.parse(String(message.data)) as {kind?: string; event?: WireChatStreamEvent};
          if (frame.kind === "event" && frame.event) {
            const event = mapHarnessActivityEvent(frame.event);
            if (event.sequence !== undefined && event.sequence <= cursor) return;
            onEvent(event);
            cursor = Math.max(cursor, event.sequence ?? cursor);
            attempts = 0;
          } else if (frame.kind === "heartbeat") {
            attempts = 0;
          } else if (frame.kind === "complete") {
            detach();
            onComplete?.();
          }
        } catch (error) { /* diagnostic-expected: fail delivers this protocol error to the viewer and detaches. */ fail(error instanceof Error ? error : new Error("Malformed harness activity frame")); }
      });
      // close is authoritative (including clean closures before a complete frame).
      // error alone can precede an auth close; the watchdog covers a missing close.
      current.addEventListener("error", () => { if (socket === current && !stopped) onConnection?.("reconnecting"); });
      current.addEventListener("close", event => {
        if (socket !== current || stopped) return;
        if ([4401, 4403, 4404].includes(event.code)) { fail(new Error(event.reason || "Harness activity access is unavailable. Reconnect to Core or reload this conversation.")); return; }
        retry();
      });
    };
    connect();
    return detach;
  }

  listHarnessInteractions(
    id: string,
    signal?: AbortSignal,
  ): Promise<HarnessInteraction[]> {
    return this.request<WireHarnessInteraction[]>(
      `harness-turns/${encodeURIComponent(id)}/interactions`,
      { signal },
    ).then((items) => items.map(mapHarnessInteraction));
  }

  decideHarnessInteraction(
    id: string,
    action: "answer" | "decline" | "cancel",
    response: Record<string, unknown> = {},
  ): Promise<HarnessInteraction> {
    return this.request<WireHarnessInteraction>(
      `harness-interactions/${encodeURIComponent(id)}/decision`,
      { method: "POST", body: JSON.stringify({ action, response }) },
    ).then(mapHarnessInteraction);
  }

  stopHarnessTurn(id: string, reason = "Stopped by operator"): Promise<void> {
    return this.request(`harness-turns/${encodeURIComponent(id)}/stop`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }).then(() => undefined);
  }

  retryHarnessTurn(id: string): Promise<void> {
    return this.request(`harness-turns/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    }).then(() => undefined);
  }

  steerHarnessTurn(id: string, text: string): Promise<void> {
    return this.request(`harness-turns/${encodeURIComponent(id)}/steer`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }).then(() => undefined);
  }

  stopHarnessSubagent(turnId: string, taskId: string): Promise<void> {
    return this.request(
      `harness-turns/${encodeURIComponent(turnId)}/tasks/${encodeURIComponent(taskId)}/stop`,
      { method: "POST" },
    ).then(() => undefined);
  }

  rewindHarnessCheckpoint(
    sessionId: string,
    checkpointId: string,
  ): Promise<void> {
    return this.request(
      `harness-sessions/${encodeURIComponent(sessionId)}/checkpoints/rewind`,
      { method: "POST", body: JSON.stringify({ checkpoint_id: checkpointId }) },
    ).then(() => undefined);
  }

  closeHarnessSession(id: string): Promise<HarnessSessionSummary> {
    return this.request<WireHarnessSession>(
      `harness-sessions/${encodeURIComponent(id)}/close`,
      {
        method: "POST",
      },
    ).then(mapHarnessSession);
  }

  getAutomationRuntime(signal?: AbortSignal, engagementId?: string): Promise<import("./types").AutomationRuntimeInfo> {
    return this.request<Record<string, unknown>>(`automation/runtime${engagementId ? `?engagement_id=${encodeURIComponent(engagementId)}` : ""}`, { signal }).then((value) => ({
      configured: value.configured === true,
      ready: value.ready === true,
      image: typeof value.image === "string" ? value.image : undefined,
      digest: typeof value.digest === "string" ? value.digest : undefined,
      runnerProfileId: typeof value.runner_profile_id === "string" ? value.runner_profile_id : undefined,
      detail: typeof value.detail === "string" ? value.detail : "Runtime status unavailable",
      inventory: Array.isArray(value.inventory) ? value.inventory.flatMap((item) => {
        if (!item || typeof item !== "object") return [];
        const entry = item as Record<string, unknown>;
        return typeof entry.name === "string" && typeof entry.version === "string" && typeof entry.path === "string"
          ? [{ name: entry.name, version: entry.version, path: entry.path }]
          : [];
      }) : [],
    }));
  }

  prepareAutomationRuntime(): Promise<import("./types").AutomationRuntimeInfo> {
    return this.request<Record<string, unknown>>("automation/runtime/prepare", { method: "POST" }, IMAGE_BUILD_WAIT_MS)
      .then(() => this.getAutomationRuntime());
  }

  getWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search").then(mapWebSearchRuntime);
  }

  installWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search/install", { method: "POST" }, IMAGE_DOWNLOAD_WAIT_MS).then(mapWebSearchRuntime);
  }

  startWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search/start", { method: "POST" }).then(mapWebSearchRuntime);
  }

  stopWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search/stop", { method: "POST" }).then(mapWebSearchRuntime);
  }

  testWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search/test", { method: "POST" }).then(mapWebSearchRuntime);
  }

  setWebSearchEngines(engines: import("./types").WebSearchEngine[], expected?: import("./types").WebSearchEngine[]): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search/engines", {
      method: "PUT",
      body: JSON.stringify({ engines, expected_engines: expected }),
    }).then(mapWebSearchRuntime);
  }

  removeWebSearchRuntime(): Promise<import("./types").WebSearchRuntime> {
    return this.request<Record<string, unknown>>("integrations/web-search", { method: "DELETE" }).then(mapWebSearchRuntime);
  }

  listSavedCredentials(): Promise<import("./types").SavedCredential[]> {
    return this.request<Record<string, unknown>[]>("saved-credentials").then((items) => items.map(mapSavedCredential));
  }

  createSavedCredential(input: { name: string; description: string; secret: string }): Promise<import("./types").SavedCredential> {
    return this.request<Record<string, unknown>>("saved-credentials", {
      method: "POST",
      body: JSON.stringify({ name: input.name, description: input.description, secret: input.secret }),
    }).then(mapSavedCredential);
  }

  updateSavedCredential(name: string, input: { description?: string; secret?: string; expectedRevision?: number }): Promise<import("./types").SavedCredential> {
    return this.request<Record<string, unknown>>(`saved-credentials/${encodeURIComponent(name)}`, {
      method: "PATCH",
      body: JSON.stringify({
        ...(input.description === undefined ? {} : { description: input.description }),
        ...(input.secret === undefined ? {} : { secret: input.secret }),
        ...(input.expectedRevision === undefined ? {} : { expected_revision: input.expectedRevision }),
      }),
    }).then(mapSavedCredential);
  }

  async deleteSavedCredential(name: string, expectedRevision?: number): Promise<void> {
    const query = expectedRevision === undefined ? "" : `?expected_revision=${expectedRevision}`;
    await this.request<void>(`saved-credentials/${encodeURIComponent(name)}${query}`, { method: "DELETE" });
  }

  getTypeSafeIntegration(): Promise<import("./types").TypeSafeIntegration> {
    return this.request<Record<string, unknown>>("integrations/typesafe").then(mapTypeSafeIntegration);
  }

  saveTypeSafeKey(secret: string, persistence: "vault" | "session"): Promise<import("./types").TypeSafeIntegration> {
    return this.request<Record<string, unknown>>("integrations/typesafe", {
      method: "PUT",
      body: JSON.stringify({ secret, persistence }),
    }).then(mapTypeSafeIntegration);
  }

  testTypeSafeKey(): Promise<import("./types").TypeSafeIntegration> {
    return this.request<Record<string, unknown>>("integrations/typesafe/test", { method: "POST" }).then(mapTypeSafeIntegration);
  }

  removeTypeSafeKey(): Promise<import("./types").TypeSafeIntegration> {
    return this.request<Record<string, unknown>>("integrations/typesafe", { method: "DELETE" }).then(mapTypeSafeIntegration);
  }

  getAutomationPolicy(engagementId: string): Promise<import("./types").AutomationProjectPolicy> {
    return this.request<Record<string, unknown>>(`engagements/${encodeURIComponent(engagementId)}/automation-policy`).then((value) => ({
      id: String(value.id),
      engagementId: String(value.engagement_id),
      executionMode: value.execution_mode === "host" ? "host" : "docker",
      hostAccessAcknowledged: value.host_access_acknowledged === true,
      approvalPolicy: value.approval_policy as "always" | "on_boundary" | "never",
      networkEnabled: value.network_enabled === true,
      runnerProfileId: typeof value.runner_profile_id === "string" ? value.runner_profile_id : undefined,
      vpnProfileId: typeof value.vpn_profile_id === "string" ? value.vpn_profile_id : undefined,
      maxTimeoutMs: Number(value.max_timeout_ms ?? 300000),
      revision: Number(value.revision ?? 1),
    }));
  }

  getHeadlessSecuritySession(engagementId: string): Promise<{ session_id: string | null; state: string; last_start_error?: string | null }> {
    return this.request(`engagements/${encodeURIComponent(engagementId)}/agent-security/status`);
  }

  startHeadlessSecuritySession(engagementId: string): Promise<{ session_id: string; state: string }> {
    return this.request(`engagements/${encodeURIComponent(engagementId)}/agent-security/start`, { method: "POST" });
  }

  stopHeadlessSecuritySession(engagementId: string): Promise<{ stopped_sessions: number }> {
    return this.request(`engagements/${encodeURIComponent(engagementId)}/agent-security/stop`, { method: "POST" });
  }

  updateAutomationPolicy(
    engagementId: string,
    request: { executionMode?: "docker" | "host"; hostAccessAcknowledged?: boolean; approvalPolicy: "always" | "on_boundary" | "never"; networkEnabled: boolean; runnerProfileId?: string; vpnProfileId?: string; maxTimeoutMs: number; expectedRevision: number },
  ): Promise<import("./types").AutomationProjectPolicy> {
    return this.request<Record<string, unknown>>(`engagements/${encodeURIComponent(engagementId)}/automation-policy`, {
      method: "PUT",
      body: JSON.stringify({
        execution_mode: request.executionMode,
        host_access_acknowledged: request.hostAccessAcknowledged ?? false,
        approval_policy: request.approvalPolicy,
        network_enabled: request.networkEnabled,
        runner_profile_id: request.runnerProfileId ?? null,
        vpn_profile_id: request.vpnProfileId ?? null,
        max_timeout_ms: request.maxTimeoutMs,
        expected_revision: request.expectedRevision,
      }),
    }).then(() => this.getAutomationPolicy(engagementId));
  }

  notebookStatus(projectId: string): Promise<import("./types").NotebookStatus> {
    return this.request<Record<string, unknown>>(`engagements/${encodeURIComponent(projectId)}/notebooks/status`).then(value => ({
      projectId, executionMode: value.execution_mode === "docker" ? "docker" : "host",
      hostAccessAcknowledged: value.host_access_acknowledged === true,
      consentRequired: value.consent_required === true,
      runtimeReady: value.runtime_ready === true,
      mcpProfileId: String(value.mcp_profile_id), mcpEnabled: value.mcp_enabled === true,
    }));
  }

  listNotebooks(projectId: string, refresh = false): Promise<import("./types").NotebookListing[]> {
    return this.request<Array<{ path: string; size: number; modified_at: string }>>(`engagements/${encodeURIComponent(projectId)}/notebooks${refresh ? "?refresh=true" : ""}`).then(items => items.map(item => ({path: item.path, size: item.size, modifiedAt: item.modified_at})));
  }

  notebookFileIndex(projectId: string): Promise<import("./types").NotebookFileIndexStatus> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/file-index`);
  }

  setNotebookFileIndex(projectId: string, path: string, expectedProjectRevision?: number): Promise<import("./types").NotebookFileIndexStatus> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/file-index`, {method: "PUT", body: JSON.stringify({path, expected_project_revision: expectedProjectRevision})});
  }

  removeNotebookFileIndex(projectId: string, expectedProjectRevision?: number): Promise<import("./types").NotebookFileIndexStatus> {
    const query = expectedProjectRevision === undefined ? "" : `?expected_project_revision=${encodeURIComponent(expectedProjectRevision)}`;
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/file-index${query}`, {method: "DELETE"});
  }

  createNotebook(projectId: string, path: string): Promise<import("./types").NotebookFile> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks`, {method: "POST", body: JSON.stringify({path})});
  }

  /** Read a notebook. A poll passes the file it shows and gets that same object back when nothing changed. */
  async readNotebook(projectId: string, path: string, known?: import("./types").NotebookFile): Promise<import("./types").NotebookFile> {
    const answer = await this.requestIfChanged<import("./types").NotebookFile>(
      `engagements/${encodeURIComponent(projectId)}/notebooks/file?path=${encodeURIComponent(path)}`,
      known && `"notebook-${known.revision}"`,
    );
    return answer ? answer.value : known!;
  }

  saveNotebookCell(projectId: string, body: {path: string; cellId?: string; source: string; cellType: "code" | "markdown"; expectedRevision?: string; expectedSourceHash?: string}): Promise<import("./types").NotebookFile & {cell_id: string}> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/cell`, {method: "PUT", body: JSON.stringify({path: body.path, cell_id: body.cellId ?? null, source: body.source, cell_type: body.cellType, expected_revision: body.expectedRevision ?? null, expected_source_hash: body.expectedSourceHash ?? null})});
  }

  listNotebookRuns(projectId: string, path: string): Promise<import("./types").NotebookRun[]> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs?path=${encodeURIComponent(path)}`);
  }

  listActiveNotebookRuns(projectId: string): Promise<import("./types").NotebookRun[]> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs/active`);
  }

  runNotebookCell(projectId: string, path: string, cellId: string): Promise<import("./types").NotebookRun> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs`, {method: "POST", body: JSON.stringify({path, cell_id: cellId})});
  }

  readNotebookRun(projectId: string, runId: string, afterSequence = 0): Promise<import("./types").NotebookRunState> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs/${encodeURIComponent(runId)}?after_sequence=${afterSequence}`);
  }

  async watchNotebookRun(
    projectId: string,
    runId: string,
    afterSequence: number,
    onEvent: (event: import("./types").NotebookRunEvent) => void,
    signal: AbortSignal,
  ): Promise<void> {
    const headers = this.authorizeHeaders(new Headers({Accept: "text/event-stream"}));
    const response = await this.fetchImpl(
      `${this.baseUrl}/engagements/${encodeURIComponent(projectId)}/notebooks/runs/${encodeURIComponent(runId)}/events?after_sequence=${afterSequence}`,
      {headers, credentials: "same-origin", signal},
    );
    if (!response.ok) throw await responseError(response);
    if (!response.body) throw new Error("Core did not provide notebook events.");
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    try {
      while (!signal.aborted) {
        const {done, value} = await reader.read();
        if (done) break;
        pending += decoder.decode(value, {stream: true}).replaceAll("\r\n", "\n");
        let end = pending.indexOf("\n\n");
        while (end >= 0) {
          const frame = pending.slice(0, end);
          if (encodedBytes(frame) > NOTEBOOK_EVENT_FRAME_LIMIT) throw new Error("The notebook event stream exceeded its safe frame size. Reconnect to read saved work.");
          pending = pending.slice(end + 2);
          if (frame.split("\n").some(line => line === "event: notebook")) {
            const data = frame.split("\n").find(line => line.startsWith("data: "))?.slice(6);
            if (data) onEvent(JSON.parse(data) as import("./types").NotebookRunEvent);
          }
          end = pending.indexOf("\n\n");
        }
        if (encodedBytes(pending) > NOTEBOOK_EVENT_FRAME_LIMIT) throw new Error("The notebook event stream exceeded its safe frame size. Reconnect to read saved work.");
      }
    } finally {
      await reader.cancel().catch(() => { /* diagnostic-expected: an already closed stream needs no further cancellation. */ });
    }
  }

  waitNotebookRun(projectId: string, runId: string, timeout = 30): Promise<import("./types").NotebookRunState> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs/${encodeURIComponent(runId)}/wait?timeout=${timeout}`);
  }

  interruptNotebookRun(projectId: string, runId: string): Promise<import("./types").NotebookRun> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/runs/${encodeURIComponent(runId)}/interrupt`, {method: "POST"});
  }

  /** `endRunningCells` ends running and queued cells; pass it only after the operator confirmed that. */
  restartNotebookKernel(projectId: string, path: string, endRunningCells = false): Promise<{restarted: boolean}> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/kernel/restart`, {method: "POST", body: JSON.stringify(endRunningCells ? {path, end_running_cells: true} : {path})});
  }

  installNotebookPackage(projectId: string, path: string, requirement: string): Promise<{requirement: string; installed: boolean; detail: string; restart_recommended: boolean}> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/packages`, {method: "POST", body: JSON.stringify({path, requirement})});
  }

  searchNotebookPackage(projectId: string, path: string, name: string): Promise<{name: string; version: string; summary: string; url: string}> {
    return this.request(`engagements/${encodeURIComponent(projectId)}/notebooks/packages/search?path=${encodeURIComponent(path)}&name=${encodeURIComponent(name)}`);
  }

  pinChatNotebook(sessionId: string, path: string | null, expectedRevision: number): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(`chat-sessions/${encodeURIComponent(sessionId)}/notebook`, {method: "PUT", body: JSON.stringify({path, expected_revision: expectedRevision})}).then(mapChatSession);
  }

  listVpnProfiles(): Promise<import("./types").VpnProfile[]> {
    return this.request<Array<Record<string, unknown>>>("vpn-profiles").then((items) => items.map((value) => ({
      id: String(value.id), name: String(value.name), filename: String(value.filename),
      remoteHost: String(value.remote_host), remotePort: Number(value.remote_port),
      protocol: value.protocol === "tcp" ? "tcp" : "udp", fingerprint: String(value.fingerprint),
      requiresCredentials: value.requires_credentials === true, available: value.available === true,
      revision: Number(value.revision ?? 1),
    })));
  }

  createVpnProfile(request: { name: string; filename: string; config: string; username?: string; password?: string; persistence: "vault" | "session" }): Promise<import("./types").VpnProfile> {
    return this.request<Record<string, unknown>>("vpn-profiles", { method: "POST", body: JSON.stringify(request) }).then((value) => ({
      id: String(value.id), name: String(value.name), filename: String(value.filename), remoteHost: String(value.remote_host),
      remotePort: Number(value.remote_port), protocol: value.protocol === "tcp" ? "tcp" : "udp", fingerprint: String(value.fingerprint),
      requiresCredentials: value.requires_credentials === true, available: value.available === true, revision: Number(value.revision ?? 1),
    }));
  }

  deleteVpnProfile(id: string, revision: number): Promise<void> {
    return this.request<void>(`vpn-profiles/${encodeURIComponent(id)}`, { method: "DELETE", body: JSON.stringify({ expected_revision: revision }) });
  }

  /** ``resolve: false`` skips per-host ``ssh -G`` lookups when only names and status are needed. */
  discoverSshEnvironments(signal?: AbortSignal, options: { resolve?: boolean } = {}): Promise<SshEnvironmentDiscovery> {
    const query = options.resolve === false ? "?resolve=false" : "";
    return this.request<WireSshEnvironmentDiscovery>(`ssh-environments${query}`, { signal }).then(mapSshEnvironmentDiscovery);
  }

  /**
   * ``expected`` is the revision the change was made from, or ``"absent"``
   * when no settings were saved then; Core refuses the save if that changed.
   */
  saveSshEnvironment(alias: string, change: SshEnvironmentSettingsChange, expected?: number | "absent"): Promise<SshEnvironment> {
    const body: Record<string, unknown> = {};
    if (change.displayName !== undefined) body.display_name = change.displayName;
    if (change.enabled !== undefined) body.enabled = change.enabled;
    if (change.notes !== undefined) body.notes = change.notes;
    if (change.workingDirectory !== undefined) body.working_directory = change.workingDirectory;
    if (change.commandApproval !== undefined) body.command_approval = change.commandApproval;
    if (expected === "absent") body.expected_absent = true;
    else if (expected !== undefined) body.expected_revision = expected;
    return this.request<WireSshEnvironment>(`ssh-environments/${encodeURIComponent(alias)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }).then(mapSshEnvironment);
  }

  probeSshEnvironment(alias: string): Promise<SshEnvironment> {
    return this.request<WireSshEnvironment>(`ssh-environments/${encodeURIComponent(alias)}/probe`, { method: "POST" }).then(mapSshEnvironment);
  }

  /** Installs and starts the memory runner on the host, then tests it again. */
  installSshMemoryRunner(alias: string): Promise<SshEnvironment> {
    return this.request<WireSshEnvironment>(`ssh-environments/${encodeURIComponent(alias)}/memory-runner`, { method: "POST" }).then(mapSshEnvironment);
  }

  async forgetSshEnvironment(alias: string, expectedRevision?: number): Promise<void> {
    const query = expectedRevision === undefined ? "" : `?expected_revision=${expectedRevision}`;
    await this.request<void>(`ssh-environments/${encodeURIComponent(alias)}${query}`, { method: "DELETE" });
  }

  listMcpServers(signal?: AbortSignal): Promise<McpServerProfile[]> {
    return this.listAll<WireMcpServerProfile>("mcp-servers", signal).then(
      (items) => items.map(mapMcpServer),
    );
  }

  getMcpServer(id: string, signal?: AbortSignal): Promise<McpServerProfile> {
    return this.request<WireMcpServerProfile>(`mcp-servers/${encodeURIComponent(id)}`, {signal}).then(mapMcpServer);
  }

  createMcpServer(body: Record<string, unknown>): Promise<McpServerProfile> {
    return this.request<WireMcpServerProfile>("mcp-servers", {
      method: "POST",
      body: JSON.stringify(body),
    }).then(mapMcpServer);
  }

  updateMcpServer(
    id: string,
    changes: Record<string, unknown>,
    expectedRevision: number,
  ): Promise<McpServerProfile> {
    return this.request<WireMcpServerProfile>(
      `mcp-servers/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ changes, expected_revision: expectedRevision }),
      },
    ).then(mapMcpServer);
  }

  probeMcpServer(id: string, engagementId?: string): Promise<McpServerProfile> {
    return this.request<Record<string, unknown>>(
      `mcp-servers/${encodeURIComponent(id)}/probe`,
      {
        method: "POST",
        body: JSON.stringify({ engagement_id: engagementId }),
      },
    )
      .then(() =>
        this.request<WireMcpServerProfile>(
          `mcp-servers/${encodeURIComponent(id)}`,
        ),
      )
      .then(mapMcpServer);
  }

  importMcpServers(request: {
    config: Record<string, unknown>;
    dryRun: boolean;
    onConflict: "update" | "skip" | "replace";
    sourceName?: string;
    /** Choices for the servers this import creates. */
    defaults?: { enabled: boolean; defaultApproval: McpServerProfile["defaultApproval"] };
    trustLocalPrograms?: boolean;
  }): Promise<McpImportReport> {
    return this.request<WireMcpImportReport>("mcp-servers/import", {
      method: "POST",
      body: JSON.stringify({
        config: request.config,
        dry_run: request.dryRun,
        on_conflict: request.onConflict,
        source_name: request.sourceName,
        defaults: request.defaults && {
          enabled: request.defaults.enabled,
          default_approval: request.defaults.defaultApproval,
        },
        trust_local_programs: request.trustLocalPrograms ?? false,
      }),
    }).then(mapMcpImportReport);
  }

  mcpServerSchema(): Promise<Record<string, unknown>> {
    return this.request<Record<string, unknown>>("mcp-servers/schema");
  }

  async deleteMcpServer(id: string, expectedRevision: number): Promise<void> {
    await this.request<void>(`mcp-servers/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "If-Match": String(expectedRevision) },
    });
  }

  listToolCallArtifacts(toolCallId: string): Promise<ToolArtifactReference[]> {
    return this.request<
      Array<{
        id: string;
        sha256: string;
        size: number;
        filename?: string | null;
        media_type: string;
        metadata?: JsonObject;
      }>
    >(`tool-calls/${encodeURIComponent(toolCallId)}/artifacts`).then(
      (artifacts) =>
        artifacts.map((artifact) => {
          const metadata = artifact.metadata ?? {};
          return {
            artifactId: artifact.id,
            kind: String(
              metadata.kind ?? "generated_file",
            ) as ToolArtifactReference["kind"],
            filename: artifact.filename ?? undefined,
            mediaType: artifact.media_type,
            byteCount: artifact.size,
            observedByteCount:
              typeof metadata.observed_byte_count === "number"
                ? metadata.observed_byte_count
                : artifact.size,
            sha256: artifact.sha256,
            searchable: metadata.searchable === true,
            truncated: metadata.truncated === true,
          };
        }),
    );
  }

  searchToolOutput(
    toolCallId: string,
    query: string,
    options: {
      mode?: "literal" | "regex";
      caseSensitive?: boolean;
      contextLines?: number;
      matchLimit?: number;
      cursor?: string;
    } = {},
  ): Promise<ToolOutputSearchResult> {
    return this.request<{
      matches: Array<{
        artifact_id: string;
        filename?: string | null;
        line: number;
        context: Array<{
          line: number;
          text: string;
          line_truncated?: boolean;
        }>;
      }>;
      skipped?: Array<{ artifact_id: string; reason: string }>;
      truncated: boolean;
      continuation_cursor?: string | null;
    }>(`tool-calls/${encodeURIComponent(toolCallId)}/output/search`, {
      method: "POST",
      body: JSON.stringify({
        query,
        mode: options.mode ?? "literal",
        case_sensitive: options.caseSensitive ?? false,
        context_lines: options.contextLines ?? 1,
        match_limit: options.matchLimit ?? 20,
        cursor: options.cursor ?? null,
      }),
    }).then((value) => ({
      matches: value.matches.map((match) => ({
        artifactId: match.artifact_id,
        filename: match.filename ?? undefined,
        line: match.line,
        context: match.context.map((line) => ({
          line: line.line,
          text: line.text,
          lineTruncated: line.line_truncated,
        })),
      })),
      skipped: (value.skipped ?? []).map((item) => ({
        artifactId: item.artifact_id,
        reason: item.reason,
      })),
      truncated: value.truncated,
      continuationCursor: value.continuation_cursor ?? undefined,
    }));
  }

  /**
   * Read one bounded page of an artifact. Pass Core's continuation cursor to
   * resume where the last page stopped, including inside one long line (Core
   * then names no starting line); a cursor replaces `startingLine`.
   */
  readToolOutput(
    artifactId: string,
    startingLine = 1,
    lineCount = 100,
    continuationCursor?: string,
  ): Promise<ToolOutputReadResult> {
    return this.request<{
      artifact_id: string;
      filename?: string | null;
      searchable?: boolean;
      starting_line?: number;
      lines?: Array<{ line: number; text: string; line_truncated?: boolean }>;
      truncated?: boolean;
      continuation?: { starting_line?: number; continuation_cursor?: string } | null;
      continuation_cursor?: string | null;
    }>(`artifacts/${encodeURIComponent(artifactId)}/output/read`, {
      method: "POST",
      body: JSON.stringify(continuationCursor
        ? { line_count: lineCount, continuation_cursor: continuationCursor }
        : { starting_line: startingLine, line_count: lineCount }),
    }).then((value) => ({
      artifactId: value.artifact_id,
      filename: value.filename ?? undefined,
      searchable: value.searchable ?? false,
      lines: (value.lines ?? []).map((line) => ({
        line: line.line,
        text: line.text,
        lineTruncated: line.line_truncated,
      })),
      truncated: value.truncated ?? false,
      continuationStartingLine: value.continuation?.starting_line,
      continuationCursor: value.continuation?.continuation_cursor ?? value.continuation_cursor ?? undefined,
    }));
  }

  async downloadToolArtifact(
    artifactId: string,
  ): Promise<{ blob: Blob; filename?: string }> {
    const headers = new Headers({
      Accept: "application/octet-stream",
      "X-Nebula-Sensitive-Data-Acknowledged": "true",
      "X-Nebula-Operation-ID": newOperationId(),
    });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/artifacts/${encodeURIComponent(artifactId)}/content`,
      {
        headers,
        credentials: "same-origin",
      },
    );
    if (!response.ok) throw await responseError(response);
    const disposition = response.headers.get("Content-Disposition") ?? "";
    const filename = /filename="?([^";]+)"?/i.exec(disposition)?.[1];
    return { blob: await response.blob(), filename };
  }

  listRunnerProfiles(signal?: AbortSignal): Promise<RunnerProfile[]> {
    return this.request<WireRunnerProfile[] | { items?: WireRunnerProfile[] }>(
      "runner-profiles",
      { signal },
    ).then((value) => wireItems(value).map(mapRunnerProfile));
  }

  updateRunnerProfile(
    id: string,
    body: RunnerProfileUpdateRequest,
  ): Promise<RunnerProfile> {
    return this.request<WireRunnerProfile>(
      `runner-profiles/${encodeURIComponent(id)}`,
      {
        method: "PUT",
        body: JSON.stringify({
          name: body.name,
          runtime: body.runtimeType,
          executable: body.executable,
          context: body.context || null,
          socket: body.socket || null,
          platform: body.platform,
          isolation: body.isolationMode,
          ...(body.seccompProfile
            ? { seccomp_profile: body.seccompProfile }
            : {}),
          expected_revision: body.expectedRevision,
        }),
      },
    ).then(mapRunnerProfile);
  }

  getEngagementScope(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<EngagementScopePolicy> {
    return this.request<WireEngagementScope>(
      `engagements/${encodeURIComponent(engagementId)}/scope`,
      { signal },
    ).then(mapEngagementScope);
  }

  /** Connected-source tools this project can keep loaded; [] on older Core. */
  listScopeToolCandidates(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ScopeToolCandidate[]> {
    return this.request<WireScopeToolCandidate[]>(
      `engagements/${encodeURIComponent(engagementId)}/scope/tool-candidates`,
      { signal },
    ).then((items) =>
      (items ?? []).map((item) => ({
        name: item.name,
        serverId: item.server_id,
        serverName: item.server_name,
        toolName: item.tool_name,
        description: item.description ?? "",
      })),
    );
  }

  createScopeImport(
    body: ScopeImportCreateRequest,
    signal?: AbortSignal,
  ): Promise<ScopeImport> {
    return this.request<WireScopeImport>(
      `engagements/${encodeURIComponent(body.engagementId)}/scope-imports`,
      {
        method: "POST",
        signal,
        body: JSON.stringify({
          engagement_id: body.engagementId,
          backend_kind: body.backendKind ?? "provider",
          provider_id: body.providerId,
          harness_profile_id: body.harnessProfileId,
          model: body.model,
          filename: body.filename,
          media_type: body.mediaType || null,
          content_base64: body.contentBase64,
          cloud_confirmed: body.cloudConfirmed,
        }),
      },
    ).then(mapScopeImport);
  }

  listScopeImports(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ScopeImport[]> {
    return this.request<WireScopeImport[]>(
      `engagements/${encodeURIComponent(engagementId)}/scope-imports`,
      { signal },
    ).then((items) => items.map(mapScopeImport));
  }

  applyScopeImport(
    engagementId: string,
    scopeImportId: string,
    candidateIds: string[],
    expectedScopeRevision: number,
  ): Promise<ScopeImportApplyResult> {
    return this.request<{
      scope: WireEngagementScope;
      scope_import: WireScopeImport;
    }>(
      `engagements/${encodeURIComponent(engagementId)}/scope-imports/${encodeURIComponent(scopeImportId)}/apply`,
      {
        method: "POST",
        body: JSON.stringify({
          candidate_ids: candidateIds,
          expected_scope_revision: expectedScopeRevision,
        }),
      },
    ).then((value) => ({
      scope: mapEngagementScope(value.scope),
      scopeImport: mapScopeImport(value.scope_import),
    }));
  }

  discardScopeImport(
    engagementId: string,
    scopeImportId: string,
  ): Promise<ScopeImport> {
    return this.request<WireScopeImport>(
      `engagements/${encodeURIComponent(engagementId)}/scope-imports/${encodeURIComponent(scopeImportId)}/discard`,
      { method: "POST" },
    ).then(mapScopeImport);
  }

  updateEngagementScope(
    engagementId: string,
    body: EngagementScopeUpdateRequest,
  ): Promise<EngagementScopePolicy> {
    return this.request<WireEngagementScope>(
      `engagements/${encodeURIComponent(engagementId)}/scope`,
      {
        method: "PUT",
        body: JSON.stringify({
          allowed_cidrs: body.allowedCidrs,
          allowed_domains: body.allowedDomains,
          allowed_urls: body.allowedUrls,
          allowed_ports: body.allowedPorts,
          allow_all_targets: body.allowAllTargets,
          bypass_permissions: body.bypassPermissions,
          not_before: body.notBefore || null,
          not_after: body.notAfter || null,
          prohibited_actions: body.prohibitedActions,
          local_only: body.localOnly,
          tool_suggestions: body.toolSuggestions,
          web_search: body.webSearch,
          web_search_discloses_scope: body.webSearchDisclosesScope,
          always_loaded_tools: body.alwaysLoadedTools,
          max_concurrency: body.maxConcurrency,
          grants: body.grants.map((grant) => ({
            risk_classes: grant.riskClasses,
            tool_names: grant.toolNames,
            targets: grant.targets,
            granted_at: grant.grantedAt,
            expires_at: grant.expiresAt,
            granted_by: grant.grantedBy,
          })),
          expected_revision: body.expectedRevision || undefined,
        }),
      },
    ).then(mapEngagementScope);
  }

  stopRun(id: string, body: RunStopRequest = {}): Promise<AgentRunSummary> {
    return this.request<WireAgentRun>(`runs/${encodeURIComponent(id)}/stop`, {
      method: "POST",
      body: JSON.stringify({ reason: body.reason }),
    }).then(mapRun);
  }

  async deleteRun(id: string): Promise<void> {
    await this.request<void>(`runs/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  }

  getApproval(id: string, signal?: AbortSignal): Promise<WireApproval> {
    return this.request<WireApproval>(`approvals/${encodeURIComponent(id)}`, { signal });
  }

  listApprovals(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<ApprovalSummary>> {
    return this.listAll<WireApproval>("approvals", signal, engagementId).then(
      (items) =>
        page(
          items.map(mapApproval).filter((item) => item.status === "pending"),
        ),
    );
  }

  decideApproval(
    id: string,
    body: ApprovalDecisionRequest,
  ): Promise<ApprovalSummary> {
    return this.request<WireApproval>(
      `approvals/${encodeURIComponent(id)}/decision`,
      {
        method: "POST",
        body: JSON.stringify({
          decision: body.decision,
          reason: body.reason,
          edited_arguments: body.editedArguments,
        }),
      },
    ).then(mapApproval);
  }

  listAssets(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<AssetSummary>> {
    return this.listAll<WireAsset>("assets", signal, engagementId).then(
      (items) => page(items.map(mapAsset)),
    );
  }

  /** How many services Core has recorded for each asset of a project. */
  countAssetServices(engagementId: string, signal?: AbortSignal): Promise<Map<string, number>> {
    return this.listAll<{ asset_id: string }>("services", signal, engagementId).then((services) => {
      const counts = new Map<string, number>();
      for (const { asset_id: assetId } of services) counts.set(assetId, (counts.get(assetId) ?? 0) + 1);
      return counts;
    });
  }

  createAsset(body: AssetCreateRequest): Promise<AssetSummary> {
    const exposed =
      body.exposure === "external"
        ? true
        : body.exposure === "internal"
          ? false
          : null;
    return this.request<WireAsset>("assets", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        asset_type: body.kind,
        name: body.name.trim(),
        address: body.address || null,
        hostname: body.hostname || null,
        criticality: body.criticality ?? "medium",
        exposed,
        tags: body.tags ?? [],
        metadata: {},
      }),
    }).then(mapAsset);
  }

  listFindings(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<FindingSummary>> {
    return this.listAll<WireFinding>("findings", signal, engagementId).then(
      (items) => page(items.map(mapFinding)),
    );
  }

  createFinding(body: FindingCreateRequest): Promise<FindingSummary> {
    return this.request<WireFinding>("findings", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        title: body.title.trim(),
        description: body.description?.trim() ?? "",
        status: "candidate",
        severity: body.severity,
        severity_rationale: body.severityRationale?.trim() ?? "",
        asset_ids: [...new Set(body.assetIds ?? [])],
        evidence_ids: [...new Set(body.evidenceIds ?? [])],
        cve_ids: normalizedIdentifiers(body.cveIds),
        cwe_ids: normalizedIdentifiers(body.cweIds),
        metadata: body.sourceRunId
          ? { origin: "mission_operator_promotion", source_run_id: body.sourceRunId }
          : { origin: "manual_operator_entry" },
      }),
    }).then(mapFinding);
  }

  updateFinding(
    id: string,
    body: FindingUpdateRequest,
  ): Promise<FindingSummary> {
    return this.request<WireFinding>(`findings/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        expected_revision: body.expectedRevision,
        changes: {
          ...(body.title === undefined ? {} : { title: body.title.trim() }),
          ...(body.description === undefined
            ? {}
            : { description: body.description.trim() }),
          ...(body.severity === undefined ? {} : { severity: body.severity }),
          ...(body.severityRationale === undefined
            ? {}
            : { severity_rationale: body.severityRationale.trim() }),
          ...(body.assetIds === undefined
            ? {}
            : { asset_ids: [...new Set(body.assetIds)] }),
          ...(body.cveIds === undefined
            ? {}
            : { cve_ids: normalizedIdentifiers(body.cveIds) }),
          ...(body.cweIds === undefined
            ? {}
            : { cwe_ids: normalizedIdentifiers(body.cweIds) }),
          ...(body.status === undefined
            ? {}
            : { status: body.status.replaceAll("_", "-") }),
          ...(body.evidenceIds === undefined
            ? {}
            : { evidence_ids: [...new Set(body.evidenceIds)] }),
          ...(body.verifierId === undefined
            ? {}
            : { verifier_id: body.verifierId }),
          ...(body.verifiedAt === undefined
            ? {}
            : { verified_at: body.verifiedAt }),
        },
      }),
    }).then(mapFinding);
  }

  /**
   * One page of a project's evidence, newest first. A project can hold
   * hundreds of thousands of records, so callers read further pages only on
   * request, passing back `nextCursor`; it is absent on the last page.
   */
  async listEvidence(
    engagementId: string,
    signal?: AbortSignal,
    cursor?: string,
  ): Promise<Page<EvidenceSummary>> {
    const offset = cursor ? Number.parseInt(cursor, 10) || 0 : 0;
    const query = new URLSearchParams({
      engagement_id: engagementId,
      limit: String(EVIDENCE_PAGE_SIZE),
      offset: String(offset),
      newest_first: "true",
    });
    const batch = await this.request<WireEvidence[]>(`evidence?${query}`, { signal });
    const items = batch.map(mapEvidence);
    return {
      items,
      total: items.length,
      nextCursor: batch.length < EVIDENCE_PAGE_SIZE ? undefined : String(offset + batch.length),
    };
  }

  getEvidence(id: string, signal?: AbortSignal): Promise<EvidenceSummary> {
    return this.request<WireEvidence>(`evidence/${encodeURIComponent(id)}`, { signal }).then(mapEvidence);
  }

  uploadEvidence(
    body: EvidenceUploadRequest,
    signal?: AbortSignal,
  ): Promise<EvidenceSummary> {
    return this.request<WireEvidence>("evidence/upload", {
      method: "POST",
      signal,
      body: JSON.stringify({
        engagement_id: body.engagementId,
        filename: body.filename,
        title: body.title.trim(),
        evidence_type: body.evidenceType,
        content_base64: body.contentBase64,
        media_type: body.mediaType,
        description: body.description ?? "",
        source: body.source,
        finding_id: body.findingId,
        asset_ids: body.assetIds ?? [],
        captured_by: body.capturedBy,
        source_version: body.sourceVersion,
        parent_artifact_id: body.parentArtifactId,
        source_context: body.sourceContext ?? {},
        edit_recipe: body.editRecipe,
        metadata: body.metadata ?? {},
      }),
    }).then(mapEvidence);
  }

  listReports(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<ReportSummary>> {
    return this.listAll<WireReport>("reports", signal, engagementId).then(
      (items) => page(items.map(mapReport)),
    );
  }

  getReport(id: string, signal?: AbortSignal): Promise<ReportSummary> {
    return this.request<WireReport>(`reports/${encodeURIComponent(id)}`, { signal }).then(mapReport);
  }

  createReport(body: ReportCreateRequest): Promise<ReportSummary> {
    if (body.reportId) {
      return this.request<WireReport>("reports/butler-drafts", {
        method: "POST",
        body: JSON.stringify({
          report_id: body.reportId,
          engagement_id: body.engagementId,
          title: body.title.trim(),
          executive_summary: body.executiveSummary ?? "",
          finding_ids: body.findingIds ?? [],
          observation_ids: body.observationIds ?? [],
          ...(body.templateId ? { template_id: body.templateId } : {}),
          ...(body.goalSessionIds?.length ? { goal_session_ids: body.goalSessionIds } : {}),
        }),
      }).then(mapReport);
    }
    return this.request<WireReport>("reports", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        title: body.title.trim(),
        status: body.status ?? "draft",
        executive_summary: body.executiveSummary ?? "",
        finding_ids: body.findingIds ?? [],
        observation_ids: body.observationIds ?? [],
        note_transforms: (body.noteTransforms ?? []).map(
          reportNoteTransformBody,
        ),
        artifact_ids: [],
        metadata: body.sourceRunId
          ? { origin: "mission_operator_promotion", source_run_id: body.sourceRunId }
          : {},
      }),
    }).then(mapReport);
  }

  updateReport(id: string, body: ReportUpdateRequest): Promise<ReportSummary> {
    return this.request<WireReport>(`reports/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        expected_revision: body.expectedRevision,
        changes: {
          ...(body.title === undefined ? {} : { title: body.title.trim() }),
          ...(body.status === undefined ? {} : { status: body.status }),
          ...(body.executiveSummary === undefined
            ? {}
            : { executive_summary: body.executiveSummary }),
          ...(body.findingIds === undefined
            ? {}
            : { finding_ids: body.findingIds }),
          ...(body.observationIds === undefined
            ? {}
            : { observation_ids: body.observationIds }),
          ...(body.noteTransforms === undefined
            ? {}
            : {
                note_transforms: body.noteTransforms.map(
                  reportNoteTransformBody,
                ),
              }),
          ...(body.executiveSummaryProvenance === undefined
            ? {}
            : {
                executive_summary_provenance: body.executiveSummaryProvenance
                  ? writingProvenanceBody(body.executiveSummaryProvenance)
                  : null,
              }),
          ...(body.fieldValues === undefined ? {} : { field_values: body.fieldValues }),
          ...(body.sections === undefined
            ? {}
            : { sections: body.sections.map((section) => ({ ...section })) }),
          ...(body.goalSessionIds === undefined
            ? {}
            : { goal_session_ids: body.goalSessionIds }),
          ...(body.limitEnforcement === undefined
            ? {}
            : { limit_enforcement: body.limitEnforcement }),
          ...(body.metadata === undefined ? {} : { metadata: body.metadata as JsonObject }),
        },
      }),
    }).then(mapReport);
  }

  listReportTemplates(engagementId: string, signal?: AbortSignal): Promise<ReportTemplate[]> {
    return this.listAll<WireReportTemplate>("report-templates", signal, engagementId).then(
      (items) => items.map(mapReportTemplate),
    );
  }

  /** Store an imported template; ``spec`` is the template JSON as written. */
  createReportTemplate(engagementId: string, spec: Record<string, unknown>, isDefault = false): Promise<ReportTemplate> {
    return this.request<WireReportTemplate>("report-templates", {
      method: "POST",
      body: JSON.stringify({ engagement_id: engagementId, is_default: isDefault, spec }),
    }).then(mapReportTemplate);
  }

  updateReportTemplate(
    id: string,
    expectedRevision: number,
    changes: { isDefault?: boolean; spec?: Record<string, unknown> },
  ): Promise<ReportTemplate> {
    return this.request<WireReportTemplate>(`report-templates/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        expected_revision: expectedRevision,
        changes: {
          ...(changes.isDefault === undefined ? {} : { is_default: changes.isDefault }),
          ...(changes.spec === undefined ? {} : { spec: changes.spec }),
        },
      }),
    }).then(mapReportTemplate);
  }

  deleteReportTemplate(id: string, expectedRevision: number): Promise<void> {
    return this.request<void>(`report-templates/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "If-Match": String(expectedRevision) },
    });
  }

  getReportReadiness(id: string, signal?: AbortSignal): Promise<{
    revision: number;
    items: ReportReadinessItem[];
    assembled: Record<string, { text: string; length: number }>;
  }> {
    return this.request<{
      revision: number;
      items: ReportReadinessItem[];
      assembled: Record<string, { text: string; length: number }>;
    }>(`reports/${encodeURIComponent(id)}/readiness`, { signal });
  }

  resolveReportEdit(
    reportId: string,
    editId: string,
    body: { accept: boolean; expectedRevision: number; proposed?: string },
  ): Promise<ReportSummary> {
    return this.request<WireReport>(
      `reports/${encodeURIComponent(reportId)}/proposed-edits/${encodeURIComponent(editId)}/resolve`,
      {
        method: "POST",
        body: JSON.stringify({
          accept: body.accept,
          expected_revision: body.expectedRevision,
          ...(body.proposed === undefined ? {} : { proposed: body.proposed }),
        }),
      },
    ).then(mapReport);
  }

  async deleteReportAtRevision(id: string, engagementId: string, expectedRevision: number): Promise<void> {
    const current = await this.getReport(id);
    if (current.engagementId !== engagementId || current.revision !== expectedRevision) {
      throw new Error("Report changed or belongs to another project. Read it again before deleting.");
    }
    if (current.status === "final") throw new Error("A signed final report cannot be deleted.");
    let deleteError: unknown;
    try {
      await this.request<void>(`reports/${encodeURIComponent(id)}`, {
        method: "DELETE",
        headers: { "If-Match": String(expectedRevision) },
      });
    } catch (caught) {
      // diagnostic-expected: a lost response may follow a committed deletion; read the exact ID.
      deleteError = caught;
    }
    let observed: ReportSummary;
    try {
      observed = await this.getReport(id);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 404) return;
      throw new Error("Core could not confirm whether the report was deleted. Inspect Reports before retrying.", {cause: caught});
    }
    if (observed.engagementId !== engagementId || observed.revision !== expectedRevision) {
      throw new Error("Report changed during deletion. Read its current revision before retrying.");
    }
    if (deleteError) throw deleteError;
    throw new Error("Core still has this report. Inspect Reports before retrying.");
  }

  signOffReport(
    id: string,
    expectedRevision: number,
    operatorId: string,
    attestation?: string,
  ): Promise<ReportSummary> {
    return this.request<WireReport>(
      `reports/${encodeURIComponent(id)}/sign-off`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: expectedRevision,
          operator_id: operatorId,
          ...(attestation ? { attestation } : {}),
        }),
      },
    ).then(mapReport);
  }

  listObservations(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<ObservationSummary>> {
    return this.listAll<WireObservation>(
      "observations",
      signal,
      engagementId,
    ).then((items) => page(items.map(mapObservation)));
  }

  getObservation(id: string, signal?: AbortSignal): Promise<ObservationSummary> {
    return this.request<WireObservation>(`observations/${encodeURIComponent(id)}`, { signal }).then(mapObservation);
  }

  createButlerNote(id: string, body: ObservationCreateRequest): Promise<ObservationSummary> {
    return this.request<WireObservation>("observations/butler-drafts", {
      method: "POST",
      body: JSON.stringify({note_id: id, engagement_id: body.engagementId,
        title: body.title, body: body.body ?? "", asset_ids: body.assetIds ?? [], evidence_ids: body.evidenceIds ?? []}),
    }).then(mapObservation);
  }

  createObservation(
    body: ObservationCreateRequest,
  ): Promise<ObservationSummary> {
    return this.request<WireObservation>("observations", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        observation_type: body.observationType ?? "note",
        title: body.title.trim(),
        body: body.body ?? "",
        asset_ids: [...new Set(body.assetIds ?? [])],
        service_ids: [...new Set(body.serviceIds ?? [])],
        evidence_ids: [...new Set(body.evidenceIds ?? [])],
        source: body.source ?? "operator-note",
        confidence: body.confidence ?? 1,
        metadata: body.metadata ?? {},
      }),
    }).then(mapObservation);
  }

  updateObservation(
    id: string,
    body: ObservationUpdateRequest,
  ): Promise<ObservationSummary> {
    const changes: Record<string, unknown> = {};
    if (body.title !== undefined) changes.title = body.title.trim();
    if (body.body !== undefined) changes.body = body.body;
    if (body.assetIds !== undefined)
      changes.asset_ids = [...new Set(body.assetIds)];
    if (body.serviceIds !== undefined)
      changes.service_ids = [...new Set(body.serviceIds)];
    if (body.evidenceIds !== undefined)
      changes.evidence_ids = [...new Set(body.evidenceIds)];
    if (body.confidence !== undefined) changes.confidence = body.confidence;
    if (body.metadata !== undefined) changes.metadata = body.metadata;
    return this.request<WireObservation>(
      `observations/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          changes,
          expected_revision: body.expectedRevision,
        }),
      },
    ).then(mapObservation);
  }

  async deleteObservation(id: string, expectedRevision: number): Promise<void> {
    await this.request<void>(`observations/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "If-Match": String(expectedRevision) },
    });
  }

  observationDependencies(id: string, signal?: AbortSignal): Promise<ObservationDependencies> {
    return this.request<{
      observation_id: string;
      deletable: boolean;
      reports: Array<{ id: string; title: string; status: "draft" | "review" | "final" }>;
    }>(`observations/${encodeURIComponent(id)}/dependencies`, { signal }).then((value) => ({
      observationId: value.observation_id,
      deletable: value.deletable,
      reports: value.reports,
    }));
  }

  transformWriting(
    body: WritingTransformRequest,
    signal?: AbortSignal,
  ): Promise<WritingTransformResponse> {
    return this.request<WireWritingTransformResponse>("writing/transform", {
      method: "POST",
      signal,
      body: JSON.stringify({
        engagement_id: body.engagementId,
        backend_kind: body.backendKind ?? "provider",
        provider_id: body.providerId,
        harness_profile_id: body.harnessProfileId,
        model: body.model,
        purpose: body.purpose,
        instruction: body.instruction,
        source_text: body.sourceText,
        cloud_confirmed: body.cloudConfirmed ?? false,
      }),
    }).then((value) => ({
      content: value.content,
      provenance: mapAIWritingProvenance(value.provenance),
      usage: {
        inputTokens: value.usage.input_tokens,
        outputTokens: value.usage.output_tokens,
        totalTokens: value.usage.total_tokens,
      },
    }));
  }

  renderReport(id: string, reportRevision: number): Promise<ReportRender> {
    return this.request<WireReportRender>(
      `reports/${encodeURIComponent(id)}/renders`,
      {
        method: "POST",
        body: JSON.stringify({ report_revision: reportRevision }),
      },
    ).then(mapReportRender);
  }

  getReportRender(id: string, signal?: AbortSignal): Promise<ReportRender> {
    return this.request<WireReportRender>(
      `report-renders/${encodeURIComponent(id)}`,
      { signal },
    ).then(mapReportRender);
  }

  async downloadReportPdf(id: string, signal?: AbortSignal): Promise<Blob> {
    const headers = new Headers({ Accept: "application/pdf" });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/report-renders/${encodeURIComponent(id)}/pdf`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) throw await responseError(response);
    return response.blob();
  }

  /** Start a bundle export, or join the project's export already running. */
  startEngagementExport(
    engagementId: string,
    options: { includeArtifactFiles: boolean },
    signal?: AbortSignal,
  ): Promise<EngagementExport> {
    return this.request<WireEngagementExport>(
      `engagements/${encodeURIComponent(engagementId)}/bundle-exports`,
      {
        method: "POST",
        signal,
        headers: { "X-Nebula-Sensitive-Data-Acknowledged": "true" },
        body: JSON.stringify({ include_artifact_files: options.includeArtifactFiles }),
      },
    ).then(mapEngagementExport);
  }

  getEngagementExport(
    engagementId: string,
    exportId: string,
    signal?: AbortSignal,
  ): Promise<EngagementExport> {
    return this.request<WireEngagementExport>(
      `engagements/${encodeURIComponent(engagementId)}/bundle-exports/${encodeURIComponent(exportId)}`,
      { signal },
    ).then(mapEngagementExport);
  }

  /** The project's newest export, or undefined when it has none. */
  getLatestEngagementExport(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<EngagementExport | undefined> {
    return this.request<WireEngagementExport | null>(
      `engagements/${encodeURIComponent(engagementId)}/bundle-exports/latest`,
      { signal },
    ).then((value) => (value ? mapEngagementExport(value) : undefined));
  }

  cancelEngagementExport(engagementId: string, exportId: string): Promise<EngagementExport> {
    return this.request<WireEngagementExport>(
      `engagements/${encodeURIComponent(engagementId)}/bundle-exports/${encodeURIComponent(exportId)}/cancel`,
      { method: "POST" },
    ).then(mapEngagementExport);
  }

  /**
   * The finished bundle as a streaming response. A GET is streamed through
   * the API worker as it is read, so a bundle of many gigabytes can be saved
   * to disk without being held in memory.
   */
  async downloadEngagementExport(
    engagementId: string,
    exportId: string,
    signal?: AbortSignal,
  ): Promise<Response> {
    const headers = new Headers({
      Accept: "application/zip",
      "X-Nebula-Sensitive-Data-Acknowledged": "true",
    });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/engagements/${encodeURIComponent(engagementId)}/bundle-exports/${encodeURIComponent(exportId)}/download`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) throw await responseError(response);
    return response;
  }

  listProviders(signal?: AbortSignal): Promise<Page<ProviderHealth>> {
    // Provider profiles are global in the current single-organization Core.
    // Applying engagement_id would correctly return no rows.
    return this.listAll<WireProvider>("providers", signal).then((items) =>
      page(items.map(mapProvider)),
    );
  }

  getProvider(id: string, signal?: AbortSignal): Promise<ProviderHealth> {
    return this.request<WireProvider>(`providers/${encodeURIComponent(id)}`, { signal }).then(mapProvider);
  }

  attachProviderCredential(
    id: string,
    expectedRevision: number,
    reference: string,
    slot: "inference" | "management",
  ): Promise<ProviderHealth> {
    return this.request<WireProvider>(`providers/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        expected_revision: expectedRevision,
        changes: {
          [slot === "management" ? "openrouter_management_secret_ref" : "secret_ref"]: reference,
        },
      }),
    }).then(mapProvider);
  }

  getRuntimeUsage(refresh = false, signal?: AbortSignal): Promise<RuntimeUsageResponse> {
    type WireUsage = {
      generated_at: string;
      items: Array<{
        kind: "provider" | "harness"; profile_id: string; name: string;
        provider_type: string; enabled: boolean;
        recorded: { input_tokens: number; output_tokens: number; total_tokens: number; cached_input_tokens: number; turns: number; scope: string; pending?: boolean };
        vendor: {
          state: "available" | "unavailable" | "error"; source: string; detail: string;
          checked_at: string | null;
          balances: Array<{ label: string; currency: string | null; remaining: number | null; used: number | null; limit: number | null; display_value: string | null; note: string | null }>;
          windows: Array<{ label: string; used_percent: number; duration_minutes: number | null; resets_at: string | null }>;
          ordinary_usage_allowed: boolean | null;
        };
      }>;
    };
    return this.request<WireUsage>(`runtime-usage${refresh ? "?refresh=true" : ""}`, { signal }).then((value) => ({
      generatedAt: value.generated_at,
      items: value.items.map((item) => ({
        kind: item.kind, profileId: item.profile_id, name: item.name,
        providerType: item.provider_type, enabled: item.enabled,
        recorded: {
          inputTokens: item.recorded.input_tokens,
          outputTokens: item.recorded.output_tokens,
          totalTokens: item.recorded.total_tokens,
          cachedInputTokens: item.recorded.cached_input_tokens,
          turns: item.recorded.turns,
          scope: item.recorded.scope,
          pending: item.recorded.pending === true,
        },
        vendor: {
          state: item.vendor.state, source: item.vendor.source, detail: item.vendor.detail,
          checkedAt: item.vendor.checked_at ?? undefined,
          balances: item.vendor.balances.map((balance) => ({
            label: balance.label, currency: balance.currency ?? undefined,
            remaining: balance.remaining ?? undefined, used: balance.used ?? undefined,
            limit: balance.limit ?? undefined, displayValue: balance.display_value ?? undefined,
            note: balance.note ?? undefined,
          })),
          windows: item.vendor.windows.map((window) => ({
            label: window.label, usedPercent: window.used_percent,
            durationMinutes: window.duration_minutes ?? undefined,
            resetsAt: window.resets_at ?? undefined,
          })),
          ordinaryUsageAllowed: item.vendor.ordinary_usage_allowed ?? undefined,
        },
      })),
    }));
  }

  listProviderCatalog(signal?: AbortSignal): Promise<ProviderCatalogEntry[]> {
    return this.request<WireProviderCatalogEntry[]>("provider-catalog", {
      signal,
    }).then((items) => items.map(mapProviderCatalog));
  }

  discoverLocalProviders(
    signal?: AbortSignal,
  ): Promise<LocalProviderDetection[]> {
    return this.request<WireLocalProviderDetection[]>(
      "providers/discover-local",
      { signal },
    ).then((items) => items.map(mapLocalProviderDetection));
  }

  createProvider(body: ProviderCreateRequest): Promise<ProviderHealth> {
    const defaultModel = configuredDefaultModel(body.defaultModel);
    const modelAllowlist = configuredModelAllowlist(
      body.modelAllowlist,
      defaultModel,
    );
    const credentialEnv = body.credentialEnv?.trim().replace(/^env:/, "");
    return this.request<WireProvider>("providers", {
      method: "POST",
      body: JSON.stringify({
        name: body.name.trim(),
        provider_type: body.providerType,
        endpoint: body.endpoint?.trim() || null,
        enabled: true,
        is_local: body.local,
        secret_ref:
          body.credentialRef ?? (credentialEnv ? `env:${credentialEnv}` : null),
        ...(body.openrouterManagementSecretRef !== undefined
          ? { openrouter_management_secret_ref: body.openrouterManagementSecretRef }
          : {}),
        model_allowlist: modelAllowlist,
        capabilities: { streaming: true },
        privacy: {
          local_only: body.local,
          permits_sensitive_data: body.permitsSensitiveData === true,
          auto_share_tool_results:
            body.permitsSensitiveData === true &&
            body.autoShareToolResults === true,
        },
        metadata: {
          ...(defaultModel ? { default_model: defaultModel } : {}),
          ...(body.options && Object.keys(body.options).length
            ? { options: body.options }
            : {}),
        },
      }),
    }).then(mapProvider);
  }

  updateProvider(
    id: string,
    body: ProviderUpdateRequest,
  ): Promise<ProviderHealth> {
    const defaultModel = configuredDefaultModel(body.defaultModel);
    const modelAllowlist = configuredModelAllowlist(
      body.modelAllowlist,
      defaultModel,
    );
    const credentialEnv = body.credentialEnv?.trim().replace(/^env:/, "");
    const metadata = { ...(body.metadata ?? {}) };
    delete metadata.default_model;
    delete metadata.options;
    if (defaultModel) metadata.default_model = defaultModel;
    if (body.options && Object.keys(body.options).length)
      metadata.options = body.options;
    return this.request<WireProvider>(`providers/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        changes: {
          name: body.name.trim(),
          endpoint: body.endpoint?.trim() || null,
          secret_ref:
            body.credentialRef ??
            (credentialEnv ? `env:${credentialEnv}` : null),
          ...(body.openrouterManagementSecretRef !== undefined
            ? { openrouter_management_secret_ref: body.openrouterManagementSecretRef }
            : {}),
          model_allowlist: modelAllowlist,
          privacy: {
            local_only: body.local,
            retention: body.retention ?? null,
            residency: body.residency,
            permits_sensitive_data: body.permitsSensitiveData,
            auto_share_tool_results:
              body.permitsSensitiveData && body.autoShareToolResults === true,
          },
          metadata,
        },
        expected_revision: body.expectedRevision,
      }),
    }).then(mapProvider);
  }

  /** Record or revoke standing consent for sending tool results to a provider. */
  setProviderToolResultSharing(
    provider: ProviderHealth,
    always: boolean,
  ): Promise<ProviderHealth> {
    return this.request<WireProvider>(
      `providers/${encodeURIComponent(provider.id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          changes: {
            privacy: {
              local_only: provider.local,
              retention: provider.retention ?? null,
              residency: provider.residency,
              permits_sensitive_data: provider.permitsSensitiveData,
              auto_share_tool_results: provider.permitsSensitiveData && always,
            },
          },
          expected_revision: provider.revision,
        }),
      },
    ).then(mapProvider);
  }

  setProviderEnabled(
    id: string,
    enabled: boolean,
    expectedRevision: number,
  ): Promise<ProviderHealth> {
    return this.request<WireProvider>(`providers/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({
        changes: { enabled },
        expected_revision: expectedRevision,
      }),
    }).then(mapProvider);
  }

  /** Hold or release a provider or harness: a held runtime receives no new work. */
  setRuntimeHold(
    kind: "providers" | "harnesses",
    id: string,
    held: boolean,
    reason?: string,
  ): Promise<WireProvider | WireHarnessProfile> {
    return this.request<WireProvider | WireHarnessProfile>(`${kind}/${encodeURIComponent(id)}/hold`, {
      method: held ? "POST" : "DELETE",
      ...(held ? { body: JSON.stringify({ reason: reason?.trim() || null }) } : {}),
    });
  }

  setProviderHold(id: string, held: boolean, reason?: string): Promise<ProviderHealth> {
    return this.setRuntimeHold("providers", id, held, reason).then((value) => mapProvider(value as WireProvider));
  }

  setHarnessHold(id: string, held: boolean, reason?: string): Promise<HarnessProfile> {
    return this.setRuntimeHold("harnesses", id, held, reason).then((value) => mapHarnessProfile(value as WireHarnessProfile));
  }

  async deleteProvider(id: string, expectedRevision: number): Promise<void> {
    await this.request<void>(`providers/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "If-Match": String(expectedRevision) },
    });
  }

  /** OpenRouter's public provider directory, fetched and cached by Core. */
  listOpenRouterUpstreamProviders(
    signal?: AbortSignal,
  ): Promise<UpstreamProviderOption[]> {
    return this.request<unknown>("providers/openrouter/upstream-providers", {
      signal,
    }).then(mapUpstreamProviders);
  }

  refreshProviderHealth(
    id: string,
    signal?: AbortSignal,
  ): Promise<ProviderRuntimeHealth> {
    return this.request<WireProviderRuntimeHealth>(
      `providers/${encodeURIComponent(id)}/health`,
      { method: "POST", signal },
    ).then(mapProviderRuntimeHealth);
  }

  refreshOpenRouterCredits(
    providerId: string,
    signal?: AbortSignal,
  ): Promise<OpenRouterCreditSnapshot> {
    return this.request<WireOpenRouterCreditSnapshot>(
      `providers/${encodeURIComponent(providerId)}/openrouter/credits/refresh`,
      { method: "POST", signal },
    ).then(mapOpenRouterCreditSnapshot);
  }

  async verifyProviderCapabilities(
    id: string,
    model: string,
    expectedRevision: number,
    signal?: AbortSignal,
  ): Promise<ProviderHealth> {
    await this.request<WireProviderVerificationResponse>(
      `providers/${encodeURIComponent(id)}/capabilities/verify`,
      {
        method: "POST",
        signal,
        body: JSON.stringify({ model, expected_revision: expectedRevision }),
      },
    );
    return this.getProvider(id);
  }

  listKnowledgeSources(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<Page<KnowledgeSource>> {
    return this.listAll<WireKnowledgeSource>(
      "knowledge",
      signal,
      engagementId,
    ).then((items) => page(items.map(mapKnowledgeSource)));
  }

  listChatSubagents(sessionId: string, signal?: AbortSignal): Promise<ChatSubagentView[]> {
    return this.request<{ subagents: WireChatSubagent[] }>(
      `chat/sessions/${encodeURIComponent(sessionId)}/subagents`,
      { signal },
    ).then((value) => (value.subagents ?? []).map(mapChatSubagent));
  }

  /** ``listChatSubagents`` for a poll: undefined when Core answered 304. */
  async listChatSubagentsIfChanged(
    sessionId: string,
    etag: string | undefined,
    signal?: AbortSignal,
  ): Promise<{ items: ChatSubagentView[]; etag?: string } | undefined> {
    const answer = await this.requestIfChanged<{ subagents: WireChatSubagent[] }>(
      `chat/sessions/${encodeURIComponent(sessionId)}/subagents`,
      etag,
      { signal },
    );
    return answer && { items: (answer.value.subagents ?? []).map(mapChatSubagent), etag: answer.etag };
  }

  stopChatSubagent(sessionId: string, subagentId: string, signal?: AbortSignal): Promise<ChatSubagentView> {
    return this.request<WireChatSubagent>(
      `chat/sessions/${encodeURIComponent(sessionId)}/subagents/${encodeURIComponent(subagentId)}/stop`,
      { method: "POST", signal },
    ).then(mapChatSubagent);
  }

  stopAllChatSubagents(sessionId: string, signal?: AbortSignal): Promise<ChatSubagentView[]> {
    return this.request<{ subagents: WireChatSubagent[] }>(
      `chat/sessions/${encodeURIComponent(sessionId)}/subagents/stop`,
      { method: "POST", signal },
    ).then((value) => (value.subagents ?? []).map(mapChatSubagent));
  }

  listStructuredResults(
    projectId: string,
    options: { stream?: string; chatSessionId?: string; limit?: number; offset?: number } = {},
    signal?: AbortSignal,
  ): Promise<StructuredResultSummary[]> {
    const query = new URLSearchParams();
    if (options.stream) query.set("stream", options.stream);
    if (options.chatSessionId) query.set("chat_session_id", options.chatSessionId);
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    if (options.offset !== undefined) query.set("offset", String(options.offset));
    const suffix = query.toString();
    return this.request<WireStructuredResultSummary[]>(
      `projects/${encodeURIComponent(projectId)}/structured-results${suffix ? `?${suffix}` : ""}`,
      { signal },
    ).then((items) => items.map(mapStructuredResultSummary));
  }

  /** ``listStructuredResults`` for a poll: undefined when Core answered 304. */
  async listStructuredResultsIfChanged(
    projectId: string,
    options: { stream?: string; chatSessionId?: string; limit?: number; offset?: number },
    etag: string | undefined,
    signal?: AbortSignal,
  ): Promise<{ items: StructuredResultSummary[]; etag?: string } | undefined> {
    const query = new URLSearchParams();
    if (options.stream) query.set("stream", options.stream);
    if (options.chatSessionId) query.set("chat_session_id", options.chatSessionId);
    if (options.limit !== undefined) query.set("limit", String(options.limit));
    if (options.offset !== undefined) query.set("offset", String(options.offset));
    const suffix = query.toString();
    const answer = await this.requestIfChanged<WireStructuredResultSummary[]>(
      `projects/${encodeURIComponent(projectId)}/structured-results${suffix ? `?${suffix}` : ""}`,
      etag,
      { signal },
    );
    return answer && { items: answer.value.map(mapStructuredResultSummary), etag: answer.etag };
  }

  getStructuredResult(projectId: string, resultId: string, signal?: AbortSignal): Promise<StructuredResultRecord> {
    return this.request<WireStructuredResult>(
      `projects/${encodeURIComponent(projectId)}/structured-results/${encodeURIComponent(resultId)}`,
      { signal },
      undefined,
      parseExactJson,
    ).then(mapStructuredResult);
  }

  publishStructuredResult(
    projectId: string,
    body: { title: string; result: unknown; summary?: string; producer?: string; stream?: string; labels?: string[]; hints?: unknown },
    signal?: AbortSignal,
  ): Promise<StructuredResultRecord> {
    return this.request<{ result: WireStructuredResult }>(
      `projects/${encodeURIComponent(projectId)}/structured-results`,
      {
        method: "POST",
        signal,
        body: JSON.stringify({
          title: body.title,
          result: body.result,
          summary: body.summary ?? "",
          producer: body.producer ?? "",
          origin: "operator",
          stream: body.stream,
          labels: body.labels ?? [],
          hints: body.hints ?? null,
        }),
      },
      undefined,
      parseExactJson,
    ).then((value) => mapStructuredResult(value.result));
  }

  async deleteStructuredResult(projectId: string, resultId: string, signal?: AbortSignal): Promise<void> {
    await this.request<void>(
      `projects/${encodeURIComponent(projectId)}/structured-results/${encodeURIComponent(resultId)}`,
      { method: "DELETE", signal },
    );
  }

  async deleteStructuredResultAtRevision(projectId: string, resultId: string, expectedRevision: number): Promise<void> {
    await this.request<void>(
      `projects/${encodeURIComponent(projectId)}/structured-results/${encodeURIComponent(resultId)}?expected_revision=${expectedRevision}`,
      {method: "DELETE"},
    );
  }

  listLibraryItems(signal?: AbortSignal): Promise<Page<LibraryItem>> {
    return this.listAll<WireLibraryItem>("library/items", signal)
      .then((items) => page(items.map(mapLibraryItem)));
  }

  getLibraryItem(id: string, signal?: AbortSignal): Promise<LibraryItem> {
    return this.request<WireLibraryItem>(`library/items/${encodeURIComponent(id)}`, { signal }).then(mapLibraryItem);
  }

  ingestLibraryItem(
    body: LibraryIngestRequest,
    signal?: AbortSignal,
  ): Promise<LibraryItem> {
    return this.request<WireLibraryItem>("library/items/ingest", {
      method: "POST",
      signal,
      body: JSON.stringify({
        filename: body.filename,
        media_type: body.mediaType,
        content_base64: body.contentBase64,
      }),
    }).then(mapLibraryItem);
  }

  reindexLibraryItem(id: string, signal?: AbortSignal): Promise<LibraryItem> {
    return this.request<WireLibraryItem>(
      `library/items/${encodeURIComponent(id)}/reindex`,
      { method: "POST", signal },
    ).then(mapLibraryItem);
  }

  reindexLibraryItemAtRevision(id: string, expectedRevision: number, signal?: AbortSignal): Promise<LibraryItem> {
    return this.request<WireLibraryItem>(
      `library/items/${encodeURIComponent(id)}/reindex?expected_revision=${expectedRevision}`,
      { method: "POST", signal },
    ).then(mapLibraryItem);
  }

  async deleteLibraryItem(id: string, signal?: AbortSignal): Promise<void> {
    await this.request<void>(`library/items/${encodeURIComponent(id)}`, {
      method: "DELETE",
      signal,
    });
  }

  async deleteLibraryItemAtRevision(id: string, expectedRevision: number, signal?: AbortSignal): Promise<void> {
    await this.request<void>(`library/items/${encodeURIComponent(id)}?expected_revision=${expectedRevision}`, {
      method: "DELETE",
      signal,
    });
  }

  getKnowledgeIndexStatus(signal?: AbortSignal): Promise<KnowledgeIndexStatus> {
    return this.request<WireKnowledgeIndexStatus>("knowledge/index-status", {
      signal,
    }).then((value) => ({
      backend: value.backend,
      state: value.state,
      model: value.model,
      downloadedBytes: numberField(value.downloaded_bytes),
      totalBytes: numberField(value.total_bytes),
      detail: typeof value.detail === "string" ? value.detail : undefined,
      ...(value.reranker && typeof value.reranker === "object"
        ? {
            reranker: {
              state: value.reranker.state,
              model: value.reranker.model,
              downloadedBytes: numberField(value.reranker.downloaded_bytes),
              totalBytes: numberField(value.reranker.total_bytes),
              detail: typeof value.reranker.detail === "string" ? value.reranker.detail : undefined,
            },
          }
        : {}),
    }));
  }

  ingestKnowledgeSource(
    body: KnowledgeIngestRequest,
    signal?: AbortSignal,
  ): Promise<KnowledgeSource> {
    return this.request<WireKnowledgeSource>("knowledge/ingest", {
      method: "POST",
      signal,
      body: JSON.stringify({
        engagement_id: body.engagementId,
        filename: body.filename,
        media_type: body.mediaType,
        content_base64: body.contentBase64,
      }),
    }).then(mapKnowledgeSource);
  }

  ingestKnowledgeUrlSource(
    body: KnowledgeUrlIngestRequest,
    signal?: AbortSignal,
  ): Promise<KnowledgeSource> {
    return this.request<WireKnowledgeSource>("knowledge/ingest-url", {
      method: "POST",
      signal,
      body: JSON.stringify({
        engagement_id: body.engagementId,
        url: body.url,
      }),
    }).then(mapKnowledgeSource);
  }

  reindexKnowledgeSource(
    id: string,
    signal?: AbortSignal,
  ): Promise<KnowledgeSource> {
    return this.request<WireKnowledgeSource>(
      `knowledge/${encodeURIComponent(id)}/reindex`,
      {
        method: "POST",
        signal,
      },
    ).then(mapKnowledgeSource);
  }

  getKnowledgeSource(id: string): Promise<KnowledgeSource & {revision: number}> {
    return this.request<WireKnowledgeSource>(`knowledge/${encodeURIComponent(id)}`)
      .then(value => ({...mapKnowledgeSource(value), revision: value.revision}));
  }

  reindexKnowledgeSourceAtRevision(id: string, projectId: string, revision: number): Promise<KnowledgeSource> {
    return this.request<WireKnowledgeSource>(`knowledge/${encodeURIComponent(id)}/reindex?engagement_id=${encodeURIComponent(projectId)}`, {
      method: "POST", headers: {"If-Match": String(revision)},
    }).then(mapKnowledgeSource);
  }

  async deleteKnowledgeSourceAtRevision(id: string, projectId: string, revision: number): Promise<void> {
    await this.request(`knowledge/${encodeURIComponent(id)}?engagement_id=${encodeURIComponent(projectId)}`, {
      method: "DELETE", headers: {"If-Match": String(revision)},
    });
  }

  async deleteKnowledgeSource(id: string, signal?: AbortSignal): Promise<void> {
    await this.request<void>(`knowledge/${encodeURIComponent(id)}`, {
      method: "DELETE",
      signal,
    });
  }

  async getArtifactContent(id: string, signal?: AbortSignal): Promise<Blob> {
    const headers = new Headers({ Accept: "*/*" });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/artifacts/${encodeURIComponent(id)}/content`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) throw await responseError(response);
    return response.blob();
  }

  containerTerminalCapabilities(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalCapabilities> {
    return this.request<WireContainerTerminalCapabilities>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminal/capabilities`,
      { signal },
    ).then((value) => ({
      engagementId: value.engagement_id,
      ready: value.ready,
      detail: value.detail ?? undefined,
      errorCode: value.error_code ?? undefined,
      workspaceEntries: value.workspace_entries ?? undefined,
      workspaceMaxEntries: value.workspace_max_entries ?? undefined,
      sourceImage: value.source_image,
      installedPackages: value.installed_packages,
      network: mapContainerTerminalNetwork(value.network),
      security: mapContainerTerminalSecurity(value.security),
      workspace: value.workspace,
      limits: mapExecutionLimits(value.limits),
      idleTimeoutSeconds: value.idle_timeout_seconds,
      freshContainer: value.fresh_container,
    }));
  }

  terminalRecordingTools(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<TerminalRecordingTools> {
    return this.request<WireTerminalRecordingTools>(
      `engagements/${encodeURIComponent(engagementId)}/terminal/recording-tools`,
      { signal },
    ).then(mapTerminalRecordingTools);
  }

  updateTerminalRecordingTools(
    engagementId: string,
    update: {
      customTools: string[];
      disabledTools: string[];
      expectedRevision: number;
      expectedManifestSha256?: string;
    },
  ): Promise<TerminalRecordingTools> {
    return this.request<WireTerminalRecordingTools>(
      `engagements/${encodeURIComponent(engagementId)}/terminal/recording-tools`,
      {
        method: "PUT",
        body: JSON.stringify({
          custom_tools: update.customTools,
          disabled_tools: update.disabledTools,
          expected_revision: update.expectedRevision,
          expected_manifest_sha256: update.expectedManifestSha256,
        }),
      },
    ).then(mapTerminalRecordingTools);
  }

  terminalCommandHistoryStatus(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<TerminalCommandHistoryStatus> {
    return this.request<{
      engagement_id: string;
      enabled: boolean;
      capture_mode: "selected_tools";
      record_count: number;
      recorded_output_count: number;
      metadata_only_count: number;
      classification_failure_count: number;
      degraded_count: number;
      truncated_count: number;
      audit_gap_count: number;
      captured_output_bytes: number;
      retention_days?: number | null;
      max_records?: number | null;
      oldest_recorded_at?: string | null;
      newest_recorded_at?: string | null;
    }>(
      `engagements/${encodeURIComponent(engagementId)}/terminal/commands/status`,
      { signal },
    ).then((value) => ({
      engagementId: value.engagement_id,
      enabled: value.enabled,
      captureMode: value.capture_mode,
      recordCount: value.record_count,
      recordedOutputCount: value.recorded_output_count,
      metadataOnlyCount: value.metadata_only_count,
      classificationFailureCount: value.classification_failure_count,
      degradedCount: value.degraded_count,
      truncatedCount: value.truncated_count,
      auditGapCount: value.audit_gap_count,
      capturedOutputBytes: value.captured_output_bytes,
      retentionDays: value.retention_days ?? undefined,
      maxRecords: value.max_records ?? undefined,
      oldestRecordedAt: value.oldest_recorded_at ?? undefined,
      newestRecordedAt: value.newest_recorded_at ?? undefined,
    }));
  }

  listTerminalCommands(
    engagementId: string,
    search = "",
    offset = 0,
    limit = 100,
    signal?: AbortSignal,
  ): Promise<TerminalCommandPage> {
    const params = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
    });
    if (search) params.set("search", search);
    return this.request<{
      records: Array<{
        id: string;
        engagement_id: string;
        session_id: string;
        operator_id?: string | null;
        shell_sequence?: string | null;
        command: string;
        command_sha256?: string | null;
        cwd: string;
        status: TerminalCommandRecord["status"];
        exit_code?: number | null;
        started_at?: string | null;
        completed_at?: string | null;
        occurred_at: string;
        raw_output_available: boolean;
        redacted_output_available: boolean;
        observed_output_bytes: number;
        captured_output_bytes: number;
        output_sha256?: string | null;
        output_truncated: boolean;
        output_preview: string;
        capture_error?: string | null;
        capture_decision: TerminalCommandRecord["captureDecision"];
        matched_tools: string[];
        recording_policy_revision?: number | null;
        runtime_image_digest?: string | null;
      }>;
      total: number;
      offset: number;
      limit: number;
      next_offset?: number | null;
    }>(
      `engagements/${encodeURIComponent(engagementId)}/terminal/commands?${params}`,
      { signal },
    ).then((value) => ({
      records: value.records.map((record) => ({
        id: record.id,
        engagementId: record.engagement_id,
        sessionId: record.session_id,
        operatorId: record.operator_id ?? undefined,
        shellSequence: record.shell_sequence ?? undefined,
        command: record.command,
        commandSha256: record.command_sha256 ?? undefined,
        cwd: record.cwd,
        status: record.status,
        exitCode: record.exit_code ?? undefined,
        startedAt: record.started_at ?? undefined,
        completedAt: record.completed_at ?? undefined,
        occurredAt: record.occurred_at,
        rawOutputAvailable: record.raw_output_available,
        redactedOutputAvailable: record.redacted_output_available,
        observedOutputBytes: record.observed_output_bytes,
        capturedOutputBytes: record.captured_output_bytes,
        outputSha256: record.output_sha256 ?? undefined,
        outputTruncated: record.output_truncated,
        outputPreview: record.output_preview,
        captureError: record.capture_error ?? undefined,
        captureDecision: record.capture_decision,
        matchedTools: record.matched_tools,
        recordingPolicyRevision: record.recording_policy_revision ?? undefined,
        runtimeImageDigest: record.runtime_image_digest ?? undefined,
      })),
      total: value.total,
      offset: value.offset,
      limit: value.limit,
      nextOffset: value.next_offset ?? undefined,
    }));
  }

  setTerminalCommandHistoryEnabled(
    engagementId: string,
    enabled: boolean,
  ): Promise<TerminalCommandHistoryStatus> {
    return this.request<{
      engagement_id: string;
      enabled: boolean;
      capture_mode: "selected_tools";
      record_count: number;
      recorded_output_count: number;
      metadata_only_count: number;
      classification_failure_count: number;
      degraded_count: number;
      truncated_count: number;
      audit_gap_count: number;
      captured_output_bytes: number;
      retention_days?: number | null;
      max_records?: number | null;
      oldest_recorded_at?: string | null;
      newest_recorded_at?: string | null;
    }>(
      `engagements/${encodeURIComponent(engagementId)}/terminal/commands/status`,
      {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      },
    ).then((value) => ({
      engagementId: value.engagement_id,
      enabled: value.enabled,
      captureMode: value.capture_mode,
      recordCount: value.record_count,
      recordedOutputCount: value.recorded_output_count,
      metadataOnlyCount: value.metadata_only_count,
      classificationFailureCount: value.classification_failure_count,
      degradedCount: value.degraded_count,
      truncatedCount: value.truncated_count,
      auditGapCount: value.audit_gap_count,
      capturedOutputBytes: value.captured_output_bytes,
      retentionDays: value.retention_days ?? undefined,
      maxRecords: value.max_records ?? undefined,
      oldestRecordedAt: value.oldest_recorded_at ?? undefined,
      newestRecordedAt: value.newest_recorded_at ?? undefined,
    }));
  }

  async clearTerminalCommands(engagementId: string): Promise<number> {
    const result = await this.request<{
      engagement_id: string;
      cleared: number;
    }>(`engagements/${encodeURIComponent(engagementId)}/terminal/commands`, {
      method: "DELETE",
    });
    return result.cleared;
  }

  async terminalCommandOutput(
    engagementId: string,
    commandId: string,
    raw = false,
    signal?: AbortSignal,
  ): Promise<Blob> {
    const headers = new Headers({
      Accept: raw ? "application/octet-stream" : "text/plain",
    });
    if (raw) headers.set("X-Nebula-Sensitive-Data-Acknowledged", "true");
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const chunks: ArrayBuffer[] = [];
    let offset = 0;
    while (true) {
      const response = await this.fetchImpl(
        `${this.baseUrl}/engagements/${encodeURIComponent(engagementId)}/terminal/commands/${encodeURIComponent(commandId)}/output?raw=${raw ? "true" : "false"}&offset=${offset}&limit=262144`,
        { headers, signal, credentials: "same-origin" },
      );
      if (!response.ok) throw await responseError(response);
      chunks.push(await response.arrayBuffer());
      const total = Number(response.headers.get("X-Nebula-Output-Total"));
      const next = Number(response.headers.get("X-Nebula-Output-Next"));
      if (
        !Number.isFinite(total) ||
        !Number.isFinite(next) ||
        next >= total ||
        next <= offset
      )
        break;
      offset = next;
    }
    return new Blob(chunks, {
      type: raw ? "application/octet-stream" : "text/plain;charset=utf-8",
    });
  }

  preflightContainerTerminal(
    body: ContainerTerminalRequest,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalPreflight> {
    return this.request<WireContainerTerminalPreflight>(
      "container-terminal/preflight",
      {
        method: "POST",
        signal,
        body: JSON.stringify(terminalBody(body)),
      },
    ).then(mapContainerTerminalPreflight);
  }

  startContainerTerminal(
    body: ContainerTerminalRequest,
    preview: Pick<
      ContainerTerminalPreflight,
      "previewToken" | "previewFingerprint"
    >,
    clientIdempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalSession> {
    return this.request<WireContainerTerminalSession>(
      "container-terminal/sessions",
      {
        method: "POST",
        signal,
        body: JSON.stringify({
          ...terminalBody(body),
          preview_token: preview.previewToken,
          preview_fingerprint: preview.previewFingerprint,
          client_idempotency_key: clientIdempotencyKey,
        }),
      },
    ).then(mapContainerTerminalSession);
  }

  recoverContainerTerminal(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalRecovery> {
    return this.request<WireContainerTerminalRecovery>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminal/recover`,
      { method: "POST", signal },
    ).then((value) => ({
      active: value.active,
      session: value.session
        ? mapContainerTerminalSession(value.session)
        : undefined,
      runtime: value.runtime
        ? mapContainerTerminalRuntime(value.runtime)
        : undefined,
      network: value.network
        ? mapContainerTerminalNetwork(value.network)
        : undefined,
    }));
  }

  recoverContainerTerminals(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalRecoveryList> {
    return this.request<WireContainerTerminalRecoveryList>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminals/recover`,
      { method: "POST", signal },
    ).then((value) => ({
      sessions: value.sessions.map((item) => ({
        session: mapContainerTerminalSession(item.session),
        runtime: mapContainerTerminalRuntime(item.runtime),
        network: item.network
          ? mapContainerTerminalNetwork(item.network)
          : { mode: "unrestricted", runtimeNetwork: "bridge", publishedPorts: [] },
      })),
    }));
  }

  listProjectContainerTerminals(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<TerminalSessionList> {
    return this.request<WireTerminalSessionList>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminals`,
      { signal },
    ).then(mapTerminalSessionList);
  }

  closeProjectContainerTerminal(
    engagementId: string,
    sessionId: string,
    expectedCreatedAt: string,
    signal?: AbortSignal,
  ): Promise<TerminalSessionList> {
    return this.request<WireTerminalSessionList>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminals/${encodeURIComponent(sessionId)}/close`,
      {
        method: "POST",
        signal,
        body: JSON.stringify({ expected_created_at: expectedCreatedAt }),
      },
    ).then(mapTerminalSessionList);
  }

  containerTerminalCapacity(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalCapacity> {
    return this.request<WireContainerTerminalCapacity>(
      `container-terminal/capacity?${new URLSearchParams({engagement_id: engagementId})}`,
      { signal },
    ).then((value) => ({
      activeSessions: value.active_sessions,
      availableSessions: value.available_sessions,
      maxActiveSessions: value.max_active_sessions,
    }));
  }

  containerTerminalPublicIp(
    engagementId: string,
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalPublicIpStatus> {
    return this.request<WireContainerTerminalPublicIpStatus>(
      `container-terminals/${encodeURIComponent(sessionId)}/public-ip?${new URLSearchParams({engagement_id: engagementId})}`,
      { signal },
    ).then((value) => ({
      address: value.address,
      observedAt: value.observed_at,
      stale: value.stale,
    }));
  }

  engagementContainerTerminalPublicIp(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ContainerTerminalPublicIpStatus> {
    return this.request<WireContainerTerminalPublicIpStatus>(
      `engagements/${encodeURIComponent(engagementId)}/container-terminal/public-ip`,
      { signal },
    ).then((value) => ({
      address: value.address,
      observedAt: value.observed_at,
      stale: value.stale,
    }));
  }

  /** The project tells a public API worker which project worker holds the terminal. */
  closeContainerTerminal(
    engagementId: string,
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<void> {
    return this.request<void>(
      `container-terminals/${encodeURIComponent(sessionId)}?${new URLSearchParams({engagement_id: engagementId})}`,
      { method: "DELETE", signal },
    );
  }

  executionCapabilities(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ExecutionCapabilities> {
    return this.request<WireExecutionCapabilities>(
      `engagements/${encodeURIComponent(engagementId)}/execution-capabilities`,
      { signal },
    ).then((value) => ({
      engagementId: value.engagement_id,
      ready: value.ready,
      runtimes: value.runtimes.map((runtime) => ({
        language: runtime.language,
        aliases: runtime.aliases,
        offline: runtime.offline,
        scopedNetwork: runtime.scoped_network,
        unrestrictedNetwork: runtime.unrestricted_network,
        detail: runtime.detail ?? undefined,
      })),
      limits: mapExecutionLimits(value.limits),
      workspace: value.workspace,
    }));
  }

  preflightExecution(
    body: ExecutionRequest,
    signal?: AbortSignal,
  ): Promise<ExecutionPreflight> {
    return this.request<WireExecutionPreflight>("executions/preflight", {
      method: "POST",
      signal,
      body: JSON.stringify(executionBody(body)),
    }).then(mapExecutionPreflight);
  }

  startExecution(
    body: ExecutionRequest,
    preview: Pick<ExecutionPreflight, "previewToken" | "previewFingerprint">,
    clientIdempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<OperatorExecution> {
    return this.request<WireOperatorExecution>("executions", {
      method: "POST",
      signal,
      body: JSON.stringify({
        ...executionBody(body),
        preview_token: preview.previewToken,
        preview_fingerprint: preview.previewFingerprint,
        client_idempotency_key: clientIdempotencyKey,
      }),
    }).then(mapOperatorExecution);
  }

  listExecutions(
    engagementId: string,
    options: {
      offset?: number;
      limit?: number;
      status?: string;
      language?: string;
      operatorId?: string;
      dateFrom?: string;
      dateTo?: string;
      query?: string;
    } = {},
    signal?: AbortSignal,
  ): Promise<Page<OperatorExecution>> {
    const parameters = new URLSearchParams({
      offset: String(options.offset ?? 0),
      limit: String(options.limit ?? 100),
    });
    if (options.status) parameters.set("status", options.status);
    if (options.language) parameters.set("language", options.language);
    if (options.operatorId) parameters.set("operator_id", options.operatorId);
    if (options.dateFrom) parameters.set("date_from", options.dateFrom);
    if (options.dateTo) parameters.set("date_to", options.dateTo);
    if (options.query) parameters.set("query", options.query);
    return this.request<WireOperatorExecution[]>(
      `engagements/${encodeURIComponent(engagementId)}/executions?${parameters}`,
      { signal },
    ).then((items) => page(items.map(mapOperatorExecution)));
  }

  getExecution(id: string, signal?: AbortSignal): Promise<OperatorExecution> {
    return this.request<WireOperatorExecution>(
      `executions/${encodeURIComponent(id)}`,
      { signal },
    ).then(mapOperatorExecution);
  }

  cancelExecution(
    id: string,
    signal?: AbortSignal,
  ): Promise<OperatorExecution> {
    return this.request<WireOperatorExecution>(
      `executions/${encodeURIComponent(id)}/cancel`,
      {
        method: "POST",
        signal,
      },
    ).then(mapOperatorExecution);
  }

  generateExecutionDraft(
    executionId: string,
    providerId: string,
    model: string,
    cloudConfirmed: boolean,
    modes?: PostToolAssistantConfig,
    automatic = false,
  ): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(
      `executions/${encodeURIComponent(executionId)}/draft-notes`,
      {
        method: "POST",
        body: JSON.stringify({
          provider_id: providerId,
          backend_kind: modes?.backendKind ?? "provider",
          harness_profile_id: modes?.harnessProfileId,
          model,
          cloud_confirmed: cloudConfirmed,
          suggest_next_steps: modes?.suggestNextSteps ?? false,
          take_notes: modes?.takeNotes ?? true,
          automatic,
        }),
      },
    ).then(mapGeneratedDraft);
  }

  generateMissionDraft(
    runId: string,
    providerId: string,
    model: string,
    cloudConfirmed: boolean,
    modes?: PostToolAssistantConfig,
    automatic = false,
  ): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(
      `runs/${encodeURIComponent(runId)}/draft-notes`,
      {
        method: "POST",
        body: JSON.stringify({
          provider_id: providerId,
          backend_kind: modes?.backendKind ?? "provider",
          harness_profile_id: modes?.harnessProfileId,
          model,
          cloud_confirmed: cloudConfirmed,
          suggest_next_steps: modes?.suggestNextSteps ?? false,
          take_notes: modes?.takeNotes ?? true,
          automatic,
        }),
      },
    ).then(mapGeneratedDraft);
  }

  getPostToolAssistant(engagementId: string): Promise<PostToolAssistantConfig> {
    return this.request<{ suggest_next_steps: boolean; take_notes: boolean; backend_kind: "provider" | "harness"; provider_id?: string | null; harness_profile_id?: string | null; model?: string | null; cloud_confirmed: boolean; revision: number }>(
      `engagements/${encodeURIComponent(engagementId)}/post-tool-assistant`,
    ).then((value) => ({ revision: value.revision, suggestNextSteps: value.suggest_next_steps, takeNotes: value.take_notes, backendKind: value.backend_kind, providerId: value.provider_id ?? undefined, harnessProfileId: value.harness_profile_id ?? undefined, model: value.model ?? undefined, cloudConfirmed: value.cloud_confirmed }));
  }

  setPostToolAssistant(engagementId: string, config: PostToolAssistantConfig): Promise<PostToolAssistantConfig> {
    return this.request<{ suggest_next_steps: boolean; take_notes: boolean; backend_kind: "provider" | "harness"; provider_id?: string | null; harness_profile_id?: string | null; model?: string | null; cloud_confirmed: boolean; revision: number }>(
      `engagements/${encodeURIComponent(engagementId)}/post-tool-assistant`, {
        method: "PUT", body: JSON.stringify({ suggest_next_steps: config.suggestNextSteps, take_notes: config.takeNotes, backend_kind: config.backendKind, provider_id: config.providerId, harness_profile_id: config.harnessProfileId, model: config.model, cloud_confirmed: config.cloudConfirmed, expected_revision: config.revision }),
      },
    ).then((value) => ({ revision: value.revision, suggestNextSteps: value.suggest_next_steps, takeNotes: value.take_notes, backendKind: value.backend_kind, providerId: value.provider_id ?? undefined, harnessProfileId: value.harness_profile_id ?? undefined, model: value.model ?? undefined, cloudConfirmed: value.cloud_confirmed }));
  }

  listPostToolResults(engagementId: string): Promise<GeneratedDraft[]> {
    return this.request<WireGeneratedDraft[]>(`engagements/${encodeURIComponent(engagementId)}/post-tool-results`).then((items) => items.map(mapGeneratedDraft));
  }

  dismissPostToolSuggestion(id: string): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(`generated-drafts/${encodeURIComponent(id)}/dismiss-suggestion`, { method: "POST" }).then(mapGeneratedDraft);
  }

  getGeneratedDraft(id: string, signal?: AbortSignal): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(
      `generated-drafts/${encodeURIComponent(id)}`,
      { signal },
    ).then(mapGeneratedDraft);
  }

  editGeneratedDraft(
    id: string,
    content: GeneratedDraftContent,
    expectedRevision: number,
  ): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(
      `generated-drafts/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          content: wireDraftContent(content),
          expected_revision: expectedRevision,
        }),
      },
    ).then(mapGeneratedDraft);
  }

  transitionGeneratedDraft(
    id: string,
    transition: "accept" | "reject",
    expectedRevision: number,
  ): Promise<GeneratedDraft> {
    return this.request<WireGeneratedDraft>(
      `generated-drafts/${encodeURIComponent(id)}/${transition}`,
      {
        method: "POST",
        body: JSON.stringify({ expected_revision: expectedRevision }),
      },
    ).then(mapGeneratedDraft);
  }

  attachExecutionToChat(
    executionId: string,
    providerId: string | undefined,
    model: string,
    cloudConfirmed: boolean,
    runtime?: {
      backendKind: "provider" | "harness";
      harnessProfileId?: string;
    },
  ): Promise<ExecutionChatAttachment> {
    return this.request<WireExecutionChatAttachment>(
      `executions/${encodeURIComponent(executionId)}/chat-attachments`,
      {
        method: "POST",
        body: JSON.stringify({
          provider_id: providerId,
          backend_kind: runtime?.backendKind ?? "provider",
          harness_profile_id: runtime?.harnessProfileId,
          model,
          cloud_confirmed: cloudConfirmed,
        }),
      },
    ).then((value) => ({
      sessionId: value.session.id,
      contextFingerprint: value.context_fingerprint,
      categories: value.categories,
    }));
  }

  async executionOutput(
    id: string,
    stream: "stdout" | "stderr",
    offset = 0,
    signal?: AbortSignal,
  ): Promise<ExecutionOutputPage> {
    const headers = new Headers({ Accept: "text/plain" });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/executions/${encodeURIComponent(id)}/output/${stream}?offset=${offset}&limit=${256 * 1024}`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) throw await responseError(response);
    return {
      text: await response.text(),
      totalBytes: Number(response.headers.get("x-nebula-output-total") ?? 0),
      nextOffset: Number(
        response.headers.get("x-nebula-output-next") ?? offset,
      ),
    };
  }

  listWorkspace(
    engagementId: string,
    path = "",
    offset = 0,
    signal?: AbortSignal,
    limit = 100,
  ): Promise<WorkspaceListing> {
    const parameters = new URLSearchParams({
      path,
      offset: String(offset),
      limit: String(limit),
    });
    return this.request<WireWorkspaceListing>(
      `engagements/${encodeURIComponent(engagementId)}/workspace?${parameters}`,
      { signal },
    ).then(mapWorkspaceListing);
  }

  searchWorkspace(
    engagementId: string,
    query: string,
    mode: "files" | "text" = "files",
    path = "",
    signal?: AbortSignal,
  ): Promise<WorkspaceSearchResult> {
    const parameters = new URLSearchParams({ query, mode, path, limit: "100" });
    return this.request<WireWorkspaceSearchResult>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/search?${parameters}`,
      { signal },
    ).then(mapWorkspaceSearchResult);
  }

  workspaceTasks(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceTaskList> {
    return this.request<{
      engagement_id: string;
      tasks: Array<{ id: string; label: string; command: string; kind: "test" | "build" | "run" | "lint" | "custom"; source: "package.json" | "Makefile" | "pytest" | "go.mod" | "Cargo.toml" | ".vscode/tasks.json"; detail: string; path?: string | null; supported?: boolean; unsupported_reason?: string | null }>;
      scanned_entries: number;
      truncated: boolean;
    }>(`engagements/${encodeURIComponent(engagementId)}/workspace/tasks`, { signal }).then((value) => ({
      engagementId: value.engagement_id,
      tasks: value.tasks.map(({ path, unsupported_reason: unsupportedReason, ...task }) => ({ ...task, path: path ?? undefined, supported: task.supported !== false, unsupportedReason: unsupportedReason ?? undefined })),
      scannedEntries: value.scanned_entries,
      truncated: value.truncated,
    }));
  }

  workspaceDebugConfigurations(
    engagementId: string,
    path: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceDebugConfigurationList> {
    const parameters = new URLSearchParams({ path });
    return this.request<{
      engagement_id: string;
      active_path: string;
      configurations: Array<{ id: string; name: string; path?: string | null; arguments: string[]; source: ".vscode/launch.json"; detail: string; supported: boolean; unsupported_reason?: string | null }>;
      truncated: boolean;
    }>(`engagements/${encodeURIComponent(engagementId)}/workspace/debug-configurations?${parameters}`, { signal }).then((value) => ({
      engagementId: value.engagement_id,
      activePath: value.active_path,
      configurations: value.configurations.map(({ path, unsupported_reason: unsupportedReason, ...configuration }) => ({ ...configuration, path: path ?? undefined, unsupportedReason: unsupportedReason ?? undefined })),
      truncated: value.truncated,
    }));
  }

  startDebugSession(
    engagementId: string,
    body: { path: string; expectedSha256: string; arguments?: string[] },
  ): Promise<DebugSessionStart> {
    return this.request<{
      session_id: string;
      websocket_path: string;
      websocket_ticket: string;
      protocol: "nebula.debug.v1";
      path: string;
      source_sha256: string;
      image_digest: string;
      workspace_access: "read-only";
      network: "none";
      expires_at: string;
    }>(`engagements/${encodeURIComponent(engagementId)}/debug-sessions`, {
      method: "POST",
      body: JSON.stringify({ path: body.path, expected_sha256: body.expectedSha256, arguments: body.arguments ?? [] }),
    }).then((value) => ({
      sessionId: value.session_id,
      websocketPath: value.websocket_path,
      websocketTicket: value.websocket_ticket,
      protocol: value.protocol,
      path: value.path,
      sourceSha256: value.source_sha256,
      imageDigest: value.image_digest,
      workspaceAccess: value.workspace_access,
      network: value.network,
      expiresAt: value.expires_at,
    }));
  }

  /** Release a started debug session that no debugger will attach to. */
  stopDebugSession(engagementId: string, sessionId: string, websocketTicket: string): Promise<void> {
    return this.request<void>(`debug-sessions/${encodeURIComponent(sessionId)}?${new URLSearchParams({engagement_id: engagementId})}`, {
      method: "DELETE",
      headers: { "X-Nebula-Debug-Ticket": websocketTicket },
    });
  }

  sourceControlStatus(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<SourceControlStatus> {
    return this.request<WireSourceControlStatus>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/source-control`,
      { signal },
    ).then(mapSourceControlStatus);
  }

  sourceControlDiff(
    engagementId: string,
    path: string,
    staged = false,
    signal?: AbortSignal,
  ): Promise<SourceControlDiff> {
    const parameters = new URLSearchParams({ path, staged: String(staged) });
    return this.request<WireSourceControlDiff>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/source-control/diff?${parameters}`,
      { signal },
    ).then(mapSourceControlDiff);
  }

  listHostWorkspaceFolders(path?: string, offset = 0, filter = "", includeSqliteFiles = false): Promise<{
    path: string;
    parent?: string;
    directories: Array<{ name: string; path: string }>;
    files: Array<{ name: string; path: string }>;
    truncated: boolean;
    nextOffset?: number;
  }> {
    const parameters = new URLSearchParams();
    if (path) parameters.set("path", path);
    if (offset > 0) parameters.set("offset", String(offset));
    if (filter.trim()) parameters.set("filter", filter.trim());
    if (includeSqliteFiles) parameters.set("include_sqlite_files", "true");
    const query = parameters.size ? `?${parameters}` : "";
    return this.request<{
      path: string;
      parent?: string | null;
      directories: Array<{ name: string; path: string }>;
      files: Array<{ name: string; path: string }>;
      truncated: boolean;
      next_offset?: number | null;
    }>(`workspace-folders${query}`).then(({ parent, next_offset, ...value }) => ({
      ...value,
      parent: parent ?? undefined,
      nextOffset: next_offset ?? undefined,
    }));
  }

  createHostWorkspaceFolder(parentPath: string, name: string): Promise<{
    path: string;
    parent?: string;
    directories: Array<{ name: string; path: string }>;
    truncated: boolean;
  }> {
    return this.request<{
      path: string;
      parent?: string | null;
      directories: Array<{ name: string; path: string }>;
      truncated: boolean;
    }>("workspace-folders", {
      method: "POST",
      body: JSON.stringify({ parent_path: parentPath, name }),
    }).then((value) => ({
      ...value,
      parent: value.parent ?? undefined,
    }));
  }

  previewWorkspaceFile(
    engagementId: string,
    path: string,
    signal?: AbortSignal,
    position?: { line: number; column: number },
  ): Promise<WorkspacePreview> {
    return this.request<WireWorkspacePreview>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/preview?path=${encodeURIComponent(path)}${position ? `&line=${position.line}&column=${position.column}` : ""}`,
      { signal },
    ).then(mapWorkspacePreview);
  }

  promoteWorkspaceFile(
    engagementId: string,
    path: string,
    title?: string,
    description?: string,
  ): Promise<EvidenceSummary> {
    return this.request<WireEvidence>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/promote`,
      {
        method: "POST",
        body: JSON.stringify({ path, title, description: description ?? "" }),
      },
    ).then(mapEvidence);
  }

  resetWorkspace(
    engagementId: string,
    engagementName: string,
  ): Promise<WorkspaceResetResult> {
    return this.request<{ engagement_id: string; removed_entries: number }>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/reset`,
      {
        method: "POST",
        body: JSON.stringify({ engagement_name: engagementName }),
      },
    ).then((value) => ({
      engagementId: value.engagement_id,
      removedEntries: value.removed_entries,
    }));
  }

  workspaceResetStatus(engagementId: string, signal?: AbortSignal): Promise<WorkspaceResetStatus> {
    return this.request<{
      engagement_id: string;
      can_reset: boolean;
      active_terminal_count: number;
      active_execution_count: number;
      reason_code?: "workspace_busy" | "linked_workspace";
      detail: string;
    }>(`engagements/${encodeURIComponent(engagementId)}/workspace/reset-status`, { signal }).then((value) => ({
      engagementId: value.engagement_id,
      canReset: value.can_reset,
      activeTerminalCount: value.active_terminal_count,
      activeExecutionCount: value.active_execution_count,
      reasonCode: value.reason_code,
      detail: value.detail,
    }));
  }

  async uploadWorkspaceFile(
    engagementId: string,
    path: string,
    file: Blob,
    overwrite = false,
    signal?: AbortSignal,
    expectedSha256?: string,
    expectedContentSha256?: string,
    expectedParentIdentity?: string,
  ): Promise<WorkspaceUploadResult> {
    const headers = new Headers({ "Content-Type": "application/octet-stream" });
    this.authorizeHeaders(headers, "PUT");
    if (expectedSha256) headers.set("If-Match", expectedSha256);
    if (expectedContentSha256) headers.set("X-Content-SHA256", expectedContentSha256);
    if (expectedParentIdentity) headers.set("X-Parent-Identity", expectedParentIdentity);
    const parameters = new URLSearchParams({
      path,
      overwrite: String(overwrite),
    });
    const value = await this.request<{
      engagement_id: string;
      path: string;
      size: number;
      sha256: string;
      overwritten: boolean;
    }>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/file?${parameters}`,
      {
        method: "PUT",
        headers,
        body: file,
        signal,
        credentials: "same-origin",
      },
    );
    return {
      engagementId: value.engagement_id,
      path: value.path,
      size: value.size,
      sha256: value.sha256,
      overwritten: value.overwritten,
    };
  }

  async downloadWorkspaceFile(
    engagementId: string,
    path: string,
    signal?: AbortSignal,
  ): Promise<Blob> {
    const headers = new Headers({ Accept: "*/*" });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/engagements/${encodeURIComponent(engagementId)}/workspace/download?path=${encodeURIComponent(path)}`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) throw await responseError(response);
    return response.blob();
  }

  renameWorkspaceEntry(
    engagementId: string,
    path: string,
    newName: string,
    expectedEntryIdentity?: string,
  ): Promise<{ path: string; previousPath?: string }> {
    return this.request<{ path: string; previous_path?: string | null }>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/entry`,
      { method: "PATCH", body: JSON.stringify({ path, new_name: newName,
        ...(expectedEntryIdentity ? {expected_entry_identity: expectedEntryIdentity} : {}) }) },
    ).then((value) => ({ path: value.path, previousPath: value.previous_path ?? undefined }));
  }

  deleteWorkspaceEntry(
    engagementId: string,
    path: string,
    expectedSha256?: string,
    expectedEntryIdentity?: string,
  ): Promise<{ path: string }> {
    return this.request<{ path: string }>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/entry?path=${encodeURIComponent(path)}`,
      { method: "DELETE", headers: {
        ...(expectedSha256 ? {"If-Match": expectedSha256} : {}),
        ...(expectedEntryIdentity ? {"If-Entry-Identity": expectedEntryIdentity} : {}),
      } },
    );
  }

  getWorkspaceEntryState(engagementId: string, path: string): Promise<WorkspaceEntryState> {
    return this.request<{
      engagement_id: string; path: string; kind: "file" | "directory";
      size: number; sha256?: string | null; entry_identity?: string | null;
    }>(`engagements/${encodeURIComponent(engagementId)}/workspace/entry?path=${encodeURIComponent(path)}`)
      .then((value) => ({engagementId: value.engagement_id, path: value.path,
        kind: value.kind, size: value.size, sha256: value.sha256 ?? undefined,
        entryIdentity: value.entry_identity ?? undefined}));
  }

  createWorkspaceDirectory(engagementId: string, path: string, expectedParentIdentity: string): Promise<{path: string}> {
    return this.request<{path: string}>(
      `engagements/${encodeURIComponent(engagementId)}/workspace/directory`,
      {method: "POST", body: JSON.stringify({path, expected_parent_identity: expectedParentIdentity})},
    );
  }

  completeChat(
    body: ChatCompletionRequest,
    signal?: AbortSignal,
  ): Promise<ChatCompletionResponse> {
    return this.request<WireChatCompletion>("chat/completions", {
      method: "POST",
      signal,
      body: JSON.stringify(chatRequestBody(body, false)),
    }).then(mapChatCompletion);
  }

  listChatSessions(
    engagementId: string,
    signal?: AbortSignal,
    includeControlAssistant = false,
  ): Promise<Page<ChatSessionSummary>> {
    return this.listAll<WireChatSession>(
      "chat-sessions",
      signal,
      engagementId,
    ).then((items) => page(items.map(mapChatSession).filter(session => !session.isSideChat && (includeControlAssistant || !session.isControlAssistant))));
  }

  /** A bounded recent slice for the Workbench sidebar. Core excludes side chats before paging. */
  listChatSessionsPage(
    engagementId: string,
    offset = 0,
    signal?: AbortSignal,
    includeControlAssistant = false,
  ): Promise<{ items: ChatSessionSummary[]; nextOffset?: number }> {
    const limit = 100;
    return this.request<WireChatSession[]>(
      `chat-sessions?engagement_id=${encodeURIComponent(engagementId)}&offset=${offset}&limit=${limit}&recent_first=true`,
      { signal },
    ).then((batch) => ({
      items: batch.map(mapChatSession).filter(session => !session.isSideChat && (includeControlAssistant || !session.isControlAssistant)),
      nextOffset: batch.length === limit ? offset + batch.length : undefined,
    }));
  }

  getChatAssistantConfig(sessionId: string): Promise<{sessionId: string; revision: number; settings: ChatAssistantConfig; pendingRuntimeSwitch?: import("./types").PendingRuntimeSwitch}> {
    return this.request<{session_id: string; revision: number; settings: JsonObject; pending_runtime_switch?: unknown}>(
      `chat-sessions/${encodeURIComponent(sessionId)}/assistant-config`,
    ).then(value => ({sessionId: value.session_id, revision: value.revision, settings: mapChatAssistantConfig(value.settings)!,
      pendingRuntimeSwitch: mapPendingRuntimeSwitch(value.pending_runtime_switch)}));
  }

  getChatTaskPlans(sessionId: string, signal?: AbortSignal): Promise<{plans: ChatTaskPlan[]; directives: ChatPlanDirective[]}> {
    return this.request<{plans: ChatTaskPlan[]; directives: ChatPlanDirective[]}>(
      `chat/sessions/${encodeURIComponent(sessionId)}/task-plans`, {signal},
    );
  }

  updateChatAssistantConfig(sessionId: string, expectedRevision: number, settings: Record<string, unknown>, options?: {confirmationToken?: string; preserveSelection?: boolean}): Promise<{sessionId: string; revision: number; settings: ChatAssistantConfig; session?: ChatSessionSummary}> {
    const wire: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(settings)) wire[key.replace(/[A-Z]/g, letter => `_${letter.toLowerCase()}`)] = value;
    return this.request<{session_id: string; revision: number; settings: JsonObject; session?: WireChatSession}>(
      `chat-sessions/${encodeURIComponent(sessionId)}/assistant-config`,
      {method: "PATCH", body: JSON.stringify({expected_revision: expectedRevision, settings: wire, confirmation_token: options?.confirmationToken, preserve_selection: options?.preserveSelection})},
    ).then(value => ({
      sessionId: value.session_id,
      revision: value.revision,
      settings: mapChatAssistantConfig(value.settings)!,
      ...(value.session ? {session: {...mapChatSession(value.session), assistantConfig: mapChatAssistantConfig(value.settings)}} : {}),
    }));
  }

  getControlAssistantSession(engagementId: string, signal?: AbortSignal): Promise<ChatSessionSummary | undefined> {
    return this.request<WireChatSession | null>(
      `chat/control-assistant/session?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    ).then((value) => value ? mapChatSession(value) : undefined);
  }

  getOrCreateControlAssistantSession(body: {
    engagementId: string;
    backend: "provider" | "harness";
    providerId?: string;
    harnessProfileId?: string;
    model?: string;
    mcpServerIds?: string[];
    harnessReasoningEffort?: string;
    harnessServiceTier?: string;
    harnessCyberAccessProgram?: "automatic" | "standard" | "daybreakBlue" | "daybreakRed";
    allowCloudToolResults?: boolean;
    /** Butler mode: start a separate Butler conversation instead of reusing the current one. */
    thread?: boolean;
    title?: string;
  }, signal?: AbortSignal): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>("chat/control-assistant/session", {
      method: "POST", signal,
      body: JSON.stringify({
        engagement_id: body.engagementId,
        backend: body.backend,
        provider_id: body.providerId,
        harness_profile_id: body.harnessProfileId,
        model: body.model,
        mcp_server_ids: body.mcpServerIds,
        harness_reasoning_effort: body.harnessReasoningEffort,
        harness_service_tier: body.harnessServiceTier,
        harness_cyber_access_program: body.harnessCyberAccessProgram,
        allow_cloud_tool_results: body.allowCloudToolResults,
        ...(body.thread ? { thread: true, title: body.title } : {}),
      }),
    }).then(mapChatSession);
  }

  getButlerVoiceSettings(): Promise<ButlerVoiceSettings> {
    return this.request<{ auto_pause_seconds: VoicePauseSeconds; revision: number }>("voice/settings")
      .then((value) => ({ autoPauseSeconds: value.auto_pause_seconds, revision: value.revision }));
  }

  updateButlerVoiceSettings(expectedRevision: number, autoPauseSeconds: VoicePauseSeconds): Promise<ButlerVoiceSettings> {
    return this.request<{ auto_pause_seconds: VoicePauseSeconds; revision: number }>("voice/settings", {
      method: "PATCH", body: JSON.stringify({ expected_revision: expectedRevision, auto_pause_seconds: autoPauseSeconds }),
    }).then((value) => ({ autoPauseSeconds: value.auto_pause_seconds, revision: value.revision }));
  }

  startVoiceSession(engagementId: string, sdp: string, signal?: AbortSignal): Promise<{ session_id: string; sdp: string; auto_pause_seconds: VoicePauseSeconds }> {
    return this.request("voice/session", {
      method: "POST", signal,
      body: JSON.stringify({ engagement_id: engagementId, sdp }),
    });
  }

  getVoiceWorkRoster(engagementId: string, signal?: AbortSignal): Promise<VoiceWorkRoster> {
    return this.request(`voice/work?engagement_id=${encodeURIComponent(engagementId)}`, { signal });
  }

  getVoiceWorkDetail(engagementId: string, kind: "chats" | "missions", id: string, signal?: AbortSignal): Promise<VoiceWorkDetail> {
    return this.request(`voice/work/${kind}/${encodeURIComponent(id)}?engagement_id=${encodeURIComponent(engagementId)}`, { signal });
  }

  getChatSession(sessionId: string, signal?: AbortSignal): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(`chat-sessions/${encodeURIComponent(sessionId)}`, {signal}).then(mapChatSession);
  }

  getWorkbenchChat(projectId: string, sessionId: string, signal?: AbortSignal) {
    return this.request<{session: WireChatSession; messages: WirePersistedChatMessage[]}>(
      `engagements/${encodeURIComponent(projectId)}/chat-sessions/${encodeURIComponent(sessionId)}/workbench`,
      {signal},
    ).then(({session, messages}) => ({
      session: mapChatSession(session),
      messages: messages.map(mapPersistedChatMessage),
    }));
  }

  listConversationSideChats(sessionId: string, signal?: AbortSignal): Promise<ChatSessionSummary[]> {
    return this.request<WireChatSession[]>(`chat/sessions/${encodeURIComponent(sessionId)}/side-chats`, {signal})
      .then((items) => items.map(mapChatSession));
  }

  listChatSessionActivity(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<ChatSessionActivity[]> {
    return this.request<WireChatSessionActivity[]>(
      `chat/session-activity?engagement_id=${encodeURIComponent(engagementId)}`,
      { signal },
    ).then(items => items.map(mapChatSessionActivity));
  }

  listChatAttention(signal?: AbortSignal): Promise<ChatAttentionItem[]> {
    return this.request<Array<{
      kind: ChatAttentionItem["kind"];
      action_id: string;
      engagement_id: string;
      engagement_name: string;
      session_id: string;
      session_title: string;
      requested_at: string;
    }>>("chat/attention", { signal }).then(items => items.map(item => ({
      kind: item.kind,
      actionId: item.action_id,
      engagementId: item.engagement_id,
      engagementName: item.engagement_name,
      sessionId: item.session_id,
      sessionTitle: item.session_title,
      requestedAt: item.requested_at,
    })));
  }

  /**
   * One bounded page of chats from the projects linked under ``projectId``.
   * Core orders chats needing the operator first, then running chats, then
   * the rest by recent activity, before paging. Undefined when Core answered 304.
   */
  async listLinkedProjectChatsIfChanged(
    projectId: string,
    options: { query?: string; offset?: number; limit?: number },
    etag: string | undefined,
    signal?: AbortSignal,
  ): Promise<{ page: LinkedProjectChatPage; etag?: string } | undefined> {
    const params = new URLSearchParams({ offset: String(options.offset ?? 0), limit: String(options.limit ?? 25) });
    if (options.query?.trim()) params.set("q", options.query.trim());
    const answer = await this.requestIfChanged<{
      items: Array<{ session: WireChatSession; project: { id: string; name: string }; state: ChatSessionActivity["state"]; turn_id?: string | null }>;
      next_offset?: number | null;
    }>(`chat/projects/${encodeURIComponent(projectId)}/linked-chats?${params}`, etag, { signal });
    if (!answer) return undefined;
    return {
      etag: answer.etag,
      page: {
        items: answer.value.items.map(item => ({
          session: mapChatSession(item.session),
          project: item.project,
          state: item.state,
          turnId: item.turn_id ?? undefined,
        })),
        nextOffset: answer.value.next_offset ?? undefined,
      },
    };
  }

  /** ``listChatSessionActivity`` for a poll: undefined when Core answered 304. */
  async listChatSessionActivityIfChanged(
    engagementId: string,
    etag: string | undefined,
    signal?: AbortSignal,
  ): Promise<{ items: ChatSessionActivity[]; etag?: string } | undefined> {
    const answer = await this.requestIfChanged<WireChatSessionActivity[]>(
      `chat/session-activity?engagement_id=${encodeURIComponent(engagementId)}`,
      etag,
      { signal },
    );
    return answer && {
      items: answer.value.map(mapChatSessionActivity),
      etag: answer.etag,
    };
  }

  renameChatSession(
    sessionId: string,
    body: ChatSessionRenameRequest,
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat-sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          title: body.title.trim(),
          expected_revision: body.expectedRevision,
        }),
      },
    ).then(mapChatSession);
  }

  setChatSessionArchived(
    sessionId: string,
    archived: boolean,
    expectedRevision?: number,
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat-sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ archived, expected_revision: expectedRevision }),
      },
    ).then(mapChatSession);
  }

  setChatSessionPriority(
    sessionId: string,
    changes: { pinned?: boolean; flagColor?: ChatSessionSummary["flagColor"] | null; priority?: "high" | "normal" },
    expectedRevision?: number,
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat-sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          ...(changes.pinned !== undefined ? { pinned: changes.pinned } : {}),
          ...(changes.flagColor !== undefined ? { flag_color: changes.flagColor } : {}),
          ...(changes.priority !== undefined ? { priority: changes.priority } : {}),
          expected_revision: expectedRevision,
        }),
      },
    ).then(mapChatSession);
  }

  updateChatSessionAssistantSettings(
    sessionId: string,
    body: ChatSessionAssistantSettingsRequest,
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat-sessions/${encodeURIComponent(sessionId)}`,
      {
        method: "PATCH",
        body: JSON.stringify({
          mcp_server_ids: body.mcpServerIds,
          ...(body.mcpContextMode ? { mcp_context_mode: body.mcpContextMode } : {}),
          hook_ids: body.hookIds,
          ...(body.reasoningEffort ? { reasoning_effort: body.reasoningEffort } : {}),
          ...(body.useModelReasoningDefault ? { reasoning_effort: null } : {}),
          ...(body.allowSubagents !== undefined ? { allow_subagents: body.allowSubagents } : {}),
          ...(body.allowAgentMessaging !== undefined ? { allow_agent_messaging: body.allowAgentMessaging } : {}),
          ...(body.maxActiveSubagents !== undefined ? { max_active_subagents: body.maxActiveSubagents } : {}),
          ...(body.subagentProviderId ? { subagent_provider_id: body.subagentProviderId } : {}),
          ...(body.subagentHarnessId ? { subagent_harness_profile_id: body.subagentHarnessId } : {}),
          ...(body.subagentModel ? { subagent_model: body.subagentModel } : {}),
          ...(body.subagentReasoningEffort !== undefined ? { subagent_reasoning_effort: body.subagentReasoningEffort } : {}),
          expected_revision: body.expectedRevision,
        }),
      },
    ).then(mapChatSession);
  }

  createTemporaryChat(body: Omit<ChatCompletionRequest, "messages">): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>("chat/temporary-sessions", {
      method: "POST", body: JSON.stringify({
        engagement_id: body.engagementId, session_id: body.sessionId,
        backend: body.backend, provider_id: body.providerId,
        harness_profile_id: body.harnessProfileId, model: body.model,
      }),
    }).then(mapChatSession);
  }

  keepTemporaryChatAlive(sessionId: string): Promise<void> {
    return this.request<void>(`chat/temporary-sessions/${encodeURIComponent(sessionId)}/keepalive`, { method: "POST" });
  }

  discardTemporaryChat(sessionId: string): Promise<void> {
    return this.request<void>(`chat/temporary-sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE", keepalive: true });
  }

  listGoalChildren(sessionId: string): Promise<ChatGoal[]> {
    return this.request<Array<Record<string, any>>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/children`,
    ).then(items => items.map(mapChatGoal));
  }

  startGoalChild(sessionId: string, body: {
    objective: string; completionCriteria: string[]; plan?: string[];
  }): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/children`,
      {
        method: "POST",
        body: JSON.stringify({
          objective: body.objective,
          completion_criteria: body.completionCriteria,
          plan: body.plan ?? [],
        }),
      },
    ).then(mapChatGoal);
  }

  /**
   * Start a Butler side chat: a full Butler branch of the Butler thread
   * ``sessionId`` with its tools, after ``throughMessageId`` or, when omitted,
   * after Butler's latest reply. It may start while the thread still answers.
   */
  startButlerSideChat(sessionId: string, throughMessageId?: string): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat/sessions/${encodeURIComponent(sessionId)}/fork`,
      {
        method: "POST",
        body: JSON.stringify(throughMessageId
          ? { through_message_id: throughMessageId, butler_side_chat: true }
          : { through_latest: true, butler_side_chat: true }),
      },
    ).then(mapChatSession);
  }

  forkChatSession(
    sessionId: string,
    throughMessageId: string | undefined,
    title?: string,
    beforeMessageId?: string,
    sideChat = false,
    throughLatest = false,
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat/sessions/${encodeURIComponent(sessionId)}/fork`,
      {
        method: "POST",
        body: JSON.stringify({
          through_message_id: throughMessageId,
          before_message_id: beforeMessageId,
          through_latest: throughLatest,
          title,
          side_chat: sideChat,
        }),
      },
    ).then(mapChatSession);
  }

  uploadChatImage(body: {
    engagementId: string;
    filename: string;
    mediaType: "image/png" | "image/jpeg" | "image/webp";
    contentBase64: string;
  }): Promise<{
    artifactId: string;
    previewArtifactId: string;
    mediaType: string;
    width: number;
    height: number;
    notice?: string;
  }> {
    return this.request<{
      artifact_id: string;
      preview_artifact_id: string;
      media_type: string;
      width: number;
      height: number;
      notice?: string | null;
    }>("chat/images", {
      method: "POST",
      body: JSON.stringify({
        engagement_id: body.engagementId,
        filename: body.filename,
        media_type: body.mediaType,
        content_base64: body.contentBase64,
      }),
    }).then((value) => ({
      artifactId: value.artifact_id,
      previewArtifactId: value.preview_artifact_id,
      mediaType: value.media_type,
      width: value.width,
      height: value.height,
      ...(value.notice ? { notice: value.notice } : {}),
    }));
  }

  async fetchChatImagePreview(artifactId: string, signal?: AbortSignal): Promise<Blob> {
    const path = `chat/images/${encodeURIComponent(artifactId)}/preview`;
    const headers = new Headers({ Accept: "image/png,image/jpeg" });
    const token = this.getToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await this.fetchImpl(
      `${this.baseUrl}/${path}`,
      { headers, signal, credentials: "same-origin" },
    );
    if (!response.ok) {
      const error = await responseError(response);
      // Its project's worker is still starting: a waiting view reads it again.
      if (isProjectRuntimeUnavailable(error)) this.projectRuntime.unavailable(path, error.retryAfterMs, projectRuntimeReason(error), projectRuntimeDetail(error));
      throw error;
    }
    return response.blob();
  }

  createDevicePairing(name: string): Promise<{ secret: string; confirmationCode: string; expiresAt: string }> {
    return this.request<{ secret: string; confirmation_code: string; expires_at: string }>("auth/pairings", {
      method: "POST",
      body: JSON.stringify({ name }),
    }).then((value) => ({ secret: value.secret, confirmationCode: value.confirmation_code, expiresAt: value.expires_at }));
  }

  listPairedDevices(): Promise<import("./types").PairedDevice[]> {
    return this.request<Array<{
      id: string; name: string; created_at: string; last_used_at: string;
      idle_expires_at: string; absolute_expires_at: string; current: boolean;
      platform?: string | null; app_version?: string | null; capabilities: string[];
      ownership_claims: WireResourceRef[]; heartbeat_at?: string | null; healthy: boolean;
    }>>("auth/devices").then((items) => items.map((item) => ({
      id: item.id,
      name: item.name,
      createdAt: item.created_at,
      lastUsedAt: item.last_used_at,
      idleExpiresAt: item.idle_expires_at,
      absoluteExpiresAt: item.absolute_expires_at,
      current: item.current,
      platform: item.platform ?? undefined,
      appVersion: item.app_version ?? undefined,
      capabilities: item.capabilities ?? [],
      ownershipClaims: (item.ownership_claims ?? []).map(mapResourceRef),
      heartbeatAt: item.heartbeat_at ?? undefined,
      healthy: item.healthy ?? false,
    })));
  }

  heartbeatCurrentDevice(snapshot: DeviceCapabilitySnapshot): Promise<import("./types").PairedDevice> {
    return this.request<{
      id: string; name: string; created_at: string; last_used_at: string;
      idle_expires_at: string; absolute_expires_at: string; current: boolean;
      platform?: string | null; app_version?: string | null; capabilities: string[];
      ownership_claims: WireResourceRef[]; heartbeat_at?: string | null; healthy: boolean;
    }>("auth/devices/current/capabilities", {
      method: "PUT",
      body: JSON.stringify({
        platform: snapshot.platform,
        app_version: snapshot.appVersion,
        capabilities: snapshot.capabilities,
        ownership_claims: snapshot.ownershipClaims.map(wireResourceRef),
        heartbeat_at: snapshot.heartbeatAt,
        expected_revision: snapshot.expectedRevision,
      }),
    }).then((item) => ({
      id: item.id,
      name: item.name,
      createdAt: item.created_at,
      lastUsedAt: item.last_used_at,
      idleExpiresAt: item.idle_expires_at,
      absoluteExpiresAt: item.absolute_expires_at,
      current: item.current,
      platform: item.platform ?? undefined,
      appVersion: item.app_version ?? undefined,
      capabilities: item.capabilities,
      ownershipClaims: item.ownership_claims.map(mapResourceRef),
      heartbeatAt: item.heartbeat_at ?? undefined,
      healthy: item.healthy,
    }));
  }

  async revokePairedDevice(id: string): Promise<void> {
    await this.request<void>(`auth/devices/${encodeURIComponent(id)}`, { method: "DELETE" });
  }

  async deleteChatSession(sessionId: string): Promise<void> {
    await this.request<void>(`chat-sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    });
  }

  listChatMessages(
    sessionId: string,
    signal?: AbortSignal,
    options?: { includeReplaced?: boolean; limit?: number; beforeMessageId?: string },
  ): Promise<PersistedChatMessage[]> {
    const params = new URLSearchParams();
    if (options?.includeReplaced) params.set("include_replaced", "true");
    if (options?.limit) params.set("limit", String(options.limit));
    if (options?.beforeMessageId) params.set("before_message_id", options.beforeMessageId);
    const query = params.size ? `?${params}` : "";
    return this.request<WirePersistedChatMessage[]>(
      `chat/sessions/${encodeURIComponent(sessionId)}/messages${query}`,
      { signal },
    ).then((items) => items.map(mapPersistedChatMessage));
  }

  getChatMessageReasoning(sessionId: string, messageId: string): Promise<string> {
    return this.request<{reasoning: string}>(
      `chat/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/reasoning`,
    ).then(value => value.reasoning);
  }

  rewindChatSession(
    sessionId: string,
    beforeMessageId: string,
    expectedRevision?: number,
  ): Promise<ChatSessionRewind> {
    return this.request<{
      session: WireChatSession;
      messages: WirePersistedChatMessage[];
      replaced: WirePersistedChatMessage[];
    }>(`chat/sessions/${encodeURIComponent(sessionId)}/rewind`, {
      method: "POST",
      body: JSON.stringify({ before_message_id: beforeMessageId, expected_revision: expectedRevision }),
    }).then((value) => ({
      session: mapChatSession(value.session),
      messages: value.messages.map(mapPersistedChatMessage),
      replaced: value.replaced.map(mapPersistedChatMessage),
    }));
  }

  getChatContext(
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<ContextStatus> {
    return this.request<WireContextStatus>(
      `chat/sessions/${encodeURIComponent(sessionId)}/context`,
      { signal },
    ).then(mapContextStatus);
  }

  /** Make a reviewed provider/model the conversation's runtime from its next turn. */
  applyChatRuntimeSwitch(
    sessionId: string,
    body: {
      providerId: string;
      model: string;
      toolsEnabled: boolean;
      maxOutputTokens?: number;
      expectedSessionRevision: number;
      confirmationToken?: string;
    },
  ): Promise<ChatSessionSummary> {
    return this.request<WireChatSession>(
      `chat/sessions/${encodeURIComponent(sessionId)}/runtime-switch`,
      {
        method: "POST",
        body: JSON.stringify({
          provider_id: body.providerId,
          model: body.model,
          tools_enabled: body.toolsEnabled,
          max_output_tokens: body.maxOutputTokens,
          expected_session_revision: body.expectedSessionRevision,
          confirmation_token: body.confirmationToken,
        }),
      },
    ).then(mapChatSession);
  }

  preflightChatRuntimeSwitch(
    sessionId: string,
    body: {
      providerId: string;
      model: string;
      toolsEnabled: boolean;
      maxOutputTokens?: number;
      expectedSessionRevision: number;
    },
  ): Promise<import("./types").ChatRuntimeSwitchPreflight> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/runtime-switch/preflight`,
      {
        method: "POST",
        body: JSON.stringify({
          provider_id: body.providerId,
          model: body.model,
          tools_enabled: body.toolsEnabled,
          max_output_tokens: body.maxOutputTokens,
          expected_session_revision: body.expectedSessionRevision,
        }),
      },
    ).then((value) => ({
      sessionId: String(value.session_id),
      sessionRevision: Number(value.session_revision),
      currentProviderId: typeof value.current_provider_id === "string" ? value.current_provider_id : undefined,
      currentModel: String(value.current_model),
      targetProviderId: String(value.target_provider_id),
      targetModel: String(value.target_model),
      compatible: value.compatible === true,
      activation: value.activation === "after_active_work" ? "after_active_work" : "immediate",
      activationReason: typeof value.activation_reason === "string" ? value.activation_reason : undefined,
      requiresCompactionConfirmation: value.requires_compaction_confirmation === true,
      confirmationToken: typeof value.confirmation_token === "string" ? value.confirmation_token : undefined,
      reason: typeof value.reason === "string" ? value.reason : undefined,
      reasonCode: typeof value.reason_code === "string" ? value.reason_code : undefined,
      estimatedActiveInputTokens: Number(value.estimated_active_input_tokens ?? 0),
      targetContextWindow: typeof value.target_context_window === "number" ? value.target_context_window : undefined,
      targetInputTokens: typeof value.target_input_tokens === "number" ? value.target_input_tokens : undefined,
      targetMaxOutputTokens: typeof value.target_max_output_tokens === "number" ? value.target_max_output_tokens : undefined,
      metadataRevision: typeof value.metadata_revision === "string" ? value.metadata_revision : undefined,
    }));
  }

  getChatGoal(sessionId: string, signal?: AbortSignal): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal`, { signal },
    ).then(mapChatGoal);
  }

  createChatGoal(sessionId: string, body: {
    objective: string;
    completionCriteria: string[];
    plan?: string[];
    resumeInstruction?: string;
    tokenBudget?: number;
    timeBudgetSeconds?: number;
    stepBudget?: number;
    childBudget?: number;
    completionRequiresReview?: boolean;
  }): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal`, {
        method: "POST",
        body: JSON.stringify({
          objective: body.objective,
          completion_criteria: body.completionCriteria,
          plan: body.plan ?? [],
          resume_instruction: body.resumeInstruction,
          token_budget: body.tokenBudget,
          time_budget_seconds: body.timeBudgetSeconds,
          step_budget: body.stepBudget,
          child_budget: body.childBudget,
          completion_requires_review: body.completionRequiresReview ?? false,
        }),
      },
    ).then(mapChatGoal);
  }

  updateChatGoal(sessionId: string, body: {
    expectedRevision: number;
    objective: string;
    completionCriteria: string[];
    plan: string[];
    resumeInstruction?: string;
    tokenBudget?: number;
    timeBudgetSeconds?: number;
    stepBudget?: number;
    childBudget?: number;
    /** Left out, Core keeps the goal's current choice. */
    completionRequiresReview?: boolean;
  }): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal`, {
        method: "PATCH",
        body: JSON.stringify({
          expected_revision: body.expectedRevision,
          objective: body.objective,
          completion_criteria: body.completionCriteria,
          plan: body.plan,
          resume_instruction: body.resumeInstruction,
          token_budget: body.tokenBudget,
          time_budget_seconds: body.timeBudgetSeconds,
          step_budget: body.stepBudget,
          child_budget: body.childBudget,
          ...(body.completionRequiresReview !== undefined
            ? { completion_requires_review: body.completionRequiresReview } : {}),
        }),
      },
    ).then(mapChatGoal);
  }

  /** Add a supervisor note; a running goal turn hears it mid-turn. A standing note reaches every later turn too. */
  addChatGoalNote(sessionId: string, text: string, standing = false): Promise<GoalNoteResult> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/notes`, {
        method: "POST",
        body: JSON.stringify({ text, standing }),
      },
    ).then(mapGoalNoteResult);
  }

  /** Replace an active note's text; the agent hears the new text. */
  editChatGoalNote(sessionId: string, noteId: string, text: string): Promise<GoalNoteResult> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/notes/${encodeURIComponent(noteId)}`, {
        method: "PATCH",
        body: JSON.stringify({ text }),
      },
    ).then(mapGoalNoteResult);
  }

  /** Reword a block, or pass null to show the recorded reason again. The goal stays blocked. */
  editChatGoalBlockReason(sessionId: string, original: string, reason: string | null): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/blocked-reason`, {
        method: "PUT",
        body: JSON.stringify({ original, reason }),
      },
    ).then(mapChatGoal);
  }

  removeChatGoalNote(sessionId: string, noteId: string): Promise<GoalNoteResult> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/notes/${encodeURIComponent(noteId)}`, {
        method: "DELETE",
      },
    ).then(mapGoalNoteResult);
  }

  createChatGoalConversation(body: {
    engagementId: string;
    backend?: "provider" | "harness";
    providerId?: string;
    harnessProfileId?: string;
    model: string;
    toolsEnabled: boolean;
    planningEnabled?: boolean;
    mcpServerIds: string[];
    mcpContextMode?: "on_demand" | "always_loaded";
    hookIds: string[];
    /** The composer's other choices, saved on the new conversation. */
    reasoningEffort?: ReasoningEffort;
    harnessReasoningEffort?: string;
    harnessServiceTier?: string;
    harnessCyberAccessProgram?: string;
    subagentProviderId?: string;
    subagentHarnessId?: string;
    subagentModel?: string;
    allowSubagents?: boolean;
    allowAgentMessaging?: boolean;
    maxActiveSubagents?: number;
    subagentReasoningEffort?: SubagentEffort;
    objective: string;
    completionCriteria: string[];
    plan?: string[];
    resumeInstruction?: string;
    tokenBudget?: number;
    timeBudgetSeconds?: number;
    stepBudget?: number;
    childBudget?: number;
    completionRequiresReview?: boolean;
  }): Promise<{ session: ChatSessionSummary; goal: ChatGoal }> {
    return this.request<{session: WireChatSession; goal: Record<string, any>}>(
      "chat/goal-conversations", {
        method: "POST",
        body: JSON.stringify({
          engagement_id: body.engagementId,
          backend: body.backend ?? "provider",
          ...(body.providerId ? { provider_id: body.providerId } : {}),
          ...(body.harnessProfileId ? { harness_profile_id: body.harnessProfileId } : {}),
          model: body.model,
          tools_enabled: body.toolsEnabled,
          planning_enabled: body.planningEnabled ?? false,
          mcp_server_ids: body.mcpServerIds,
          ...(body.backend !== "harness" && body.mcpContextMode
            ? { mcp_context_mode: body.mcpContextMode } : {}),
          hook_ids: body.hookIds,
          ...(body.reasoningEffort ? { reasoning_effort: body.reasoningEffort } : {}),
          ...(body.harnessReasoningEffort ? { harness_reasoning_effort: body.harnessReasoningEffort } : {}),
          ...(body.harnessServiceTier ? { harness_service_tier: body.harnessServiceTier } : {}),
          ...(body.harnessCyberAccessProgram ? { harness_cyber_access_program: body.harnessCyberAccessProgram } : {}),
          ...(body.subagentProviderId ? { subagent_provider_id: body.subagentProviderId } : {}),
          ...(body.subagentHarnessId ? { subagent_harness_id: body.subagentHarnessId } : {}),
          ...(body.subagentModel ? { subagent_model: body.subagentModel } : {}),
          ...(body.allowSubagents ? { allow_subagents: true } : {}),
          ...(body.allowAgentMessaging !== undefined ? { allow_agent_messaging: body.allowAgentMessaging } : {}),
          ...(body.allowSubagents && body.maxActiveSubagents ? { max_active_subagents: body.maxActiveSubagents } : {}),
          ...(body.allowSubagents && body.subagentReasoningEffort ? { subagent_reasoning_effort: body.subagentReasoningEffort } : {}),
          objective: body.objective,
          completion_criteria: body.completionCriteria,
          plan: body.plan ?? [],
          resume_instruction: body.resumeInstruction,
          token_budget: body.tokenBudget,
          time_budget_seconds: body.timeBudgetSeconds,
          step_budget: body.stepBudget,
          child_budget: body.childBudget,
          completion_requires_review: body.completionRequiresReview ?? false,
        }),
      },
    ).then(value => ({ session: mapChatSession(value.session), goal: mapChatGoal(value.goal) }));
  }

  writeChatGoal(sessionId: string, body: {
    expectedRevision: number;
    action: "start" | "pause" | "resume" | "cancel" | "block" | "complete";
    reason?: string;
    completionSummary?: string;
    completionEvidence?: Array<Record<string, unknown>>;
  }): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/actions`, {
        method: "POST",
        body: JSON.stringify({
          expected_revision: body.expectedRevision,
          action: body.action,
          reason: body.reason,
          completion_summary: body.completionSummary,
          completion_evidence: body.completionEvidence ?? [],
        }),
      },
    ).then(mapChatGoal);
  }

  replaceChatGoalSkills(sessionId: string, body: {
    expectedRevision: number;
    skills: HarnessSkillInvocation[];
  }): Promise<ChatGoal> {
    return this.request<Record<string, any>>(
      `chat/sessions/${encodeURIComponent(sessionId)}/goal/skills`, {
        method: "PUT",
        body: JSON.stringify({
          expected_revision: body.expectedRevision,
          skills: body.skills,
        }),
      },
    ).then(mapChatGoal);
  }

  getRunContext(runId: string, signal?: AbortSignal): Promise<ContextStatus> {
    return this.request<WireContextStatus>(
      `runs/${encodeURIComponent(runId)}/context`,
      { signal },
    ).then(mapContextStatus);
  }

  async streamChat(
    body: ChatCompletionRequest,
    onEvent: (event: ChatStreamEvent) => void,
    signal?: AbortSignal,
    resumeTurnId?: string,
    followOnly = false,
  ): Promise<ChatCompletionResponse | undefined> {
    let turnId = resumeTurnId;
    let cursor = 0;
    let epoch: string | undefined;
    let recovering = followOnly;
    let attempts = 0;
    let protocolFailure = false;
    let completed: ChatCompletionResponse | undefined;
    let pausedForApproval = false;
    // A turn that parks for a command's results or its subagents' reports
    // ends this stream on purpose; Core resumes it later in a new runtime.
    let pausedForCallback = false;
    let cancelled = false;
    let resumeFrameReceived = false;
    let failedTurn = false;
    let pending: PendingRequest | undefined;
    if (!followOnly) {
      const path = resumeTurnId ? `chat/turns/${encodeURIComponent(resumeTurnId)}/resume` : "chat/completions";
      pending = await this.prepareRequest(path, "POST", new Headers({Accept: "text/event-stream", "Content-Type": "application/json"}),
        resumeTurnId ? undefined : JSON.stringify(chatRequestBody(body, true)));
    }
    // The first queued frame waits here until its wait has lasted; any later
    // frame of the turn means Core moved on and drops it. Once reported, each
    // new position is passed on at once.
    let heldQueue: { event: ChatStreamEvent; timer: ReturnType<typeof setTimeout> } | undefined;
    let queueReported = false;
    const dropHeldQueue = () => {
      if (heldQueue) clearTimeout(heldQueue.timer);
      heldQueue = undefined;
    };

    const processBlock = (block: string) => {
      const lines = block.replace(/\r/g, "").split("\n");
      const data = lines
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (!data || data === "[DONE]") return;
      let wire: WireChatStreamEvent;
      try {
        wire = JSON.parse(data) as WireChatStreamEvent;
      } catch (caughtError) {
        protocolFailure = true;
        void logCaughtDiagnostic(
          "interface.client.caught_failure_02",
          "A handled interface operation failed.",
          caughtError,
          "client",
        );
        throw new ApiError(
          "Nebula Core returned a malformed chat stream frame.",
          502,
          undefined,
          data,
        );
      }
      resumeFrameReceived = true;
      if (wire.turn_id && !wire.harness_turn_id || wire.type === "started" && wire.turn_id) turnId = wire.turn_id;
      // Sequence numbers count one Core runtime's frames. A turn resumed after
      // a restart or a pause runs in a new runtime that replays from its first
      // frame, including the saved text: drop the earlier cursor and let the
      // viewer discard what the earlier runtime streamed.
      if (typeof wire.epoch === "string" && wire.epoch !== epoch) {
        if (epoch !== undefined) {
          cursor = 0;
          dropHeldQueue();
          queueReported = false;
          onEvent({type: "restarted", turnId: wire.turn_id ?? turnId});
        }
        epoch = wire.epoch;
      }
      // Durable sequence numbers are scoped to the accepted turn. Unsequenced
      // final snapshots remain deliverable after an interrupted final frame.
      if (typeof wire.sequence === "number") {
        if (!Number.isSafeInteger(wire.sequence) || wire.sequence < 1) {
          protocolFailure = true;
          throw new ApiError("Nebula Core returned an invalid chat stream cursor.", 502);
        }
        if (wire.sequence <= cursor) return;
        cursor = wire.sequence;
        attempts = 0;
      }
      if (wire.type !== "queued") dropHeldQueue();
      if (wire.type === "error") {
        protocolFailure = true;
        // The accepted turn has recorded this failure; a retry is a new request.
        failedTurn = Boolean(turnId);
        const event: ChatStreamEvent = {
          type: "error",
          detail: wire.detail || "Chat completion failed.",
          code: typeof wire.code === "string" ? wire.code : undefined,
        };
        onEvent(event);
        throw new ApiError(event.detail, 502, undefined, wire);
      }
      if (wire.type === "cancelled") {
        // Core ends a follower of a stopped turn with this terminal frame; the
        // turn is over, so the viewer must settle instead of reconnecting.
        cancelled = true;
        onEvent({ type: "cancelled", turnId: wire.turn_id ?? turnId, detail: wire.detail || "response stopped" });
        return;
      }
      // A provider turn waits in Core's capacity queue before it starts; each
      // position change is a frame, and admission ends the wait.
      if (wire.type === "queued") {
        const queuedTurnId = wire.turn_id ?? turnId;
        if (!queuedTurnId) return;
        const event: ChatStreamEvent = {
          type: "queued",
          turnId: queuedTurnId,
          queuedAt: wire.queued_at ?? new Date().toISOString(),
          queuePosition: typeof wire.queue_position === "number" ? wire.queue_position : undefined,
          capacityLane: wire.capacity_lane === "background" ? "background" : "direct",
          detail: wire.detail || "Waiting for Core capacity",
        };
        if (queueReported) onEvent(event);
        // A newer position replaces the held one; the wait keeps its start.
        else if (heldQueue) heldQueue.event = event;
        else {
          heldQueue = {
            event,
            timer: setTimeout(() => {
              const held = heldQueue;
              heldQueue = undefined;
              if (!held || signal?.aborted) return;
              queueReported = true;
              onEvent(held.event);
            }, CHAT_QUEUE_NOTICE_DELAY_MS),
          };
        }
        return;
      }
      if (wire.type === "admitted") {
        const admittedTurnId = wire.turn_id ?? turnId;
        if (!admittedTurnId) return;
        onEvent({
          type: "admitted",
          turnId: admittedTurnId,
          admittedAt: wire.admitted_at ?? new Date().toISOString(),
          capacityLane: wire.capacity_lane === "background" ? "background" : "direct",
        });
        return;
      }
      if (wire.type === "started") {
        onEvent({
          type: "started",
          providerId: wire.provider_id ?? body.providerId,
          harnessProfileId: wire.harness_profile_id ?? body.harnessProfileId,
          harnessSessionId: wire.harness_session_id ?? body.harnessSessionId,
          harnessTurnId: wire.harness_turn_id ?? undefined,
          model: wire.model ?? body.model ?? "unknown",
          sessionId: wire.session_id ?? undefined,
          turnId: wire.turn_id ?? undefined,
        });
        return;
      }
      const taskPlan = wire.plan as unknown as ChatTaskPlan | undefined;
      if (wire.type === "task_plan" && taskPlan && !Array.isArray(taskPlan)
          && typeof taskPlan.id === "string" && typeof taskPlan.turn_id === "string") {
        onEvent({type: "task_plan", plan: taskPlan});
        return;
      }
      if (wire.type === "delta" || wire.type === "message_delta") {
        onEvent({
          type: wire.type,
          providerId: wire.provider_id ?? body.providerId,
          harnessSessionId: wire.harness_session_id ?? body.harnessSessionId,
          model: wire.model ?? body.model ?? "unknown",
          delta: wire.delta ?? "",
          turnId: wire.turn_id ?? undefined,
        });
        return;
      }
      if (wire.type === "reasoning_delta") {
        onEvent({
          type: "reasoning_delta",
          providerId: wire.provider_id ?? body.providerId,
          model: wire.model ?? body.model ?? "unknown",
          delta: wire.delta ?? "",
          turnId: wire.turn_id ?? undefined,
        });
        return;
      }
      if (wire.type === "tool_started") {
        const turnId = wire.turn_id ?? wire.harness_turn_id;
        const capability = wire.capability ?? wire.tool_name;
        const toolCallId = wire.tool_call_id ?? wire.item_id ??
          (typeof wire.payload?.toolCallId === "string" ? wire.payload.toolCallId : undefined);
        if (!turnId || !toolCallId || !capability) return;
        onEvent({
          type: "tool_started",
          turnId,
          toolCallId,
          capability,
          displayName: wire.display_name ?? undefined,
          arguments: wire.arguments ?? wire.payload ?? {},
          step: wire.step ?? 0,
        });
        return;
      }
      if (wire.type === "tool_queued" || wire.type === "tool_admitted") {
        if (!wire.turn_id || !wire.tool_call_id || !wire.capability) return;
        const call = {
          turnId: wire.turn_id,
          toolCallId: wire.tool_call_id,
          capability: wire.capability,
          displayName: wire.display_name ?? undefined,
        };
        onEvent(wire.type === "tool_queued"
          ? { type: "tool_queued", ...call, detail: wire.detail || "Waiting for tool capacity" }
          : { type: "tool_admitted", ...call });
        return;
      }
      if (wire.type === "tool_completed") {
        const turnId = wire.turn_id ?? wire.harness_turn_id;
        const capability = wire.capability ?? wire.tool_name;
        const toolCallId = wire.tool_call_id ?? wire.item_id ??
          (typeof wire.payload?.toolCallId === "string" ? wire.payload.toolCallId : undefined);
        if (!turnId || !toolCallId || !capability) return;
        let receipt = wire.receipt ?? (wire.payload?.receipt && typeof wire.payload.receipt === "object"
          && !Array.isArray(wire.payload.receipt) ? wire.payload.receipt as Record<string, unknown> : undefined);
        // Codex MCP results keep the structured result under payload.result.
        // Expose only completed Nebula work starts to the control assistant UI.
        if (!receipt && wire.server_id === "nebula" && !wire.payload?.error
          && (capability === "nebula.work.start_chat" || capability === "nebula.work.start_mission"
            || capability === "nebula_work_start_chat" || capability === "nebula_work_start_mission"
            || /^nebula_work_start_(?:chat|mission)_[0-9a-f]{10,}$/.test(capability))) {
          const result = wire.payload?.result;
          if (result && typeof result === "object" && !Array.isArray(result)
            && !(result as Record<string, unknown>).isError) {
            const structured = (result as Record<string, unknown>).structuredContent;
            if (structured && typeof structured === "object" && !Array.isArray(structured)) {
              receipt = structured as Record<string, unknown>;
            }
          }
        }
        // Grok's MCP adapter places the structured tool result in OkayOutput.
        // Decode only scoped Nebula settings or navigation results, never arbitrary tool text.
        if (!receipt && wire.server_id === "nebula" && (/^nebula_settings_/.test(capability)
          || /^nebula_navigate_open_[0-9a-f]{10,}$/.test(capability))) {
          const raw = wire.payload?.rawOutput;
          const output = raw && typeof raw === "object" && !Array.isArray(raw)
            ? (raw as Record<string, unknown>).output : undefined;
          const serialized = output && typeof output === "object" && !Array.isArray(output)
            ? (output as Record<string, unknown>).OkayOutput : undefined;
          if (typeof serialized === "string") {
            try {
              const parsed: unknown = JSON.parse(serialized);
              if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) receipt = parsed as Record<string, unknown>;
            } catch { /* diagnostic-expected: keep the tool event without a receipt when ACP output is not JSON. */ }
          }
        }
        const payloadArtifacts = Array.isArray(wire.payload?.artifacts)
          ? (wire.payload.artifacts as WireChatStreamEvent["artifacts"])
          : [];
        const artifacts = wire.artifacts ?? payloadArtifacts ?? [];
        onEvent({
          type: "tool_completed",
          turnId,
          toolCallId,
          capability,
          displayName: wire.display_name ?? undefined,
          status:
            wire.status ??
            (typeof wire.payload?.status === "string"
              ? wire.payload.status
              : "complete"),
          summary:
            wire.summary ??
            (typeof wire.payload?.summary === "string"
              ? wire.payload.summary
              : "Capability completed"),
          evidenceIds: wire.evidence_ids ?? [],
          resultArtifactId:
            wire.result_artifact_id ??
            (typeof wire.payload?.result_artifact_id === "string"
              ? wire.payload.result_artifact_id
              : undefined),
          receipt,
          artifacts: artifacts.map((artifact) => ({
            artifactId: artifact.artifact_id,
            kind: artifact.kind,
            filename: artifact.filename ?? undefined,
            mediaType: artifact.media_type,
            byteCount: artifact.byte_count,
            observedByteCount: artifact.observed_byte_count,
            sha256: artifact.sha256,
            searchable: artifact.searchable,
            truncated: artifact.truncated,
          })),
          step: wire.step ?? 0,
        });
        return;
      }
      if (wire.type === "approval_required") {
        const turnId = wire.turn_id ?? wire.harness_turn_id;
        if (!turnId || !wire.tool_call_id) return;
        pausedForApproval = true;
        onEvent({
          type: "approval_required",
          turnId,
          toolCallId: wire.tool_call_id,
          approval: wire.approval ?? {
            id: wire.approval_id,
            exact_request: wire.payload ?? {},
          },
        });
        return;
      }
      if (wire.type === "callback_required") {
        const turnId = wire.turn_id;
        if (!turnId || !wire.tool_call_id) return;
        pausedForCallback = true;
        const subagentIds = Array.isArray(wire.subagent_ids)
          ? wire.subagent_ids.filter((id): id is string => typeof id === "string")
          : undefined;
        const waitKind = wire.wait_kind === "process" || wire.wait_kind === "subagents" || wire.wait_kind === "reply"
          ? wire.wait_kind
          : subagentIds?.length ? "subagents" : wire.process_id || wire.results_url ? "process" : undefined;
        onEvent({
          type: "callback_required",
          turnId,
          toolCallId: wire.tool_call_id,
          processId: typeof wire.process_id === "string" ? wire.process_id : undefined,
          resultsUrl: typeof wire.results_url === "string" ? wire.results_url : undefined,
          waitKind,
          subagentIds,
          summary: typeof wire.summary === "string" ? wire.summary : "Waiting for results.",
        });
        return;
      }
      if (wire.type === "status") {
        onEvent({
          type: "status",
          phase:
            typeof wire.payload?.phase === "string"
              ? wire.payload.phase
              : "working",
          detail:
            typeof wire.payload?.detail === "string"
              ? wire.payload.detail
              : "Harness is working.",
          harnessSessionId: wire.harness_session_id ?? body.harnessSessionId,
          harnessTurnId: wire.harness_turn_id ?? undefined,
          previousSessionId:
            typeof wire.payload?.previous_session_id === "string"
              ? wire.payload.previous_session_id
              : undefined,
        });
        return;
      }
      if (
        [
          "turn_status",
          "item_upsert",
          "output_delta",
          "approval",
          "interaction",
          "checkpoint",
          "notice",
        ].includes(wire.type)
      ) {
        onEvent(mapHarnessActivityEvent(wire) as ChatStreamEvent);
        return;
      }
      if (
        [
          "item_started",
          "item_completed",
          "usage",
          "interrupted",
          "completed",
        ].includes(wire.type)
      ) {
        onEvent({
          type: wire.type as
            | "item_started"
            | "item_completed"
            | "usage"
            | "interrupted"
            | "completed",
          harnessSessionId: wire.harness_session_id ?? body.harnessSessionId,
          harnessTurnId: wire.harness_turn_id ?? undefined,
          payload: wire.payload,
        });
        return;
      }
      if (wire.type === "done") {
        if (
          !wire.model ||
          !wire.message ||
          typeof wire.message === "string" ||
          (!wire.provider_id && !wire.harness_profile_id)
        ) {
          protocolFailure = true;
          throw new ApiError(
            "Nebula Core returned an incomplete chat completion.",
            502,
            undefined,
            wire,
          );
        }
        completed = mapChatCompletion(wire as unknown as WireChatCompletion);
        onEvent({ type: "done", ...completed });
      }
    };

    try {
      while (true) {
        let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
        const attemptController = new AbortController();
        const abortAttempt = () => attemptController.abort();
        signal?.addEventListener("abort", abortAttempt, {once: true});
        // Core prepares a new or resumed turn (retrieval planning, compaction and
        // route verification, each a model call) before it answers with headers,
        // so acceptance gets the longest provider budget; a reconnect only
        // attaches to a running turn and keeps the short one.
        const headerTimer = setTimeout(abortAttempt, recovering ? CHAT_RECONNECT_HEADER_TIMEOUT_MS : CHAT_ACCEPTANCE_TIMEOUT_MS);
        try {
          if (signal?.aborted) throw new DOMException("Viewer detached", "AbortError");
          const headers = new Headers({Accept: "text/event-stream", "Content-Type": "application/json"});
          this.authorizeHeaders(headers, recovering ? "GET" : "POST");
          if (!recovering && pending) headers.set("Idempotency-Key", pending.key);
          const recoverReceipt = recovering && pending && (!turnId || (resumeTurnId && !resumeFrameReceived));
          if (recoverReceipt && pending && !pending.commandId) {
            const status = await this.lookupRuntimeRequest(pending.key, attemptController.signal);
            if (!status) throw new PendingRequestError("Core has not received this request yet. Check the conversation before sending it again.", pending);
            pending.commandId = status.command_id;
            pending.status = status;
            pending.state = "accepted";
            await this.pendingStore.save(pending);
            this.notifyContinuity();
          }
          let response = await this.fetchImpl(
            recovering
              ? turnId && !recoverReceipt
                ? `${this.baseUrl}/chat/turns/${encodeURIComponent(turnId)}/events?after=${cursor}${epoch ? `&epoch=${encodeURIComponent(epoch)}` : ""}`
                : `${this.baseUrl}/runtime/requests/${encodeURIComponent(pending!.commandId!)}/response?after=${cursor}`
              : resumeTurnId
                ? `${this.baseUrl}/chat/turns/${encodeURIComponent(resumeTurnId)}/resume`
                : `${this.baseUrl}/chat/completions`,
            {method: recovering ? "GET" : "POST", headers, signal: attemptController.signal, credentials: "same-origin",
              body: recovering || resumeTurnId ? undefined : pending?.body ?? JSON.stringify(chatRequestBody(body, true))},
          );
          if (pending && (!recovering || recoverReceipt)) {
            response = await this.resolveReceipt(response, pending, attemptController.signal);
            if (pending.commandId) onEvent({type: "accepted", commandId: pending.commandId});
          }
          clearTimeout(headerTimer);
          if (!response.ok) {
            if (pending && await this.definitiveRejection(response)) {
              await this.completeRequest(pending);
              pending = undefined;
            }
            throw await responseError(response);
          }
          if (!response.body) throw new Error("The chat response stream was empty.");
          reader = response.body.getReader();
          if (recovering) onEvent({type: "connection", state: "connected"});
          const decoder = new TextDecoder();
          let buffer = "";
          while (true) {
            const {value, done} = await readChatChunk(reader);
            if (signal?.aborted) throw new DOMException("Viewer detached", "AbortError");
            buffer += decoder.decode(value, {stream: !done});
            let separator = buffer.search(/\r?\n\r?\n/);
            while (separator >= 0) {
              const block = buffer.slice(0, separator);
              if (encodedBytes(block) > 1024 * 1024) {
                protocolFailure = true;
                throw new ApiError("The chat stream exceeded its safe frame size. Reload to read saved work.", 502);
              }
              const match = buffer.slice(separator).match(/^\r?\n\r?\n/);
              buffer = buffer.slice(separator + (match?.[0].length ?? 2));
              processBlock(block);
              separator = buffer.search(/\r?\n\r?\n/);
            }
            if (encodedBytes(buffer) > 1024 * 1024) {
              protocolFailure = true;
              throw new ApiError("The chat stream exceeded its safe frame size. Reload to read saved work.", 502);
            }
            if (completed || pausedForApproval || pausedForCallback || cancelled) return completed;
            if (done) break;
          }
          if (buffer.trim()) processBlock(buffer);
          if (completed || pausedForApproval || pausedForCallback || cancelled) return completed;
          throw new Error("The chat connection ended before the turn completed.");
        } catch (error) {
          if (signal?.aborted || protocolFailure) throw error;
          if (error instanceof ApiError && error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status)) throw error;
          // Core answered before accepting the message, so that answer (and its
          // error reference) is the definitive outcome: nothing is uncertain.
          if (!turnId && error instanceof ApiError) throw error;
          // A lost initial acceptance response is uncertain: never POST again.
          if (!turnId && (!pending || !this.getContinuityScope().persistent)) throw new Error("The chat connection was lost before acceptance was confirmed. Reload the conversation to check whether the message was accepted before sending it again.");
          // An accepted turn keeps reconnecting until it answers or the viewer
          // detaches; reconnecting never resubmits the message.
          recovering = true;
          onEvent({type: "connection", state: "reconnecting"});
        } finally {
          clearTimeout(headerTimer);
          signal?.removeEventListener("abort", abortAttempt);
          attemptController.abort();
          if (reader) {
            // Cancel only the viewer; Core retains ownership of execution.
            void reader.cancel().catch(() => { /* diagnostic-expected: an already closed viewer needs no further cancellation. */ });
          }
        }
        await waitForChatReconnect(attempts++, signal);
      }
    } finally {
      // A wait still held when the stream ends is never reported.
      dropHeldQueue();
      // A resume that Core answered is finished as a request even if the viewer
      // left: the turn is saved, and resuming it again is a new request.
      const answeredResume = Boolean(resumeTurnId) && resumeFrameReceived;
      if (pending && (completed || pausedForApproval || pausedForCallback || cancelled || failedTurn || answeredResume)) await this.completeRequest(pending);
    }
  }

  followChatTurn(
    turnId: string,
    fallback: ChatCompletionRequest,
    onEvent: (event: ChatStreamEvent) => void,
    signal?: AbortSignal,
  ): Promise<ChatCompletionResponse | undefined> {
    return this.streamChat(fallback, onEvent, signal, turnId, true);
  }

  resumeChatTurn(
    turnId: string,
    fallback: ChatCompletionRequest,
    onEvent: (event: ChatStreamEvent) => void,
    signal?: AbortSignal,
  ): Promise<ChatCompletionResponse | undefined> {
    return this.streamChat(fallback, onEvent, signal, turnId);
  }

  getPendingChatTurn(
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<ChatTurn | undefined> {
    return this.request<WireChatTurn | null>(
      `chat/sessions/${encodeURIComponent(sessionId)}/pending-turn`,
      { signal },
    ).then((value) => (value ? mapChatTurn(value) : undefined));
  }

  /**
   * Which turn blocks a conversation, without its streamed text or ledger:
   * for polls that only wait for that turn to move on.
   */
  getPendingChatTurnStatus(
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<PendingChatTurnStatus | undefined> {
    return this.request<{ id: string; status: ChatTurn["status"]; revision: number } | null>(
      `chat/sessions/${encodeURIComponent(sessionId)}/pending-turn?view=status`,
      { signal },
    ).then((value) => (value ? { id: value.id, status: value.status, revision: value.revision } : undefined));
  }

  cancelChatTurn(turnId: string): Promise<ChatTurn> {
    return this.request<WireChatTurn>(
      `chat/turns/${encodeURIComponent(turnId)}/cancel`,
      {
        method: "POST",
      },
    ).then(mapChatTurn);
  }

  reconcileChatTool(
    turnId: string,
    request: {
      expectedRevision: number;
      toolCallId: string;
      outcome: "complete" | "failed";
      detail: string;
    },
  ): Promise<ChatTurn> {
    return this.request<WireChatTurn>(
      `chat/turns/${encodeURIComponent(turnId)}/reconcile-tool`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: request.expectedRevision,
          tool_call_id: request.toolCallId,
          outcome: request.outcome,
          detail: request.detail,
        }),
      },
    ).then(mapChatTurn);
  }

  listChatHookExecutions(
    turnId: string,
    signal?: AbortSignal,
  ): Promise<NativeHookExecution[]> {
    return this.request<Array<{
      id: string;
      hook_id: string;
      event_name: string;
      status: NativeHookExecution["status"];
      side_effects: NativeHookExecution["sideEffects"];
      started_at: string;
      completed_at?: string | null;
      error?: string | null;
      late_outcome_status?: NativeHookExecution["lateOutcomeStatus"] | null;
      late_outcome_exit_code?: number | null;
      reconciliation?: Record<string, unknown> | null;
    }>>(`chat/turns/${encodeURIComponent(turnId)}/hooks`, { signal }).then(mapNativeHookExecutions);
  }

  listSessionHookExecutions(
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<NativeHookExecution[]> {
    return this.request<Array<{
      id: string;
      hook_id: string;
      event_name: string;
      status: NativeHookExecution["status"];
      side_effects: NativeHookExecution["sideEffects"];
      started_at: string;
      completed_at?: string | null;
      error?: string | null;
      late_outcome_status?: NativeHookExecution["lateOutcomeStatus"] | null;
      late_outcome_exit_code?: number | null;
      reconciliation?: Record<string, unknown> | null;
    }>>(`chat/sessions/${encodeURIComponent(sessionId)}/hooks`, { signal }).then(mapNativeHookExecutions);
  }

  reconcileChatHook(
    turnId: string,
    request: {
      expectedRevision: number;
      hookExecutionId: string;
      outcome: "complete" | "failed";
      detail: string;
    },
  ): Promise<ChatTurn> {
    return this.request<WireChatTurn>(
      `chat/turns/${encodeURIComponent(turnId)}/reconcile-hook`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: request.expectedRevision,
          hook_execution_id: request.hookExecutionId,
          outcome: request.outcome,
          detail: request.detail,
        }),
      },
    ).then(mapChatTurn);
  }

  getSecurityBrowserWorkspace(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<SecurityBrowserWorkspace> {
    return this.request<WireBrowserWorkspace>(
      `engagements/${encodeURIComponent(engagementId)}/browser-workspace`,
      { signal },
    ).then(mapBrowserWorkspace);
  }

  getSecurityBrowserResearch(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<SecurityBrowserResearchWorkspace> {
    return this.request<WireBrowserResearchWorkspace>(
      `engagements/${encodeURIComponent(engagementId)}/browser-research`,
      { signal },
    ).then(mapBrowserResearchWorkspace);
  }

  createSecurityBrowserCrawl(
    engagementId: string,
    body: {
      sessionId: string;
      identityId: string;
      startUrl: string;
      maxDepth: number;
      maxRequests: number;
      maxConcurrency: number;
      maxDurationSeconds: number;
      maxBodyBytes: number;
    },
  ): Promise<SecurityBrowserCrawlJob> {
    return this.request<WireBrowserCrawlJob>(
      `engagements/${encodeURIComponent(engagementId)}/browser-crawls`,
      {
        method: "POST",
        body: JSON.stringify({
          session_id: body.sessionId,
          identity_id: body.identityId,
          start_url: body.startUrl,
          max_depth: body.maxDepth,
          max_requests: body.maxRequests,
          max_concurrency: body.maxConcurrency,
          max_duration_seconds: body.maxDurationSeconds,
          max_body_bytes: body.maxBodyBytes,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], crawl_jobs: [value], intercepts: [], repeater_tabs: [], token_analyses: [],
    }).crawlJobs[0]);
  }

  transitionSecurityBrowserCrawl(
    crawl: SecurityBrowserCrawlJob,
    action: "queue" | "start" | "progress" | "pause" | "resume" | "retry" | "cancel" | "complete" | "fail",
    operatorId = "operator",
    progress?: { requestsCompleted?: number; nodesDiscovered?: number; checkpoint?: number; frontier?: Array<[string, number]>; visitedUrls?: string[]; error?: string },
  ): Promise<SecurityBrowserCrawlJob> {
    return this.request<WireBrowserCrawlJob>(
      `browser-crawls/${encodeURIComponent(crawl.id)}/state`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: crawl.revision,
          action,
          actor_id: operatorId,
          requests_completed: progress?.requestsCompleted,
          nodes_discovered: progress?.nodesDiscovered,
          checkpoint: progress?.checkpoint,
          frontier: progress?.frontier,
          visited_urls: progress?.visitedUrls,
          error: progress?.error,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], crawl_jobs: [value], intercepts: [], repeater_tabs: [], token_analyses: [],
    }).crawlJobs[0]);
  }

  deleteSecurityBrowserCrawl(crawl: SecurityBrowserCrawlJob): Promise<void> {
    return this.request<void>(
      `browser-crawls/${encodeURIComponent(crawl.id)}?expected_revision=${crawl.revision}`,
      { method: "DELETE" },
    );
  }

  /** Ask Core whether the Project scope allows this address; it answers 403 when not. */
  checkSecurityBrowserNavigation(engagementId: string, url: string): Promise<{ allowed: boolean }> {
    return this.request(`engagements/${encodeURIComponent(engagementId)}/browser-navigation-check`, {
      method: "POST",
      body: JSON.stringify({ url }),
    });
  }

  recordSecurityBrowserSiteNode(
    engagementId: string,
    body: {
      sessionId: string;
      url: string;
      method?: string;
      kind?: SecurityBrowserSiteNode["kind"];
      discoverySource: SecurityBrowserSiteNode["discoverySource"];
      statusCode?: number;
      parameterNames?: string[];
      contentType?: string;
    },
  ): Promise<SecurityBrowserSiteNode> {
    return this.request<WireBrowserSiteNode>(
      `engagements/${encodeURIComponent(engagementId)}/browser-site-nodes`,
      {
        method: "POST",
        body: JSON.stringify({
          session_id: body.sessionId,
          url: body.url,
          method: body.method ?? "GET",
          kind: body.kind ?? "page",
          discovery_source: body.discoverySource,
          status_code: body.statusCode,
          parameter_names: body.parameterNames ?? [],
          content_type: body.contentType,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [value], intercepts: [], repeater_tabs: [], token_analyses: [],
    }).siteNodes[0]);
  }

  decideSecurityBrowserIntercept(
    intercept: SecurityBrowserIntercept,
    decision: "forward" | "drop",
    operatorId = "operator",
    edits?: { method: string; url: string; headers: Array<[string, string]> },
  ): Promise<SecurityBrowserIntercept> {
    return this.request<WireBrowserIntercept>(
      `browser-intercepts/${encodeURIComponent(intercept.id)}/decision`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: intercept.revision,
          decision,
          operator_id: operatorId,
          ...(decision === "forward" && edits ? edits : {}),
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [value], repeater_tabs: [], token_analyses: [],
    }).intercepts[0]);
  }

  createSecurityBrowserIntercept(
    sessionId: string,
    body: { tabId: string; transactionId: string; phase: "request" | "response"; method: string; url: string; headers: Array<[string, string]>; statusCode?: number; timeoutSeconds: number },
  ): Promise<SecurityBrowserIntercept> {
    return this.request<WireBrowserIntercept>(
      `browser-sessions/${encodeURIComponent(sessionId)}/intercepts`,
      {
        method: "POST",
        body: JSON.stringify({
          tab_id: body.tabId,
          transaction_id: body.transactionId,
          phase: body.phase,
          method: body.method,
          url: body.url,
          headers: body.headers,
          status_code: body.statusCode,
          timeout_seconds: body.timeoutSeconds,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [value], repeater_tabs: [], token_analyses: [],
    }).intercepts[0]);
  }

  createSecurityBrowserRepeaterTab(
    engagementId: string,
    body: {
      sessionId: string;
      identityId: string;
      name: string;
      method: string;
      url: string;
      headers?: Array<[string, string]>;
      bodyTemplate?: string;
      sourceExchangeId?: string;
    },
  ): Promise<SecurityBrowserRepeaterTab> {
    return this.request<WireBrowserRepeaterTab>(
      `engagements/${encodeURIComponent(engagementId)}/browser-repeater-tabs`,
      {
        method: "POST",
        body: JSON.stringify({
          session_id: body.sessionId,
          identity_id: body.identityId,
          name: body.name,
          method: body.method,
          url: body.url,
          headers: body.headers ?? [],
          body_template: body.bodyTemplate ?? "",
          source_exchange_id: body.sourceExchangeId,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [], repeater_tabs: [value], token_analyses: [],
    }).repeaterTabs[0]);
  }

  updateSecurityBrowserRepeaterTab(
    tab: SecurityBrowserRepeaterTab,
    body: { name: string; group?: string; notes?: string; method: string; url: string; headers?: Array<[string, string]>; bodyTemplate?: string },
  ): Promise<SecurityBrowserRepeaterTab> {
    return this.request<WireBrowserRepeaterTab>(
      `browser-repeater-tabs/${encodeURIComponent(tab.id)}`,
      {
        method: "PUT",
        body: JSON.stringify({
          expected_revision: tab.revision,
          name: body.name,
          group: body.group ?? tab.group,
          notes: body.notes ?? tab.notes,
          method: body.method,
          url: body.url,
          headers: body.headers ?? [],
          body_template: body.bodyTemplate ?? "",
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [], repeater_tabs: [value], token_analyses: [],
    }).repeaterTabs[0]);
  }

  transitionSecurityBrowserRepeaterTab(
    tab: SecurityBrowserRepeaterTab,
    action: "queue" | "start" | "cancel" | "complete" | "fail" | "retry",
    operatorId = "operator",
    error?: string,
  ): Promise<SecurityBrowserRepeaterTab> {
    return this.request<WireBrowserRepeaterTab>(
      `browser-repeater-tabs/${encodeURIComponent(tab.id)}/state`,
      { method: "POST", body: JSON.stringify({ expected_revision: tab.revision, action, actor_id: operatorId, error }) },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [], repeater_tabs: [value], token_analyses: [],
    }).repeaterTabs[0]);
  }

  recordSecurityBrowserRepeaterResult(
    tab: SecurityBrowserRepeaterTab,
    body: { exchangeId?: string; statusCode?: number; responseHeaders?: Array<[string, string]>; responseBytes?: number; durationMs?: number; responseBodyArtifactId?: string; error?: string },
    operatorId = "native-browser",
  ): Promise<SecurityBrowserRepeaterResult> {
    return this.request<WireBrowserRepeaterResult>(
      `browser-repeater-tabs/${encodeURIComponent(tab.id)}/results`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: tab.revision,
          exchange_id: body.exchangeId,
          status_code: body.statusCode,
          response_headers: body.responseHeaders ?? [],
          response_bytes: body.responseBytes,
          duration_ms: body.durationMs,
          response_body_artifact_id: body.responseBodyArtifactId,
          error: body.error,
          actor_id: operatorId,
        }),
      },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [], repeater_tabs: [], repeater_results: [value], token_analyses: [],
    }).repeaterResults[0]);
  }

  deleteSecurityBrowserRepeaterTab(tab: SecurityBrowserRepeaterTab): Promise<void> {
    return this.request<void>(
      `browser-repeater-tabs/${encodeURIComponent(tab.id)}?expected_revision=${tab.revision}`,
      { method: "DELETE" },
    );
  }

  securityBrowserDecode(operation: string, value: string): Promise<{ operation: string; result: unknown; bytes: number }> {
    return this.request("browser-utilities/decode", {
      method: "POST",
      body: JSON.stringify({ operation, value }),
    });
  }

  securityBrowserCompare(mode: string, left: string, right: string): Promise<{ mode: string; equal: boolean; similarity?: number; diff?: string[] }> {
    return this.request("browser-utilities/compare", {
      method: "POST",
      body: JSON.stringify({ mode, left, right }),
    });
  }

  createSecurityBrowserTokenAnalysis(
    engagementId: string,
    body: { sessionId: string; name: string; samples: string[] },
  ): Promise<SecurityBrowserTokenAnalysis> {
    return this.request<WireBrowserTokenAnalysis>(
      `engagements/${encodeURIComponent(engagementId)}/browser-token-analyses`,
      { method: "POST", body: JSON.stringify({ session_id: body.sessionId, name: body.name, samples: body.samples }) },
    ).then((value) => mapBrowserResearchWorkspace({
      site_nodes: [], intercepts: [], repeater_tabs: [], token_analyses: [value],
    }).tokenAnalyses[0]);
  }

  getSecurityBrowserAutomation(
    engagementId: string,
    signal?: AbortSignal,
  ): Promise<SecurityBrowserAutomationStatus> {
    return this.request<WireBrowserAutomationStatus>(
      `engagements/${encodeURIComponent(engagementId)}/browser-automation`,
      { signal },
    ).then(mapBrowserAutomationStatus);
  }

  getRunBrowserAutomation(
    runId: string,
    signal?: AbortSignal,
  ): Promise<SecurityBrowserAutomationStatus> {
    return this.request<WireBrowserAutomationStatus>(
      `runs/${encodeURIComponent(runId)}/browser-automation`,
      { signal },
    ).then(mapBrowserAutomationStatus);
  }

  claimSecurityBrowserCommand(commandId: string, deviceId: string): Promise<SecurityBrowserCommand> {
    return this.request<WireBrowserCommand>(
      `browser-automation/commands/${encodeURIComponent(commandId)}/claim`,
      { method: "POST", body: JSON.stringify({ device_id: deviceId }) },
    ).then(mapBrowserCommand);
  }

  finishSecurityBrowserCommand(
    command: SecurityBrowserCommand,
    body: { deviceId: string; claimToken: string; state: "complete" | "failed"; result?: Record<string, unknown>; evidenceIds?: string[]; error?: string },
  ): Promise<SecurityBrowserCommand> {
    return this.request<WireBrowserCommand>(
      `browser-automation/commands/${encodeURIComponent(command.id)}/result`,
      {
        method: "POST",
        body: JSON.stringify({
          device_id: body.deviceId,
          claim_token: body.claimToken,
          state: body.state,
          result: body.result ?? {},
          evidence_ids: body.evidenceIds ?? [],
          error: body.error,
        }),
      },
    ).then(mapBrowserCommand);
  }

  stopSecurityBrowserAutomation(runId: string): Promise<SecurityBrowserAutomationStatus> {
    return this.request<WireBrowserAutomationStatus>(
      `runs/${encodeURIComponent(runId)}/browser-automation/stop`,
      { method: "POST" },
    ).then(mapBrowserAutomationStatus);
  }

  stopAgentSecurity(engagementId: string): Promise<{ stopped_sessions: number }> {
    return this.request<{ stopped_sessions: number }>(
      `engagements/${encodeURIComponent(engagementId)}/agent-security/stop`,
      { method: "POST" },
    );
  }

  createSecurityBrowserIdentity(
    engagementId: string,
    body: { name: string; description?: string; color?: string; ephemeral?: boolean },
  ): Promise<SecurityBrowserIdentity> {
    return this.request<WireBrowserIdentity>(
      `engagements/${encodeURIComponent(engagementId)}/browser-identities`,
      {
        method: "POST",
        body: JSON.stringify({
          name: body.name,
          description: body.description ?? "",
          color: body.color ?? "#7c6cff",
          ephemeral: body.ephemeral ?? false,
        }),
      },
    ).then(mapBrowserIdentity);
  }

  createSecurityBrowserSession(
    engagementId: string,
    body: { name: string; identityId: string; captureMode?: SecurityBrowserSession["captureMode"] },
  ): Promise<SecurityBrowserSession> {
    return this.request<WireBrowserSession>(
      `engagements/${encodeURIComponent(engagementId)}/browser-sessions`,
      {
        method: "POST",
        body: JSON.stringify({ name: body.name, identity_id: body.identityId, capture_mode: body.captureMode ?? "headers" }),
      },
    ).then(mapBrowserSession);
  }

  syncSecurityBrowserSession(
    session: SecurityBrowserSession,
    tabs: SecurityBrowserSession["tabs"],
    activeTabId: string | undefined,
    deviceOwner: string,
  ): Promise<SecurityBrowserSession> {
    return this.request<WireBrowserSession>(
      `browser-sessions/${encodeURIComponent(session.id)}/tabs`,
      {
        method: "PUT",
        body: JSON.stringify({
          expected_revision: session.revision,
          tabs: tabs.map((tab) => ({
            id: tab.id,
            url: tab.url,
            title: tab.title,
            position: tab.position,
            last_scope_state: tab.lastScopeState,
            last_scope_revision: tab.lastScopeRevision,
          })),
          active_tab_id: activeTabId,
          device_owner: deviceOwner,
        }),
      },
    ).then(mapBrowserSession);
  }

  updateSecurityBrowserCapture(
    session: SecurityBrowserSession,
    body: Pick<SecurityBrowserSession, "captureMode" | "proxyEnabled" | "interceptionEnabled" | "upstreamProxyEnabled" | "upstreamProxyUrl" | "upstreamProxyCredentialRef"> & { trustAcknowledged?: boolean },
  ): Promise<SecurityBrowserSession> {
    return this.request<WireBrowserSession>(
      `browser-sessions/${encodeURIComponent(session.id)}/capture-settings`,
      {
        method: "PUT",
        body: JSON.stringify({
          expected_revision: session.revision,
          capture_mode: body.captureMode,
          proxy_enabled: body.proxyEnabled,
          trust_acknowledged: body.trustAcknowledged ?? session.proxyTrustAcknowledged,
          interception_enabled: body.interceptionEnabled,
          upstream_proxy_enabled: body.upstreamProxyEnabled,
          upstream_proxy_url: body.upstreamProxyUrl,
          upstream_proxy_credential_ref: body.upstreamProxyCredentialRef,
        }),
      },
    ).then(mapBrowserSession);
  }

  recordSecurityBrowserTraffic(
    sessionId: string,
    body: {
      tabId: string;
      method: string;
      url: string;
      protocol: SecurityBrowserExchange["protocol"];
      statusCode?: number;
      requestHeaders: Record<string, string>;
      responseHeaders: Record<string, string>;
      requestBodyArtifactId?: string;
      responseBodyArtifactId?: string;
      requestBytes?: number;
      responseBytes?: number;
      durationMs?: number;
      error?: string;
      blocked?: boolean;
      truncated?: boolean;
    },
  ): Promise<SecurityBrowserExchange> {
    return this.request<WireBrowserExchange>(
      `browser-sessions/${encodeURIComponent(sessionId)}/traffic`,
      {
        method: "POST",
        body: JSON.stringify({
          tab_id: body.tabId,
          method: body.method,
          url: body.url,
          protocol: body.protocol,
          status_code: body.statusCode,
          request_headers: body.requestHeaders,
          response_headers: body.responseHeaders,
          request_body_artifact_id: body.requestBodyArtifactId,
          response_body_artifact_id: body.responseBodyArtifactId,
          request_bytes: body.requestBytes,
          response_bytes: body.responseBytes,
          duration_ms: body.durationMs,
          error: body.error,
          blocked: body.blocked,
          truncated: body.truncated,
        }),
      },
    ).then(mapBrowserExchange);
  }

  uploadSecurityBrowserBodyArtifact(
    sessionId: string,
    body: {
      direction: "request" | "response";
      contentBase64: string;
      mediaType?: string;
      filename?: string;
      truncated?: boolean;
    },
  ): Promise<{ id: string; sha256: string; size: number; redacted: boolean }> {
    return this.request<{
      id: string;
      sha256: string;
      size: number;
      redacted: boolean;
    }>(`browser-sessions/${encodeURIComponent(sessionId)}/body-artifacts`, {
      method: "POST",
      body: JSON.stringify({
        direction: body.direction,
        content_base64: body.contentBase64,
        media_type: body.mediaType,
        filename: body.filename ?? `browser-${body.direction}-body.txt`,
        truncated: body.truncated ?? false,
      }),
    });
  }

  recordSecurityBrowserWebSocketFrame(
    sessionId: string,
    body: {
      exchangeId: string;
      direction: SecurityBrowserWebSocketFrame["direction"];
      opcode: SecurityBrowserWebSocketFrame["opcode"];
      payloadPreview: string;
      payloadSha256: string;
      payloadBytes: number;
      truncated: boolean;
    },
  ): Promise<SecurityBrowserWebSocketFrame> {
    return this.request<WireBrowserWebSocketFrame>(
      `browser-sessions/${encodeURIComponent(sessionId)}/websocket-frames`,
      {
        method: "POST",
        body: JSON.stringify({
          exchange_id: body.exchangeId,
          direction: body.direction,
          opcode: body.opcode,
          payload_preview: body.payloadPreview,
          payload_sha256: body.payloadSha256,
          payload_bytes: body.payloadBytes,
          truncated: body.truncated,
        }),
      },
    ).then(mapBrowserWebSocketFrame);
  }

  proposeSecurityBrowserAction(
    sessionId: string,
    body: {
      tabId: string;
      kind: SecurityBrowserAction["kind"];
      locator?: Record<string, string>;
      arguments?: Record<string, unknown>;
      proposal: string;
      proposedBy: string;
      pageUrl: string;
    },
  ): Promise<SecurityBrowserAction> {
    return this.request<WireBrowserAction>(
      `browser-sessions/${encodeURIComponent(sessionId)}/actions`,
      {
        method: "POST",
        body: JSON.stringify({
          tab_id: body.tabId,
          kind: body.kind,
          locator: body.locator ?? {},
          arguments: body.arguments ?? {},
          proposal: body.proposal,
          proposed_by: body.proposedBy,
          page_url: body.pageUrl,
        }),
      },
    ).then(mapBrowserAction);
  }

  decideSecurityBrowserAction(
    action: SecurityBrowserAction,
    decision: "approve" | "reject",
    operatorId = "operator",
  ): Promise<SecurityBrowserAction> {
    return this.request<WireBrowserAction>(
      `browser-actions/${encodeURIComponent(action.id)}/decision`,
      { method: "POST", body: JSON.stringify({ expected_revision: action.revision, operator_id: operatorId, decision }) },
    ).then(mapBrowserAction);
  }

  startSecurityBrowserAction(
    action: SecurityBrowserAction,
    deviceId = "desktop",
  ): Promise<SecurityBrowserAction> {
    return this.request<WireBrowserAction>(
      `browser-actions/${encodeURIComponent(action.id)}/start`,
      { method: "POST", body: JSON.stringify({ expected_revision: action.revision, device_id: deviceId }) },
    ).then(mapBrowserAction);
  }

  finishSecurityBrowserAction(
    action: SecurityBrowserAction,
    body: { state: "complete" | "failed"; deviceId?: string; result?: Record<string, unknown>; evidenceIds?: string[]; error?: string },
  ): Promise<SecurityBrowserAction> {
    return this.request<WireBrowserAction>(
      `browser-actions/${encodeURIComponent(action.id)}/result`,
      {
        method: "POST",
        body: JSON.stringify({
          expected_revision: action.revision,
          device_id: body.deviceId ?? "desktop",
          state: body.state,
          result: body.result ?? {},
          evidence_ids: body.evidenceIds ?? [],
          error: body.error,
        }),
      },
    ).then(mapBrowserAction);
  }

  createSecurityBrowserHandoff(
    sessionId: string,
    body: { requestedByDeviceId: string; command: SecurityBrowserHandoff["command"]; tabId?: string; url?: string },
  ): Promise<SecurityBrowserHandoff> {
    return this.request<WireBrowserHandoff>(
      `browser-sessions/${encodeURIComponent(sessionId)}/handoffs`,
      {
        method: "POST",
        body: JSON.stringify({
          requested_by_device_id: body.requestedByDeviceId,
          command: body.command,
          tab_id: body.tabId,
          url: body.url,
        }),
      },
    ).then(mapBrowserHandoff);
  }

  claimSecurityBrowserHandoff(
    handoff: SecurityBrowserHandoff,
    desktopDeviceId = "desktop",
  ): Promise<SecurityBrowserHandoff> {
    return this.request<WireBrowserHandoff>(
      `browser-handoffs/${encodeURIComponent(handoff.id)}/claim`,
      { method: "POST", body: JSON.stringify({ expected_revision: handoff.revision, desktop_device_id: desktopDeviceId }) },
    ).then(mapBrowserHandoff);
  }

  finishSecurityBrowserHandoff(
    handoff: SecurityBrowserHandoff,
    state: "complete" | "failed",
    error?: string,
    desktopDeviceId = "desktop",
  ): Promise<SecurityBrowserHandoff> {
    return this.request<WireBrowserHandoff>(
      `browser-handoffs/${encodeURIComponent(handoff.id)}/result`,
      { method: "POST", body: JSON.stringify({ expected_revision: handoff.revision, desktop_device_id: desktopDeviceId, state, error }) },
    ).then(mapBrowserHandoff);
  }
}

/** A receipt is JSON; any other body is the request's own answer, read by its caller. */
async function receiptBody(response: Response): Promise<unknown> {
  try { return await response.clone().json(); }
  catch { return undefined; /* diagnostic-expected: a non-JSON 202 or 409 is not a receipt; the caller reads and reports the response itself. */ }
}

function requestWasCancelled(error: unknown, signal?: AbortSignal | null): boolean {
  return signal?.aborted === true
    || (typeof error === "object" && error !== null && (error as { name?: unknown }).name === "AbortError");
}

export function mapUpstreamProviders(value: unknown): UpstreamProviderOption[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const row = item as Record<string, unknown>;
    if (typeof row.slug !== "string" || typeof row.name !== "string") return [];
    const headquarters = typeof row.headquarters === "string" ? row.headquarters : undefined;
    const datacenters = Array.isArray(row.datacenters)
      ? row.datacenters.filter((code): code is string => typeof code === "string")
      : [];
    return [{ slug: row.slug, name: row.name, ...(headquarters ? { headquarters } : {}), ...(datacenters.length ? { datacenters } : {}) }];
  });
}
