import type { ApiClient } from "./client";
import { parseButlerCaseStatus, type ButlerCaseStatus } from "../butlerStage";
import { parseChatWorkStage } from "../pages/workStages";
import { withFreshSessionRevision } from "./sessionRevision";
import type { ChatSessionSummary, ChatWorkStage } from "./types";

export type ButlerBoardState = "waiting" | "working" | "failed" | "idle";

/** The board's sections, by goal status: running; paused, blocked or proposed; completed or cancelled. */
export type ButlerBoardSection = "active" | "idle" | "completed";
export const BOARD_SECTIONS: readonly ButlerBoardSection[] = ["active", "idle", "completed"];
export const SECTION_LABEL: Record<ButlerBoardSection, string> = { active: "Active", idle: "Idle", completed: "Completed" };
/** What the board shows: Core's sections plus Held, the chats set aside by a chat hold. */
export type BoardViewSection = ButlerBoardSection | "held";
export const VIEW_SECTION_LABEL: Record<BoardViewSection, string> = { ...SECTION_LABEL, held: "Held" };

/** The chat hold that set a card's chat aside. */
export interface BoardChatHold {
  id: string;
  batchId?: string;
  reason: string;
  createdAt: string;
}

export interface ButlerBoardItem {
  sessionId: string;
  title: string;
  project: { id: string; name: string };
  section: ButlerBoardSection;
  state: ButlerBoardState;
  backend: "provider" | "harness";
  providerProfileId?: string;
  harnessProfileId?: string;
  model?: string;
  parentSessionId?: string;
  isSubagent: boolean;
  turnId?: string;
  turnStatus?: string;
  turnStartedAt?: string;
  updatedAt: string;
  /** One line from Core: what the chat is doing or waiting for. */
  now?: string;
  attention?: { kind: "approval" | "question" | "recovery" | "proposal"; actionId?: string; summary: string; requestedAt?: string };
  goal?: { objective: string; status: string; currentStep: number; planLength: number; /** The plan entry being worked on; currentStep counts turns. */ activePlanIndex?: number; revision?: number; modelRefusal?: BoardModelRefusal };
  /** "butler" when Butler started this chat on its own authority. */
  startedBy?: "butler";
  /** "butler" when Butler proposed this chat; a draft until the operator starts it. */
  proposedBy?: "butler";
  sessionRevision?: number;
  /** Operator-set: this chat (or its project) is taken first wherever work waits. */
  priority?: "high";
  /** Who pinned this goal to its runtime (Goal models pin); quota moves and routing leave it. */
  runtimePin?: "operator" | "butler";
  /** Set when a chat hold covers this chat; it shows under Held. */
  hold?: BoardChatHold;
  /** Butler's newest open (or freshly resolved) recovery case about this chat. */
  butlerCase?: { id: string; status: ButlerCaseStatus; sessionId?: string; updatedAt?: string };
  /** The project Work stage of the Work item assigned to this chat. */
  workStage?: ChatWorkStage;
  /** What the chat's newest turn ran on; its configured runtime may have changed since. */
  lastTurn?: { backend: "provider" | "harness"; providerProfileId?: string; model: string; at: string };
}

/** Model refusals Core recorded on a goal; ``paused`` while one holds the goal for the operator's review. */
export interface BoardModelRefusal {
  paused: boolean;
  count: number;
  reason?: string;
}

export type ButlerBoardCounts = Record<ButlerBoardSection, number>;

export interface BoardCoordinationGroup {
  id: string;
  project_id: string;
  session_ids: string[];
  members: Array<{ session_id: string; title: string; status: string }>;
}

function coordinationPath(projectId: string) {
  return `butler/coordination/${encodeURIComponent(projectId)}`;
}

export async function startBoardCoordination(api: ApiClient, projectId: string, sessionIds: string[]) {
  return api.request<Pick<BoardCoordinationGroup, "id" | "session_ids">>(coordinationPath(projectId), {
    method: "POST",
    body: JSON.stringify({ session_ids: sessionIds }),
  });
}

export async function stopBoardCoordination(api: ApiClient, group: BoardCoordinationGroup) {
  await api.request(`${coordinationPath(group.project_id)}/${encodeURIComponent(group.id)}`, { method: "DELETE" });
}

export interface ButlerBoard {
  /** Exact goal chats per section, across every project. */
  counts: ButlerBoardCounts;
  /** Active chats by turn state (and Butler's proposals as waiting); only on a poll. */
  states?: Record<Exclude<ButlerBoardState, "idle">, number>;
  /** Every project with a goal chat, with exact section counts. */
  projects: Array<{ id: string; name: string; counts: ButlerBoardCounts }>;
  items: ButlerBoardItem[];
  coordinationGroups?: BoardCoordinationGroup[];
  nextOffset?: number;
  /** A section had more chats than Core returned; the counts stay exact. */
  truncated: boolean;
  /** Searched goal chats per Work stage label, in stage order; the stage filter does not narrow these. */
  stages: BoardStageCount[];
  /** Searched goal chats with no Work stage, per section. */
  noStage: ButlerBoardCounts;
  /** Open operator action requests ("Needs you:" Work items), most urgent first; only on a poll. */
  operatorActions: OperatorActionRequest[];
}

export type OperatorActionUrgency = "low" | "normal" | "high" | "blocking";

