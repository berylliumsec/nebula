import type { ApiClient } from "./client";

/** A finished Butler check's result (Core's `ButlerRecoveryCase` terminal statuses). */
export type ButlerCheckInStatus = "needs_attention" | "uncertain" | "resolved" | "cancelled";
export const CHECK_IN_STATUSES: readonly ButlerCheckInStatus[] = ["needs_attention", "uncertain", "resolved", "cancelled"];
export const CHECK_IN_WINDOWS = [1, 7, 30] as const;
export type ButlerCheckInWindow = typeof CHECK_IN_WINDOWS[number];

export interface ButlerCheckIn {
  id: string;
  project: { id: string; name: string };
  /** A Nebula-wide check, or one about a single project. */
  scope: "nebula" | "project";
  signal: string;
  trigger: "immediate" | "periodic";
  status: ButlerCheckInStatus;
  /** What the check was about ("goal … blocked"). */
  title: string;
  /** The first line of Butler's reply, or Core's outcome. */
  result: string;
  /** Butler's full reply (Markdown), clipped by Core. */
  summary: string;
  outcome: string;
  finishedAt?: string;
  checkSessionId?: string;
  /** The chat the check was about, when it still exists. */
  sourceSession?: { id: string; title: string };
  goalCoverage?: ButlerGoalCoverage;
}

export interface ButlerGoalCoverage {
  projects?: Array<{ id: string; name: string }>;
  total: number;
  reviewed: number;
  heldExcluded: number;
  /** Goals left out because the operator prioritized other goals. */
  unprioritizedExcluded: number;
  missingGoalIds: string[];
  goals: Array<{
    goalId: string;
    projectId: string;
    projectName: string;
    sessionId: string;
    title: string;
    objective: string;
    status: string;
    revision: number;
    exempted: boolean;
    review?: {
      verdict: string;
      evidence: string;
      nextStep: string;
      observedStatus: string;
      observedRevision: number;
    };
  }>;
}

export type ButlerCheckInCounts = Record<"all" | ButlerCheckInStatus, number>;

export interface ButlerRunningCheck {
  id: string;
  projectId: string;
  status: "investigating" | "verifying";
  startedAt: string;
  checkSessionId?: string;
}

export interface ButlerCheckInPage {
  runningCheck?: ButlerRunningCheck;
  items: ButlerCheckIn[];
  counts: ButlerCheckInCounts;
  total: number;
  days: number;
}

export interface ButlerCheckInQuery {
  projectId?: string;
  statuses?: readonly ButlerCheckInStatus[];
  days?: ButlerCheckInWindow;
  offset?: number;
  limit?: number;
}

interface WireCheckIn {
  id: string;
  project: { id: string; name: string };
  scope: ButlerCheckIn["scope"];
  signal: string;
  trigger: ButlerCheckIn["trigger"];
  status: ButlerCheckInStatus;
  title: string;
  result: string;
  summary: string;
  outcome: string;
  finished_at?: string | null;
  check_session_id?: string | null;
  source_session?: { id: string; title: string } | null;
  goal_coverage?: {
    projects?: ButlerGoalCoverage["projects"];
    total: number;
    reviewed: number;
    held_excluded: number;
    unprioritized_excluded?: number;
    missing_goal_ids: string[];
    goals: Array<{
      goal_id: string;
      project_id: string;
      project_name: string;
      session_id: string;
      title: string;
      objective: string;
      status: string;
      revision: number;
      exempted: boolean;
      review?: {
        verdict: string;
        evidence: string;
        next_step: string;
        observed_status: string;
        observed_revision: number;
      } | null;
    }>;
  } | null;
}

export function checkInPath(query: ButlerCheckInQuery = {}): string {
  const params = new URLSearchParams();
  if (query.projectId) params.set("project_id", query.projectId);
  for (const status of query.statuses ?? []) params.append("status", status);
  params.set("days", String(query.days ?? 7));
  if (query.offset) params.set("offset", String(query.offset));
  params.set("limit", String(query.limit ?? 50));
  return `butler/check-ins?${params.toString()}`;
}

function mapCheckIn(item: WireCheckIn): ButlerCheckIn {
  return {
    id: item.id,
    project: item.project,
    scope: item.scope,
    signal: item.signal,
    trigger: item.trigger,
    status: item.status,
    title: item.title,
    result: item.result,
    summary: item.summary,
    outcome: item.outcome,
    finishedAt: item.finished_at ?? undefined,
    checkSessionId: item.check_session_id ?? undefined,
    sourceSession: item.source_session ?? undefined,
    goalCoverage: item.goal_coverage ? {
      projects: item.goal_coverage.projects,
      total: item.goal_coverage.total,
      reviewed: item.goal_coverage.reviewed,
      heldExcluded: item.goal_coverage.held_excluded,
      unprioritizedExcluded: item.goal_coverage.unprioritized_excluded ?? 0,
      missingGoalIds: item.goal_coverage.missing_goal_ids,
      goals: item.goal_coverage.goals.map((goal) => ({
        goalId: goal.goal_id,
        projectId: goal.project_id,
        projectName: goal.project_name,
        sessionId: goal.session_id,
        title: goal.title,
        objective: goal.objective,
        status: goal.status,
        revision: goal.revision,
        exempted: goal.exempted,
        review: goal.review ? {
          verdict: goal.review.verdict,
          evidence: goal.review.evidence,
          nextStep: goal.review.next_step,
          observedStatus: goal.review.observed_status,
          observedRevision: goal.review.observed_revision,
        } : undefined,
      })),
    } : undefined,
  };
}

interface WireRunningCheck {
  id: string;
  project_id: string;
  status: ButlerRunningCheck["status"];
  started_at: string;
  check_session_id?: string | null;
}

/** The live scheduled check and recent results; undefined on 304. */
export async function listButlerCheckInsIfChanged(api: ApiClient, query: ButlerCheckInQuery, etag: string | undefined, signal?: AbortSignal): Promise<{ page: ButlerCheckInPage; etag?: string } | undefined> {
  const answer = await api.requestIfChanged<{ running_check?: WireRunningCheck | null; items: WireCheckIn[]; counts: ButlerCheckInCounts; total: number; days: number }>(checkInPath(query), etag, { signal });
  if (!answer) return undefined;
  const { running_check: running, items, counts, total, days } = answer.value;
  return {
    page: {
      runningCheck: running ? {
        id: running.id,
        projectId: running.project_id,
        status: running.status,
        startedAt: running.started_at,
        checkSessionId: running.check_session_id ?? undefined,
      } : undefined,
      items: items.map(mapCheckIn), counts, total, days,
    },
    etag: answer.etag,
  };
}
