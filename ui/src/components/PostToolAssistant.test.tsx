import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { GeneratedDraft } from "../api/types";
import { ToolResultFollowUp } from "./PostToolAssistant";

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