/** Something only the operator can do (restart a host, plug in a device…), as Butler recorded it. */
export interface OperatorActionRequest {
  /** The Work item that holds the request. */
  id: string;
  project: { id: string; name: string };
  title: string;
  /** False for an older plain "Needs you:" Work item without Butler's typed record. */
  typed: boolean;
  action: string;
  actionLabel: string;
  deviceOrHost: string;
  reason: string;
  urgency: OperatorActionUrgency;
  status: "open" | "closed" | "cancelled";
  goal?: { sessionId: string; title: string; status?: string };
  evidence: string[];
  check?: { kind: string; params: Record<string, unknown> };
  /** Butler's newest evaluation of the auto-check; ``passed`` is null when it could not tell. */
  lastCheck?: { passed: boolean | null; detail: string; checkedAt: string };
  /** Raised as an approval: the operator answers Approve or Deny instead of Done. */
  approval: boolean;
  createdAt: string;
  /** Changes with every check-in, so closing a reopened item is a new answer. */
  workRevision?: number;
}

/** How the operator answers a request on the board. */
export type OperatorActionOutcome = "done" | "cancelled" | "approved" | "denied";

interface WireOperatorAction {
  id: string;
  project: { id: string; name: string };
  title: string;
  typed: boolean;
  action: string;
  action_label: string;
  device_or_host: string;
  reason: string;
  urgency: string;
  status: string;
  goal?: { session_id: string; title?: string | null; status?: string | null } | null;
  evidence?: string[] | null;
  check?: { kind: string; params?: Record<string, unknown> | null } | null;
  last_check?: { passed: boolean | null; detail?: string | null; checked_at: string } | null;
  approval?: boolean | null;
  created_at: string;
  work_revision?: number | null;
}

/** One Work stage label across projects, with its goal chats per section. */
export interface BoardStageCount {
  label: string;
  counts: ButlerBoardCounts;
}

interface WireItem {
  session_id: string;
  title: string;
  project: { id: string; name: string };
  section?: ButlerBoardSection | null;
  state: ButlerBoardState;
  backend: "provider" | "harness";
  provider_profile_id?: string | null;
  harness_profile_id?: string | null;
  model?: string | null;
  parent_session_id?: string | null;
  is_subagent: boolean;
  turn_id?: string | null;
  turn_status?: string | null;
  turn_started_at?: string | null;
  updated_at: string;
  now?: string | null;
  attention?: { kind: "approval" | "question" | "recovery" | "proposal"; action_id?: string | null; summary: string; requested_at?: string | null } | null;
  goal?: { objective: string; status: string; current_step: number; plan_length: number; active_plan_index?: number | null; revision?: number | null; model_refusal?: { paused: boolean; count: number; reason?: string | null } | null } | null;
  started_by?: string | null;
  proposed_by?: string | null;
  session_revision?: number | null;
  priority?: string | null;
  runtime_pin?: string | null;
  hold?: { id: string; batch_id?: string | null; reason: string; created_at: string } | null;
  butler_case?: { id: string; status: string; session_id?: string | null; updated_at?: string | null } | null;
  work_stage?: unknown;
  last_turn?: { backend: "provider" | "harness"; provider_profile_id?: string | null; model: string; created_at: string } | null;
}

interface WireBoard {
  counts: ButlerBoardCounts;
  states?: Record<Exclude<ButlerBoardState, "idle">, number> | null;
  projects?: Array<{ id: string; name: string; counts: ButlerBoardCounts }> | null;
  items: WireItem[];
  coordination_groups?: BoardCoordinationGroup[];
  next_offset?: number | null;
  truncated: boolean;
  stages?: Array<{ label: string; counts: ButlerBoardCounts }> | null;
  no_stage?: ButlerBoardCounts | null;
  operator_actions?: WireOperatorAction[] | null;
}

const URGENCIES: readonly OperatorActionUrgency[] = ["blocking", "high", "normal", "low"];

function mapOperatorAction(wire: WireOperatorAction): OperatorActionRequest {
  const urgency = URGENCIES.find((value) => value === wire.urgency) ?? "normal";
  const status = wire.status === "closed" || wire.status === "cancelled" ? wire.status : "open";
  return {
    id: wire.id,
    project: wire.project,
    title: wire.title,
    typed: wire.typed,
    action: wire.action,
    actionLabel: wire.action_label,
    deviceOrHost: wire.device_or_host,
    reason: wire.reason,
    urgency,
    status,
    goal: wire.goal ? { sessionId: wire.goal.session_id, title: wire.goal.title ?? "", status: wire.goal.status ?? undefined } : undefined,
    evidence: wire.evidence ?? [],
    check: wire.check ? { kind: wire.check.kind, params: wire.check.params ?? {} } : undefined,
    lastCheck: wire.last_check ? { passed: wire.last_check.passed, detail: wire.last_check.detail ?? "", checkedAt: wire.last_check.checked_at } : undefined,
    approval: wire.approval === true,
    createdAt: wire.created_at,
    workRevision: wire.work_revision ?? undefined,
  };
}

/** Most urgent first; Core already orders them, this keeps an edited list in order. */
export function sortOperatorActions(requests: readonly OperatorActionRequest[]): OperatorActionRequest[] {
  return [...requests].sort((a, b) => (URGENCIES.indexOf(a.urgency) - URGENCIES.indexOf(b.urgency)) || a.createdAt.localeCompare(b.createdAt));
}

/** What a request's auto-check says now. */
export function operatorActionCheckLabel(request: Pick<OperatorActionRequest, "check" | "lastCheck"> & { approval?: boolean }): string {
  if (!request.check) return request.approval ? "Waiting for your decision" : "No auto-check: mark it done when finished";
  const last = request.lastCheck;
  if (!last) return `Auto-check ${request.check.kind}: not run yet`;
  const detail = last.detail ? ` (${last.detail})` : "";
  if (last.passed === true) return `Auto-check ${request.check.kind} passes${detail}; closing`;
  if (last.passed === false) return `Auto-check ${request.check.kind}: not yet${detail}`;
  return `Auto-check ${request.check.kind}: unknown${detail}`;
}

