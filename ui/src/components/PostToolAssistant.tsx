import { useEffect, useState } from "react";
import { ListTodo, NotebookPen, X } from "lucide-react";
import { Link } from "react-router-dom";
import { ApiError, type ApiClient } from "../api/client";
import { PROJECT_DATA_CHANGED_EVENT, type ProjectDataChange } from "../api/projectDataEvents";
import { isProjectRuntimeUnavailable, readWhenProjectReady } from "../api/projectRuntime";
import type { GeneratedDraft, HarnessProfile, ProviderHealth } from "../api/types";
import { DiagnosticErrorNotice, logCaughtDiagnostic } from "../diagnostics";
import { sha256Hex } from "../sha256";
import { projectSurface } from "../resourceRoutes";
import type { FencedRunCandidate } from "./AssistantMarkdown";

/**
 * The result itself cannot be read: it, or an artifact it recorded, is gone or altered.
 * Every other refusal is about the provider, harness or project, which can change.
 */
function isRefused(error: unknown, id: string): boolean {
  if (!(error instanceof ApiError)) return false;
  return error.code === "artifact_integrity"
    || (error.status === 404 && (error.message.includes(id) || error.message.includes("artifacts entity not found")));
}

export function usePostToolFollowUp(
  api: ApiClient | undefined,
  engagementId: string | undefined,
  providers: ProviderHealth[],
  harnesses: HarnessProfile[],
) {
  const [state, setState] = useState<{ projectId: string; results: GeneratedDraft[]; suggestions: boolean }>();
  const [settingsVersion, setSettingsVersion] = useState(0);
  useEffect(() => {
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<ProjectDataChange>).detail;
      if (detail?.projectId === engagementId && detail?.resource === "post-tool-settings") {
        setSettingsVersion((version) => version + 1);
      }
    };
    window.addEventListener(PROJECT_DATA_CHANGED_EVENT, changed);
    return () => window.removeEventListener(PROJECT_DATA_CHANGED_EVENT, changed);
  }, [engagementId]);

  useEffect(() => {
    if (!api || !engagementId) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    async function start(client: ApiClient, projectId: string) {
      const config = await readWhenProjectReady(client.projectRuntime, () => client.getPostToolAssistant(projectId), signal);
      if (signal.aborted) return;
      const harness = config.backendKind === "harness" ? harnesses.find((item) => item.id === config.harnessProfileId && item.enabled && !item.hold) : undefined;
      const provider = config.backendKind === "provider" ? providers.find((item) => item.id === config.providerId && item.enabled && !item.hold) : undefined;
      const backend = harness ?? provider;
      const remote = harness ? !harness.localOnly : provider ? !provider.local : false;
      const model = config.model;
      const enabled = (config.takeNotes || config.suggestNextSteps) && backend && model
        && (!remote || (backend.permitsSensitiveData !== false && config.cloudConfirmed));
      let checking = false;
      const refused = new Set<string>();
      // Results whose last attempt failed, oldest failure first: they are tried again after the others.
      const failed = new Set<string>();
      const refresh = async () => {
        if (checking || signal.aborted) return;
        checking = true;
        let attempted: string | undefined;
        try {
          const results = await client.listPostToolResults(projectId);
          if (signal.aborted) return;
          setState({ projectId, results, suggestions: config.suggestNextSteps });
          if (!enabled || !model) return;
          const [executions, missions] = await Promise.all([client.listExecutions(projectId, { limit: 30 }), client.listRuns(projectId)]);
          if (signal.aborted) return;
          const known = new Set(results.map((item) => item.executionId));
          const waiting = [
            ...executions.items
              .filter((item) => ["completed", "failed", "timed_out"].includes(item.status))
              .sort((a, b) => a.queuedAt.localeCompare(b.queuedAt))
              .map((item) => ({ id: item.id, mission: false })),
            ...missions.items
              .filter((item) => ["complete", "failed", "cancelled"].includes(item.status))
              .sort((a, b) => a.updatedAt.localeCompare(b.updatedAt))
              .map((item) => ({ id: item.id, mission: true })),
          ].filter((item) => !known.has(item.id) && !refused.has(item.id));
          const next = waiting.find((item) => !failed.has(item.id))
            ?? [...failed].map((id) => waiting.find((item) => item.id === id)).find(Boolean);
          if (!next) return;
          attempted = next.id;
          const providerId = config.providerId ?? "harness";
          if (next.mission) await client.generateMissionDraft(next.id, providerId, model, config.cloudConfirmed, config, true);
          else await client.generateExecutionDraft(next.id, providerId, model, config.cloudConfirmed, config, true);
          failed.delete(next.id);
        } catch (error) {
          if (attempted && !isProjectRuntimeUnavailable(error)) {
            failed.delete(attempted);
            (isRefused(error, attempted) ? refused : failed).add(attempted);
          }
          if (!signal.aborted && !isProjectRuntimeUnavailable(error)) {
            void logCaughtDiagnostic("interface.post_tool_assistant.analysis_failed", "Tool follow-up failed to refresh.", error, "post_tool_assistant");
          }
        } finally {
          checking = false;
        }
      };
      void refresh();
      if (enabled) timer = window.setInterval(() => void refresh(), 3000);
    }
    void start(api, engagementId).catch((error) => {
      if (!signal.aborted) void logCaughtDiagnostic("interface.post_tool_assistant.load_failed", "Tool follow-up settings could not be loaded.", error, "post_tool_assistant");
    });
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [api, engagementId, harnesses, providers, settingsVersion]);

  const current = state?.projectId === engagementId ? state : undefined;
  return {
    results: current?.results,
    suggestions: current?.suggestions ?? false,
    onDismiss: (draft: GeneratedDraft) => setState((previous) => previous?.projectId === draft.engagementId
      ? { ...previous, results: previous.results.map((item) => item.id === draft.id ? draft : item) }
      : previous),
  };
}

