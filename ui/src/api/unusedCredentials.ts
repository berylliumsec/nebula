import { logCaughtDiagnostic } from "../diagnostics";
import { ApiError, type ApiClient } from "./client";

/**
 * Whether Core answered that it did not save what it was sent. A lost reply, a
 * server failure or a request Core has not settled proves nothing.
 */
export function coreRefusedSave(error: unknown): boolean {
  const answer = error instanceof Error && error.cause instanceof ApiError ? error.cause : error;
  if (!(answer instanceof ApiError) || answer.status < 400 || answer.status >= 500 || [408, 429].includes(answer.status)) return false;
  const state = answer.details && typeof answer.details === "object" ? (answer.details as { state?: unknown }).state : undefined;
  return state !== "uncertain" && state !== "failed";
}

/** Remove secrets stored for a save that nothing refers to. Call it only when Core refused the save or never got it. */
export async function deleteUnusedCredentials(api: Pick<ApiClient, "deleteCredential">, references: (string | undefined)[]): Promise<void> {
  for (const reference of references) {
    if (!reference) continue;
    try {
      await api.deleteCredential(reference);
    } catch (error) {
      void logCaughtDiagnostic("interface.credentials.unused_cleanup_failed", "A credential left by a refused save could not be removed.", error, "credentials");
    }
  }
}