/** Summaries Core reads back: a check-in starting with the cancel text cancels the request. */
export const OPERATOR_ACTION_DONE_SUMMARY = "Operator marked this request done from the Butler board.";
export const OPERATOR_ACTION_CANCEL_SUMMARY = "Operator cancelled this request from the Butler board.";
/** Core reads these back as the operator's decision on an approval request. */
export const OPERATOR_ACTION_APPROVE_SUMMARY = "Operator approved this request from the Butler board.";
export const OPERATOR_ACTION_DENY_SUMMARY = "Operator denied this request from the Butler board.";
const OUTCOME_SUMMARY: Record<OperatorActionOutcome, string> = {
  done: OPERATOR_ACTION_DONE_SUMMARY,
  cancelled: OPERATOR_ACTION_CANCEL_SUMMARY,
  approved: OPERATOR_ACTION_APPROVE_SUMMARY,
  denied: OPERATOR_ACTION_DENY_SUMMARY,
};

/**
 * Mark a request done, approve or deny it, or cancel it: a Work check-in that
 * closes its Work item. Butler's next check records the outcome (and the
 * decision) and resumes a goal that was waiting on a done or decided request.
 */
export async function resolveOperatorAction(api: ApiClient, request: Pick<OperatorActionRequest, "id" | "project" | "workRevision">, outcome: OperatorActionOutcome): Promise<void> {
  await api.request(`engagements/${encodeURIComponent(request.project.id)}/work/${encodeURIComponent(request.id)}/updates`, {
    method: "POST",
    body: JSON.stringify({
      summary: OUTCOME_SUMMARY[outcome],
      status: "done",
      request_id: `board-operator-action:${request.id}${request.workRevision === undefined ? "" : `:${request.workRevision}`}`,
    }),
  });
}

/** The section a goal status belongs to. */
export function sectionOfGoalStatus(status: string | undefined): ButlerBoardSection {
  if (status === "running") return "active";
  if (status === "completed" || status === "cancelled") return "completed";
  return "idle";
}

function mapItem(item: WireItem): ButlerBoardItem {
  return {
    sessionId: item.session_id,
    title: item.title,
    project: item.project,
    section: item.section ?? sectionOfGoalStatus(item.goal?.status),
    state: item.state,
    backend: item.backend,
    providerProfileId: item.provider_profile_id ?? undefined,
    harnessProfileId: item.harness_profile_id ?? undefined,
    model: item.model ?? undefined,
    lastTurn: item.last_turn?.model ? {
      backend: item.last_turn.backend === "harness" ? "harness" : "provider",
      providerProfileId: item.last_turn.provider_profile_id ?? undefined,
      model: item.last_turn.model,
      at: item.last_turn.created_at,
    } : undefined,
    parentSessionId: item.parent_session_id ?? undefined,
    isSubagent: item.is_subagent,
    turnId: item.turn_id ?? undefined,
    turnStatus: item.turn_status ?? undefined,
    turnStartedAt: item.turn_started_at ?? undefined,
    updatedAt: item.updated_at,
    now: item.now ?? undefined,
    attention: item.attention ? {
      kind: item.attention.kind,
      actionId: item.attention.action_id ?? undefined,
      summary: item.attention.summary,
      requestedAt: item.attention.requested_at ?? undefined,
    } : undefined,
    goal: item.goal ? {
      objective: item.goal.objective,
      status: item.goal.status,
      currentStep: item.goal.current_step,
      planLength: item.goal.plan_length,
      activePlanIndex: item.goal.active_plan_index ?? undefined,
      revision: item.goal.revision ?? undefined,
      modelRefusal: item.goal.model_refusal ? {
        paused: item.goal.model_refusal.paused,
        count: item.goal.model_refusal.count,
        reason: item.goal.model_refusal.reason ?? undefined,
      } : undefined,
    } : undefined,
    startedBy: item.started_by === "butler" ? "butler" : undefined,
    proposedBy: item.proposed_by === "butler" ? "butler" : undefined,
    sessionRevision: item.session_revision ?? undefined,
    priority: item.priority === "high" ? "high" : undefined,
    runtimePin: item.runtime_pin === "operator" || item.runtime_pin === "butler" ? item.runtime_pin : undefined,
    hold: item.hold ? {
      id: item.hold.id,
      batchId: item.hold.batch_id ?? undefined,
      reason: item.hold.reason,
      createdAt: item.hold.created_at,
    } : undefined,
    butlerCase: mapButlerCase(item.butler_case),
    workStage: parseChatWorkStage(item.work_stage),
  };
}

function mapButlerCase(value: WireItem["butler_case"]): ButlerBoardItem["butlerCase"] {
  const status = parseButlerCaseStatus(value?.status);
  if (!value || !status) return undefined;
  return { id: value.id, status, sessionId: value.session_id ?? undefined, updatedAt: value.updated_at ?? undefined };
}

export interface ButlerBoardQuery {
  q?: string;
  /** One section's page; without it Core answers the poll (Active and Idle). */
  section?: ButlerBoardSection;
  projectId?: string;
  offset?: number;
  limit?: number;
  order?: "chat_id";
  /** Only goal chats in these Work stages (labels) or, with ``noStage``, without one. */
  stages?: BoardStageFilter;
}