export type PostToolFollowUp = ReturnType<typeof usePostToolFollowUp>;

export function ToolResultFollowUp({ api, resultId, followUp, onReview }: {
  api: ApiClient;
  resultId: string;
  followUp: PostToolFollowUp;
  onReview: (candidate: FencedRunCandidate) => void;
}) {
  const [dismissed, setDismissed] = useState<string>();
  const [dismissing, setDismissing] = useState(false);
  const [error, setError] = useState<string>();
  const results = followUp.results?.filter((item) => item.executionId === resultId);
  const draft = followUp.suggestions ? results?.find((item) => item.content?.nextStep && !item.metadata.dismissed && item.id !== dismissed) : undefined;
  const step = draft?.content?.nextStep;
  const note = results?.find((item) => item.observationId);
  const dismiss = async (id: string) => {
    setDismissing(true);
    setError(undefined);
    try {
      const saved = await api.dismissPostToolSuggestion(id);
      setDismissed(id);
      followUp.onDismiss(saved);
    } catch (caught) {
      void logCaughtDiagnostic("interface.post_tool_assistant.dismiss_failed", "A tool suggestion could not be dismissed.", caught, "post_tool_assistant");
      setError("Could not dismiss the suggestion. Try again.");
    } finally {
      setDismissing(false);
    }
  };

  return <>
    {draft && step && <section className="tool-result-follow-up" aria-label="Suggested next step">
      <header>
        <span><ListTodo size={16} aria-hidden="true" /> Suggested next step</span>
        <button className="icon-button subtle" type="button" aria-label="Dismiss suggestion" title="Dismiss suggestion" disabled={dismissing} onClick={() => void dismiss(draft.id)}><X size={16} aria-hidden="true" /></button>
      </header>
      <strong>{step.title}</strong>
      <p>{step.rationale}</p>
      <pre>{step.command}</pre>
      {error && <DiagnosticErrorNotice error={error} fallback="The suggestion could not be dismissed." compact />}
      <footer><button className="button primary" type="button" disabled={!step.command.trim()} onClick={() => onReview({
        source: step.command,
        language: step.language,
        declaredLanguage: step.language,
        origin: { kind: "selection", sourceKind: "tool_follow_up", sourceId: draft.id, sourceLabel: step.title, sourceSha256: sha256Hex(step.command) },
      })}>Review command</button></footer>
    </section>}
    {note?.observationId && <Link className="tool-result-note button quiet" to={`${projectSurface(note.engagementId, "workbench")}?view=notes&note=${encodeURIComponent(note.observationId)}`}>
      <NotebookPen size={16} aria-hidden="true" /> Open saved project note
    </Link>}
  </>;
}
