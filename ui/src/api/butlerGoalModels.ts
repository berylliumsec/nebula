import type { ApiClient } from "./client";

export const BUTLER_GOAL_MODELS_CHANGED_EVENT = "nebula:butler-goal-models-changed";

export type CyberAccessProgram = "standard" | "daybreakBlue" | "daybreakRed";

export interface GoalModelRuntime {
  backend: "provider" | "harness";
  profile_id: string;
  model: string;
  effort?: string | null;
  cyber_access_program?: CyberAccessProgram | null;
}

/** A model a stage lists; its own subagents, when set, replace the stage's bulk and deep tiers. */
export interface GoalModelChoice extends GoalModelRuntime {
  subagents?: GoalModelRuntime | null;
}

/**
 * A Work stage label and its runtimes; an unset main follows Any stage.
 * `alternatives` are further models the stage allows: a goal on `main` or any
 * of them stays there, so Butler can move goals between them by quota.
 */
export interface GoalModelRow {
  stage: string;
  main?: GoalModelChoice | null;
  alternatives?: GoalModelChoice[];
  /** The bulk subagent tier; unset runs subagents on the main runtime. */
  subagents?: GoalModelRuntime | null;
  /** The deep subagent tier for reasoning-heavy work; unset uses bulk. */
  deep_subagents?: GoalModelRuntime | null;
  fallback?: GoalModelRuntime | null;
  /** Work reaching this stage continues in a goal of its own; unset is off. */
  handoff?: GoalStageHandoff | null;
}

export interface GoalStageHandoff {
  /** What a fresh reviewer must confirm before the goal opens. */
  entry_check: string;
  completion_criteria?: string[];
}

export interface GoalModelsStage {
  label: string;
  projects: number;
  goals: number;
  /** Goals of this stage on each of its listed models. */
  on_models?: { label: string; goals: number }[];
}

export interface GoalModelsGoal {
  session_id: string;
  project_id: string;
  project_name: string;
  title: string;
  goal_status: string;
  stage: string | null;
  from: string;
  to: string;
  when: "locked" | "pinned" | "after_running_turn" | "next_check_in" | "next_turn";
  pinned: boolean;
  /** Pinned to its runtime: Butler's quota moves, routing and failover leave it alone. */
  locked?: boolean;
  /** Who pinned it: the operator in Goal models, or Butler when asked. */
  pinned_by?: "operator" | "butler" | null;
}

export interface ButlerGoalModels {
  default: GoalModelRow | null;
  stages: GoalModelRow[];
  revision: number;
  saved_at: string | null;
  applied_at: string | null;
  pending_apply: boolean;
  environment_policy: boolean;
  next_check_at: string | null;
  stage_catalog: GoalModelsStage[];
  goals: GoalModelsGoal[];
  counts: { goals: number; pinned: number; off_model: number };
  template: string;
  template_in_butler_md: boolean | null;
  preview: string;
  /** Tool calls without a report before Core signals a bulk subagent; 0 is off. */
  bulk_check_in_tool_calls: number;
}

export function getButlerGoalModels(api: ApiClient, signal?: AbortSignal): Promise<ButlerGoalModels> {
  return api.request<ButlerGoalModels>("butler/goal-models", { signal });
}

export function saveButlerGoalModels(
  api: ApiClient,
  rows: { default: GoalModelRow | null; stages: GoalModelRow[] },
  expectedRevision: number,
  bulkCheckInToolCalls?: number,
): Promise<ButlerGoalModels> {
  return api.request<ButlerGoalModels>("butler/goal-models", {
    method: "PUT",
    body: JSON.stringify({
      ...rows,
      ...(bulkCheckInToolCalls === undefined ? {} : { bulk_check_in_tool_calls: bulkCheckInToolCalls }),
      expected_revision: expectedRevision,
    }),
  });
}

/** Pin a goal to its current runtime (release) or hand it back to the setting (auto). */
export function routeGoalRuntime(api: ApiClient, sessionId: string, route: "release" | "auto", from = "Settings → Goal models"): Promise<unknown> {
  return api.request(`chat/sessions/${encodeURIComponent(sessionId)}/goal/runtime-route`, {
    method: "POST",
    body: JSON.stringify({
      route,
      reason: `${route === "release" ? "Pinned" : "Unpinned"} from ${from}`,
    }),
  });
}