function boardQuery(options: ButlerBoardQuery): string {
  const query = new URLSearchParams();
  if (options.q?.trim()) query.set("q", options.q.trim());
  if (options.section) query.set("section", options.section);
  if (options.projectId) query.set("project_id", options.projectId);
  if (options.offset) query.set("offset", String(options.offset));
  if (options.limit) query.set("limit", String(options.limit));
  if (options.order) query.set("order", options.order);
  for (const label of options.stages?.labels ?? []) query.append("stage", label);
  if (options.stages?.noStage) query.set("no_stage", "true");
  return query.size ? `?${query}` : "";
}

/** The board for a poll: undefined when Core answered 304 for ``etag``. */
export async function getButlerBoardIfChanged(
  api: ApiClient,
  options: ButlerBoardQuery,
  etag: string | undefined,
  signal?: AbortSignal,
): Promise<{ board: ButlerBoard; etag?: string } | undefined> {
  const answer = await api.requestIfChanged<WireBoard>(`butler/board${boardQuery(options)}`, etag, { signal });
  if (!answer) return undefined;
  return {
    board: {
      counts: answer.value.counts,
      states: answer.value.states ?? undefined,
      projects: answer.value.projects ?? [],
      items: answer.value.items.map(mapItem),
      coordinationGroups: answer.value.coordination_groups,
      nextOffset: answer.value.next_offset ?? undefined,
      truncated: answer.value.truncated,
      stages: answer.value.stages ?? [],
      noStage: answer.value.no_stage ?? emptyCounts(),
      operatorActions: sortOperatorActions((answer.value.operator_actions ?? []).map(mapOperatorAction)),
    },
    etag: answer.etag,
  };
}

/** "project" groups by project (the default); "attention" is the Status grouping: the three sections. */
export type ButlerBoardGrouping = "attention" | "project";

export interface ButlerBoardSectionGroup {
  section: BoardViewSection;
  items: ButlerBoardItem[];
  /** Core's exact count while the search matches Core's, else the matched cards. */
  count: number;
}

export interface ButlerBoardGroup {
  key: string;
  /** The project's name; none for the Status grouping. */
  label?: string;
  total: number;
  sections: ButlerBoardSectionGroup[];
}

/** The key that groups Completed pages and remembered sections for the Status grouping. */
export const ALL_PROJECTS = "all";

const STATE_ORDER: ButlerBoardState[] = ["waiting", "working", "failed", "idle"];

function emptyCounts(): ButlerBoardCounts {
  return { active: 0, idle: 0, completed: 0 };
}

/**
 * Group board cards into Active, Idle and Completed. By project, each
 * project holds the three sections, projects with a chat needing the operator
 * first; the Status grouping is the three sections across projects. Active
 * lists chats needing the operator first. Completed cards come from pages
 * loaded on request (``completed`` by project ID, or ``ALL_PROJECTS``).
 * ``projects`` carries Core's exact counts; with ``coreCounts`` false (the
 * search box is ahead of Core's search) the counts are the matched cards.
 */
export function groupButlerBoard(
  items: readonly ButlerBoardItem[],
  grouping: ButlerBoardGrouping,
  options: { projects?: ButlerBoard["projects"]; completed?: Record<string, readonly ButlerBoardItem[]>; coreCounts?: boolean } = {},
): ButlerBoardGroup[] {
  const projects = options.projects ?? [];
  const completed = options.completed ?? {};
  const coreCounts = options.coreCounts ?? true;
  const rank = (item: ButlerBoardItem) => STATE_ORDER.indexOf(item.state);
  const high = (item: ButlerBoardItem) => (item.priority === "high" ? 0 : 1);
  const build = (key: string, label: string | undefined, listed: readonly ButlerBoardItem[], done: readonly ButlerBoardItem[], counts: ButlerBoardCounts | undefined): ButlerBoardGroup => {
    // Held cards leave Active and Idle for their own section; Core's counts
    // still include them, so those counts drop by the held cards shown.
    const held = listed.filter((item) => item.hold && item.section !== "completed");
    const sections: ButlerBoardGroup["sections"] = BOARD_SECTIONS.map((section) => {
      const sectionItems = section === "completed" ? [...done] : listed.filter((item) => item.section === section && !item.hold);
      sectionItems.sort((a, b) => (high(a) - high(b)) || (section === "active" ? rank(a) - rank(b) : 0));
      const heldHere = held.filter((item) => item.section === section).length;
      const count = coreCounts && counts ? Math.max(0, counts[section] - heldHere) : sectionItems.length;
      return { section, items: sectionItems, count };
    });
    if (held.length) sections.splice(1, 0, { section: "held", items: held.sort((a, b) => high(a) - high(b)), count: held.length });
    return { key, label, sections, total: sections.reduce((sum, entry) => sum + entry.count, 0) };
  };
  if (grouping === "attention") {
    const totals = projects.reduce((sum, project) => {
      for (const section of BOARD_SECTIONS) sum[section] += project.counts[section];
      return sum;
    }, emptyCounts());
    const group = build(ALL_PROJECTS, undefined, items, completed[ALL_PROJECTS] ?? [], totals);
    return group.total > 0 ? [group] : [];
  }
  const names = new Map<string, string>();
  for (const project of projects) names.set(project.id, project.name);
  for (const item of items) if (!names.has(item.project.id)) names.set(item.project.id, item.project.name);
  const counts = new Map(projects.map((project) => [project.id, project.counts]));
  const waiting = (group: ButlerBoardGroup) => group.sections
    .filter((entry) => entry.section === "active" || entry.section === "idle")
    .reduce((sum, entry) => sum + entry.items.filter((item) => item.state === "waiting").length, 0);
  return [...names.entries()]
    .map(([id, name]) => build(id, name || "Untitled project", items.filter((item) => item.project.id === id), completed[id] ?? [], counts.get(id)))
    .filter((group) => group.total > 0)
    .sort((a, b) => (waiting(b) - waiting(a)) || (b.sections[0].count - a.sections[0].count) || (a.label ?? "").localeCompare(b.label ?? ""));
}

