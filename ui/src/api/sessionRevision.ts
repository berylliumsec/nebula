import { ApiError, type ApiClient } from "./client";
import type { ChatSessionSummary } from "./types";

/**
 * A running turn advances the conversation's revision (naming, usage), so the
 * listed copy goes stale while it works. The operator's change still stands:
 * read the conversation again and apply it once to that revision. ``review``
 * may throw when what was read should go back to the operator instead.
 */
export async function withFreshSessionRevision<Result>(
  api: Pick<ApiClient, "getChatSession">,
  sessionId: string,
  revision: number | undefined,
  write: (revision: number | undefined) => Promise<Result>,
  review?: (current: ChatSessionSummary) => Promise<void> | void,
): Promise<Result> {
  try {
    return await write(revision);
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 409) throw error;
    const current = await api.getChatSession(sessionId);
    // Core refused for another reason, such as a running response.
    if (current.revision === revision) throw error;
    await review?.(current);
    return await write(current.revision);
  }
}
