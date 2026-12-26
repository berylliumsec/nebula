import { act, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import type { GeneratedDraft, HarnessProfile, ProviderHealth } from "../api/types";
import { ToolResultFollowUp, usePostToolFollowUp } from "./PostToolAssistant";

vi.mock("../diagnostics", async (original) => ({ ...(await original<object>()), logCaughtDiagnostic: vi.fn() }));

it("associates follow-up with its source result and reviews the suggested source", async () => {
  const result: GeneratedDraft = {
    id: "draft-1", engagementId: "project-1", executionId: "execution-1", observationId: "note-1", status: "accepted",
    metadata: { automatic: true }, providerProfileId: "fixture", model: "fixture", promptVersion: "1", contextFingerprint: "fixture", revision: 1,
    content: { title: "Output", summary: "Summary", observations: [], potentialFindings: [], evidenceIds: [], nextStep: { title: "Check output", rationale: "Review the captured summary", command: "print('verified')", language: "python", networkPorts: [] } },
  };
  const updated = { ...result, metadata: { automatic: true, dismissed: true } };
  const api = { dismissPostToolSuggestion: vi.fn().mockResolvedValue(updated) } as unknown as ApiClient;
  const onReview = vi.fn();
  const onDismiss = vi.fn();
  const followUp = { suggestions: true, results: [result], onDismiss };

  const { rerender } = render(<MemoryRouter><ToolResultFollowUp key="other" api={api} resultId="execution-2" followUp={followUp} onReview={onReview} /></MemoryRouter>);
  expect(screen.queryByRole("region", { name: "Suggested next step" })).not.toBeInTheDocument();
  rerender(<MemoryRouter><ToolResultFollowUp key="source" api={api} resultId="execution-1" followUp={followUp} onReview={onReview} /></MemoryRouter>);
  const panel = screen.getByRole("region", { name: "Suggested next step" });
  expect(within(panel).getByText("print('verified')")).toBeVisible();
  expect(screen.getByRole("link", { name: "Open saved project note" })).toHaveAttribute("href", "/projects/project-1/workbench?view=notes&note=note-1");
  fireEvent.click(within(panel).getByRole("button", { name: "Review command" }));
  expect(onReview).toHaveBeenCalledWith(expect.objectContaining({
    source: "print('verified')",
    origin: expect.objectContaining({ kind: "selection", sourceId: "draft-1", sourceSha256: expect.stringMatching(/^[a-f0-9]{64}$/) }),
  }));
  fireEvent.click(within(panel).getByRole("button", { name: "Dismiss suggestion" }));
  await vi.waitFor(() => expect(onDismiss).toHaveBeenCalledWith(updated));
  expect(screen.queryByRole("region", { name: "Suggested next step" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open saved project note" })).toBeVisible();
});

async function followUpRequests(error: Error) {
  vi.useFakeTimers();
  try {
    const drafted = new Set<string>();
    const requested: string[] = [];
    const generate = async (id: string) => {
      requested.push(id);
      if (id === "bad") throw error;
      drafted.add(id);
      return {};
    };
    const api = {
      getPostToolAssistant: async () => ({ takeNotes: true, suggestNextSteps: true, backendKind: "provider", providerId: "local", model: "m", cloudConfirmed: false }),
      listPostToolResults: async () => [...drafted].map((executionId) => ({ id: `draft-${executionId}`, executionId })),
      listExecutions: async () => ({ items: [{ id: "good", status: "completed", queuedAt: "2" }, { id: "bad", status: "completed", queuedAt: "1" }] }),
      listRuns: async () => ({ items: [{ id: "mission", status: "complete", updatedAt: "3" }] }),
      generateExecutionDraft: generate,
      generateMissionDraft: generate,
    } as unknown as ApiClient;
    const providers = [{ id: "local", enabled: true, local: true }] as ProviderHealth[];
    const harnesses: HarnessProfile[] = [];
    const hook = renderHook(() => usePostToolFollowUp(api, "project-1", providers, harnesses));
    await act(async () => { await vi.advanceTimersByTimeAsync(16_000); });
    hook.unmount();
    return requested;
  } finally { vi.useRealTimers(); }
}

it("goes on to the next result when Core refuses one, and does not ask for that one again", async () => {
  const refusals = [
    new ApiError("execution source failed integrity verification", 409, undefined, { code: "artifact_integrity" }),
    new ApiError("operator_executions entity not found: bad", 404),
    new ApiError("artifacts entity not found: output-1", 404),
  ];
  for (const refusal of refusals) expect(await followUpRequests(refusal)).toEqual(["bad", "good", "mission"]);
});

it.each([
  ["provider_unavailable", 409], ["harness_unavailable", 409], ["privacy_denied", 409], ["provider_unavailable", 422],
  ["cloud_confirmation_required", 428], ["mission_not_terminal", 409], ["api.http_404", 404], [undefined, 409],
])("asks again after the others when the refusal is not about the result (%s, %s)", async (code, status) => {
  const error = new ApiError("providers entity not found: local", status, undefined, { code, retryable: false });
  expect(await followUpRequests(error)).toEqual(["bad", "good", "mission", "bad", "bad", "bad"]);
});

it("tries a result that failed in passing again after the others", async () => {
  expect(await followUpRequests(new ApiError("Provider is down", 502))).toEqual(["bad", "good", "mission", "bad", "bad", "bad"]);
});