/** What a card's status says, after its section: "Needs you", "Paused", "Cancelled"… */
export function boardStatusLabel(item: Pick<ButlerBoardItem, "section" | "state" | "goal" | "attention">): string {
  if (item.section === "active") return ({ waiting: "Needs you", working: "Working", failed: "Failed", idle: "Running" } as const)[item.state];
  if (item.section === "completed") return item.goal?.status === "cancelled" ? "Cancelled" : "Completed";
  if (item.attention?.kind === "proposal") return "Proposed";
  if (item.state === "waiting") return "Needs you";
  if (item.goal?.modelRefusal?.paused) return "Model refusal";
  return item.goal?.status === "blocked" ? "Blocked" : item.goal?.status === "draft" ? "Proposed" : "Paused";
}

/** Which sections are open, as this device remembers them: ``"<group>:<section>"`` → open. */
export type BoardSectionOpenState = Record<string, boolean>;

/** Completed starts collapsed; Active and Idle start open. */
export function boardSectionOpen(state: BoardSectionOpenState, groupKey: string, section: BoardViewSection): boolean {
  return state[`${groupKey}:${section}`] ?? section !== "completed";
}

/** Parse the remembered open sections; anything unreadable is forgotten. */
export function parseBoardSectionState(stored: string | null): BoardSectionOpenState {
  if (!stored) return {};
  try {
    const value = JSON.parse(stored) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) return {};
    return Object.fromEntries(Object.entries(value).filter((entry): entry is [string, boolean] => typeof entry[1] === "boolean"));
  } catch {
    return {}; // diagnostic-expected: a damaged preference falls back to the default sections
  }
}

/** Toggle one section, keeping at most ``limit`` remembered choices (the newest). */
export function toggleBoardSection(state: BoardSectionOpenState, groupKey: string, section: BoardViewSection, limit = 200): BoardSectionOpenState {
  const key = `${groupKey}:${section}`;
  const open = !boardSectionOpen(state, groupKey, section);
  const rest = Object.entries(state).filter(([entry]) => entry !== key);
  return Object.fromEntries([...rest.slice(Math.max(0, rest.length - limit + 1)), [key, open]]);
}

/** Compact elapsed time for a card: "45s", "12m", "3h", "2d". */
export function boardElapsed(since: string | undefined, now: number): string | undefined {
  if (!since) return undefined;
  const start = Date.parse(since);
  if (!Number.isFinite(start)) return undefined;
  const seconds = Math.max(0, Math.floor((now - start) / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86_400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86_400)}d`;
}

export interface ButlerThread {
  sessionId: string;
  title: string;
  project: { id: string; name: string };
  state: "working" | "waiting" | "idle";
  /** Butler's answer is the thread's newest message; false when its question was refused or went unanswered. */
  answered?: boolean;
  turnId?: string;
  updatedAt: string;
  createdAt?: string;
  /** A side chat: the thread it branches from, where, and how many messages it copied. */
  sideOf?: string;
  forkedFromSessionId?: string;
  forkedFromMessageId?: string;
  inheritedMessageCount?: number;
}

/** Butler mode threads in every project, for a poll: undefined on 304. */
export async function listButlerThreadsIfChanged(api: ApiClient, etag: string | undefined, signal?: AbortSignal): Promise<{ threads: ButlerThread[]; etag?: string } | undefined> {
  const answer = await api.requestIfChanged<{ items: Array<{ session_id: string; title: string; project: { id: string; name: string }; state: ButlerThread["state"]; answered?: boolean; turn_id?: string | null; updated_at: string; created_at?: string; side_of?: string | null; forked_from_session_id?: string | null; forked_from_message_id?: string | null; inherited_message_count?: number | null }> }>("butler/threads", etag, { signal });
  if (!answer) return undefined;
  return {
    threads: answer.value.items.map((item) => ({
      sessionId: item.session_id,
      title: item.title,
      project: item.project,
      state: item.state,
      answered: item.answered,
      turnId: item.turn_id ?? undefined,
      updatedAt: item.updated_at,
      createdAt: item.created_at,
      sideOf: item.side_of ?? undefined,
      forkedFromSessionId: item.forked_from_session_id ?? undefined,
      forkedFromMessageId: item.forked_from_message_id ?? undefined,
      inheritedMessageCount: item.inherited_message_count ?? undefined,
    })),
    etag: answer.etag,
  };
}

/** Start a chat Butler proposed: its draft goal starts with the revision Core last showed. */
export async function startProposedGoalChat(api: ApiClient, sessionId: string): Promise<void> {
  const goal = await api.getChatGoal(sessionId);
  await api.writeChatGoal(sessionId, { expectedRevision: goal.revision, action: "start" });
}

/** Cancel a chat Butler proposed: Core removes the draft chat and its goal. */
export async function cancelProposedGoalChat(api: ApiClient, sessionId: string, sessionRevision: number | undefined): Promise<void> {
  await deleteGoalChat(api, sessionId, sessionRevision);
}

/** Delete a whole goal chat (conversation, goal, transcript); Core refuses while a response or subagent runs. */
export async function deleteGoalChat(api: ApiClient, sessionId: string, sessionRevision: number | undefined): Promise<void> {
  await api.request<void>(`chat-sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
    headers: sessionRevision !== undefined ? { "If-Match": String(sessionRevision) } : undefined,
  });
}

export type BoardChatRemoval = "archive" | "delete";

type RemovableChat = Pick<ButlerBoardItem, "sessionId" | "sessionRevision" | "title" | "priority" | "updatedAt" | "goal">;

