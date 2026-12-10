import type { ApiClient } from "./client";
import type { CyberAccessProgram, GoalModelsStage } from "./butlerGoalModels";

export interface ReviewerRuntime {
  backend: "provider" | "harness";
  profile_id: string;
  model: string;
  cyber_access_program?: CyberAccessProgram | null;
}

/** A Work stage label and the reviewers Core tries in order; empty follows Any stage. */
export interface ReviewerRow {
  stage: string;
  reviewers: ReviewerRuntime[];
}

export interface ReviewerSkip {
  reviewer?: ReviewerRuntime;
  reviewer_label?: string;
  code: string;
  detail?: string;
}

export interface ButlerReviewerModels {
  default: ReviewerRow | null;
  stages: ReviewerRow[];
  revision: number;
  saved_at: string | null;
  /** Where the next review's reviewers come from. */
  source: "settings" | "environment" | "none";
  environment: (ReviewerRuntime & { label: string }) | null;
  stage_catalog: GoalModelsStage[];
  recent: {
    last: {
      at: string;
      goal_id?: string | null;
      stage?: string | null;
      verdict?: string | null;
      reviewer?: ReviewerRuntime | null;
      reviewer_label?: string;
      skipped: ReviewerSkip[];
    } | null;
    stages: { stage: string; reviews: number; verdicts: Record<string, number>; unavailable: number; skipped: number }[];
  };
}

export function getButlerReviewerModels(api: ApiClient, signal?: AbortSignal): Promise<ButlerReviewerModels> {
  return api.request<ButlerReviewerModels>("butler/reviewer-models", { signal });
}

export function saveButlerReviewerModels(
  api: ApiClient,
  rows: { default: ReviewerRow | null; stages: ReviewerRow[] },
  expectedRevision: number,
): Promise<ButlerReviewerModels> {
  return api.request<ButlerReviewerModels>("butler/reviewer-models", {
    method: "PUT",
    body: JSON.stringify({ ...rows, expected_revision: expectedRevision }),
  });
}