/** What Core holds now, when it is no longer the chat the operator chose to delete. */
async function changeSinceChosen(
  api: Pick<ApiClient, "getChatGoal" | "listChatMessages">, item: RemovableChat, session: ChatSessionSummary,
): Promise<Partial<ButlerBoardItem> | undefined> {
  const [goal, messages] = await Promise.all([api.getChatGoal(item.sessionId), api.listChatMessages(item.sessionId, undefined, { includeReplaced: true, limit: 1 })]);
  const newest = messages.at(-1);
  // The goal's revision moves with its objective, status and every step.
  if (session.title === item.title && session.priority === item.priority && goal.revision === item.goal?.revision
    && !(newest && Date.parse(newest.createdAt) > Date.parse(item.updatedAt))) return undefined;
  return {
    title: session.title, priority: session.priority, sessionRevision: session.revision, updatedAt: session.updatedAt,
    section: sectionOfGoalStatus(goal.status),
    goal: { ...item.goal, objective: goal.objective, status: goal.status, currentStep: goal.currentStep, planLength: goal.plan.length, activePlanIndex: goal.activePlanIndex, revision: goal.revision },
  };
}

/**
 * Archive or delete chosen board chats one Core action each; a chat Core
 * refuses keeps its reason. A chat whose revision moved since it was listed is
 * read again; one with other work or another goal by then is not deleted, and
 * ``current`` holds what the operator should review.
 */
export async function removeBoardChats(
  api: Pick<ApiClient, "request" | "setChatSessionArchived" | "getChatSession" | "getChatGoal" | "listChatMessages">,
  items: RemovableChat[],
  removal: BoardChatRemoval,
  onProgress?: (done: number) => void,
): Promise<{ removed: Set<string>; failed: Array<{ sessionId: string; error: string; current?: Partial<ButlerBoardItem> }> }> {
  const removed = new Set<string>();
  const failed: Array<{ sessionId: string; error: string; current?: Partial<ButlerBoardItem> }> = [];
  let done = 0;
  for (const item of items) {
    let current: Partial<ButlerBoardItem> | undefined;
    try {
      await withFreshSessionRevision<unknown>(api, item.sessionId, item.sessionRevision,
        (revision) => removal === "delete"
          ? deleteGoalChat(api as ApiClient, item.sessionId, revision)
          : api.setChatSessionArchived(item.sessionId, true, revision),
        async (session) => {
          if (removal !== "delete") return;
          current = await changeSinceChosen(api, item, session);
          if (current) throw new Error("The chat changed since you chose it. Review it, then delete it again.");
        });
      removed.add(item.sessionId);
    } catch (caught) { // diagnostic-expected: a refused archive or delete returns Core's reason to the board, which logs the batch's refusals
      failed.push({ sessionId: item.sessionId, error: caught instanceof Error ? caught.message : `Core could not ${removal} the chat.`, current });
    }
    onProgress?.(++done);
  }
  return { removed, failed };
}

/** A goal chat Butler proposed or started, from its tool receipt. */
export interface GoalChatProposal {
  kind: "goal_chat_proposal" | "goal_chat_started";
  sessionId: string;
  projectId: string;
  title: string;
  objective: string;
  completionCriteria: string[];
  runtime?: { backend?: string; profileId?: string; model?: string; reasoningEffort?: string };
  limits?: { timeBudgetSeconds?: number | null; tokenBudget?: number | null; stepBudget?: number | null; allowSubagents?: boolean; maxActiveSubagents?: number | null };
  tools: string[];
  reportsTo?: { sessionId: string; title: string; kind: "butler" | "chat" };
  startError?: string;
}

export function goalChatProposalFromReceipt(receipt: Record<string, unknown> | undefined | null): GoalChatProposal | undefined {
  const action = receipt?.client_action as Record<string, any> | undefined;
  if (!action || (action.kind !== "goal_chat_proposal" && action.kind !== "goal_chat_started") || typeof action.sessionId !== "string") return undefined;
  const criteria = action.completionCriteria;
  return {
    kind: action.kind,
    sessionId: action.sessionId,
    projectId: String(action.projectId ?? ""),
    title: String(action.title ?? "Goal chat"),
    objective: String(action.objective ?? ""),
    completionCriteria: Array.isArray(criteria) ? criteria.map(String) : criteria ? [String(criteria)] : [],
    runtime: action.runtime ?? undefined,
    limits: action.limits ?? undefined,
    tools: Array.isArray(action.tools) ? action.tools.map((tool: { name?: unknown; id?: unknown }) => String(tool?.name ?? tool?.id ?? "")).filter(Boolean) : [],
    reportsTo: action.reportsTo ?? undefined,
    startError: typeof receipt?.start_error === "string" ? receipt.start_error : undefined,
  };
}

/** An idle goal the operator can resume: paused or blocked. Proposed drafts start from their card instead. */
export function isResumableIdle(item: Pick<ButlerBoardItem, "section" | "goal" | "attention"> & { hold?: BoardChatHold }): boolean {
  return item.section === "idle" && !item.hold && item.attention?.kind !== "proposal" && (item.goal?.status === "paused" || item.goal?.status === "blocked");
}

/** A chat the operator can set aside with a chat hold: running or idle, not already held, not a proposal. */
export function isHoldable(item: Pick<ButlerBoardItem, "section" | "attention" | "hold">): boolean {
  return !item.hold && (item.section === "active" || item.section === "idle") && item.attention?.kind !== "proposal";
}

/** One project's chat holds placed together: release them together with Undo. */
export interface PlacedHold {
  projectId: string;
  batchId?: string;
  sessionIds: string[];
}

/**
 * Hold chosen chats now, one batch per project. No confirmation: Undo (or
 * Release) resumes exactly what each hold paused.
 */
export async function holdBoardChats(
  api: ApiClient,
  items: ReadonlyArray<Pick<ButlerBoardItem, "sessionId" | "project">>,
): Promise<{ placed: PlacedHold[]; failed: Array<{ projectId: string; error: string }> }> {
  const byProject = new Map<string, string[]>();
  for (const item of items) byProject.set(item.project.id, [...(byProject.get(item.project.id) ?? []), item.sessionId]);
  return placeHolds(api, [...byProject].map(([projectId, sessionIds]) => ({ projectId, sessionIds })));
}

/** Hold every chat with work running now, in each listed project. */
export function holdAllActive(api: ApiClient, projectIds: readonly string[]) {
  return placeHolds(api, projectIds.map((projectId) => ({ projectId, allActive: true })));
}

async function placeHolds(
  api: ApiClient,
  requests: Array<{ projectId: string; sessionIds?: string[]; allActive?: boolean }>,
): Promise<{ placed: PlacedHold[]; failed: Array<{ projectId: string; error: string }> }> {
  const placed: PlacedHold[] = [];
  const failed: Array<{ projectId: string; error: string }> = [];
  await Promise.all(requests.map(async (request) => {
    try {
      const result = await api.projectHolds.holdChats(request.projectId, { sessionIds: request.sessionIds, allActive: request.allActive });
      if (result.sessionIds.length) placed.push({ projectId: request.projectId, ...result });
    } catch (caught) { // diagnostic-expected: the board reports which projects Core refused
      failed.push({ projectId: request.projectId, error: caught instanceof Error && caught.message ? caught.message : "Core did not hold these chats." });
    }
  }));
  return { placed, failed };
}

/**
 * Release whole batches (Undo) or chosen chats; Core resumes what each hold
 * paused, and with ``resumePaused`` also each chat's already-paused goal.
 * Returns Core's outcome for every goal it touched.
 */
export async function releaseBoardHolds(
  api: ApiClient,
  releases: ReadonlyArray<{ projectId: string; batchId?: string; sessionIds?: string[]; resumePaused?: boolean }>,
): Promise<Array<{ goalId: string; outcome: string }>> {
  const answers = await Promise.all(releases.map((release) => api.projectHolds.releaseChats(release.projectId, release)));
  return answers.flatMap((answer) => answer?.restoredGoals ?? []);
}

/** The operator-facing summary of a release, from Core's per-goal outcomes. */
export function releaseSummary(count: number, outcomes: ReadonlyArray<{ outcome: string }>): { text: string; failed: boolean } {
  const chats = `Released ${count} ${count === 1 ? "chat" : "chats"}`;
  const resumed = outcomes.filter((item) => item.outcome === "resumed").length;
  const stayed = outcomes.filter((item) => item.outcome.startsWith("left paused"));
  const parts = [chats];
  if (resumed) parts.push(`${resumed} ${resumed === 1 ? "goal resumed" : "goals resumed"}`);
  if (stayed.length) parts.push(`${stayed.length} ${stayed.length === 1 ? "goal stayed" : "goals stayed"} paused: ${stayed[0].outcome.replace(/^left paused:\s*/, "")}`);
  return { text: `${parts.join("; ")}.`, failed: stayed.length > 0 };
}

/** Read all Active pages before changing selection. The board poll can omit cards. */
export async function listActiveGoals(api: ApiClient, options: Pick<ButlerBoardQuery, "q" | "stages">, signal?: AbortSignal): Promise<ButlerBoardItem[]> {
  const items = new Map<string, ButlerBoardItem>();
  let expectedCount: number | undefined;
  let offset = 0;
  while (true) {
    const answer = await getButlerBoardIfChanged(api, { ...options, section: "active", offset, limit: 200, order: "chat_id" }, undefined, signal);
    const page = answer?.board;
    if (!page || page.truncated) throw new Error("Core did not return the full active goal list.");
    expectedCount ??= page.counts.active;
    if (page.counts.active !== expectedCount) throw new Error("The active goal list changed while loading.");
    for (const item of page.items) items.set(item.sessionId, item);
    if (page.nextOffset === undefined) break;
    if (page.nextOffset <= offset || page.nextOffset >= expectedCount) throw new Error("Core returned an invalid active goal page.");
    offset = page.nextOffset;
  }
  if (items.size !== expectedCount) throw new Error("The active goal list changed while loading.");
  return [...items.values()].filter((item) => !item.hold);
}

/**
 * Every resumable idle goal chat Core lists, across projects or in one
 * (``projectId``), matching ``q``: not only the cards the poll returned.
 */
export async function listResumableIdle(api: ApiClient, options: { q?: string; projectId?: string; stages?: BoardStageFilter } = {}, signal?: AbortSignal): Promise<ButlerBoardItem[]> {
  const found: ButlerBoardItem[] = [];
  let offset: number | undefined = 0;
  // Core pages a section by recent activity; the guard stops a misbehaving cursor.
  for (let pages = 0; offset !== undefined && pages < 500; pages += 1) {
    const answer = await getButlerBoardIfChanged(api, { q: options.q, section: "idle", projectId: options.projectId, offset, limit: 200, stages: options.stages }, undefined, signal);
    if (!answer) break;
    // A goal a model refusal paused needs its own review, never a bulk resume.
    found.push(...answer.board.items.filter((item) => isResumableIdle(item) && !item.goal?.modelRefusal?.paused));
    offset = answer.board.nextOffset !== undefined && answer.board.nextOffset > offset ? answer.board.nextOffset : undefined;
  }
  const seen = new Set<string>();
  return found.filter((item) => !seen.has(item.sessionId) && seen.add(item.sessionId));
}

export interface ResumeOutcome {
  sessionId: string;
  /** Core's reason when it did not resume the goal. */
  error?: string;
}

/**
 * Resume goals through Core's per-goal action, a few at a time, so Core
 * applies its usual checks (holds, budgets, recovery) to each one. A goal
 * whose revision moved since the board read is re-read and tried once more.
 */
export async function resumeIdleGoals(
  api: ApiClient,
  items: ReadonlyArray<Pick<ButlerBoardItem, "sessionId" | "goal">>,
  onProgress?: (done: number, outcome: ResumeOutcome) => void,
  concurrency = 4,
): Promise<ResumeOutcome[]> {
  const outcomes: ResumeOutcome[] = [];
  let next = 0;
  const resumeOne = async (item: Pick<ButlerBoardItem, "sessionId" | "goal">): Promise<ResumeOutcome> => {
    let revision = item.goal?.revision;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        if (revision === undefined) revision = (await api.getChatGoal(item.sessionId)).revision;
        await api.writeChatGoal(item.sessionId, { expectedRevision: revision, action: "resume" });
        return { sessionId: item.sessionId };
      } catch (caught) { // diagnostic-expected: a refused resume returns Core's reason to the board, which logs the batch's refusals
        const status = (caught as { status?: unknown })?.status;
        if (attempt === 0 && status === 409 && /changed on another device/i.test(caught instanceof Error ? caught.message : "")) {
          revision = undefined;
          continue;
        }
        return { sessionId: item.sessionId, error: caught instanceof Error && caught.message ? caught.message : "Core did not resume the goal." };
      }
    }
    return { sessionId: item.sessionId, error: "The goal kept changing; open the chat to resume it." };
  };
  const worker = async () => {
    while (next < items.length) {
      const item = items[next];
      next += 1;
      const outcome = await resumeOne(item);
      outcomes.push(outcome);
      onProgress?.(outcomes.length, outcome);
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, worker));
  return outcomes;
}

/**
 * The board's stage filter: goal chats in any of these Work stage labels
 * (across projects, any case) or, with ``noStage``, without a stage. Empty
 * shows every goal chat. This device remembers it, like the grouping.
 */
export interface BoardStageFilter {
  labels: string[];
  noStage: boolean;
}

export const NO_STAGE_FILTER: BoardStageFilter = { labels: [], noStage: false };

export function stageFilterActive(filter: BoardStageFilter): boolean {
  return filter.labels.length > 0 || filter.noStage;
}

/** Parse the remembered filter; anything unreadable shows every stage. */
export function parseStageFilter(stored: string | null): BoardStageFilter {
  if (!stored) return NO_STAGE_FILTER;
  try {
    const value = JSON.parse(stored) as { labels?: unknown; noStage?: unknown };
    const labels = Array.isArray(value?.labels) ? value.labels.filter((label): label is string => typeof label === "string" && label.trim().length > 0).slice(0, 50) : [];
    return { labels: dedupeLabels(labels), noStage: value?.noStage === true };
  } catch {
    return NO_STAGE_FILTER; // diagnostic-expected: a damaged preference falls back to every stage
  }
}

function dedupeLabels(labels: readonly string[]): string[] {
  const seen = new Set<string>();
  return labels.map((label) => label.trim()).filter((label) => !seen.has(label.toLocaleLowerCase()) && seen.add(label.toLocaleLowerCase()));
}

/** Add or remove one stage label (any case); ``null`` toggles No stage. */
export function toggleStageFilter(filter: BoardStageFilter, label: string | null): BoardStageFilter {
  if (label === null) return { ...filter, noStage: !filter.noStage };
  const key = label.toLocaleLowerCase();
  const has = filter.labels.some((entry) => entry.toLocaleLowerCase() === key);
  return { ...filter, labels: has ? filter.labels.filter((entry) => entry.toLocaleLowerCase() !== key) : dedupeLabels([...filter.labels, label]) };
}

/** What the Stage control says: "All", "Recon", "No stage", "Recon + 2". */
export function stageFilterSummary(filter: BoardStageFilter): string {
  const names = [...filter.labels, ...(filter.noStage ? ["No stage"] : [])];
  if (!names.length) return "All";
  return names.length === 1 ? names[0] : `${names[0]} + ${names.length - 1}`;
}

export interface BoardStageOption {
  /** The stage label; ``null`` is No stage. */
  label: string | null;
  name: string;
  /** Searched goal chats in this stage, in every section. */
  count: number;
  selected: boolean;
}

/**
 * The filter's choices: Core's stages in stage order, then No stage. A
 * chosen stage Core no longer reports stays listed with 0, so the operator
 * can see and remove it.
 */
export function stageFilterOptions(board: Pick<ButlerBoard, "stages" | "noStage"> | undefined, filter: BoardStageFilter): BoardStageOption[] {
  const total = (counts: ButlerBoardCounts) => counts.active + counts.idle + counts.completed;
  const chosen = new Set(filter.labels.map((label) => label.toLocaleLowerCase()));
  const listed = (board?.stages ?? []).map((stage) => ({ label: stage.label, name: stage.label, count: total(stage.counts), selected: chosen.has(stage.label.toLocaleLowerCase()) }));
  const known = new Set(listed.map((option) => option.label.toLocaleLowerCase()));
  const missing = filter.labels.filter((label) => !known.has(label.toLocaleLowerCase())).map((label) => ({ label, name: label, count: 0, selected: true }));
  return [...listed, ...missing, { label: null, name: "No stage", count: board ? total(board.noStage) : 0, selected: filter.noStage }];
}
