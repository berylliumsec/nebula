import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import type { HarnessProfile, ProviderHealth, WritingTransformResponse } from "../api/types";
import { AIWritingDialog } from "./AIWritingDialog";

const provider = {
  id: "provider-1",
  name: "Local writer",
  enabled: true,
  local: true,
  kind: "local",
  privacy: "local_only",
  permitsSensitiveData: false,
  models: ["model-1"],
  defaultModel: "model-1",
} as ProviderHealth;

const harness = {
  id: "harness-1",
  name: "Local Codex",
  kind: "codex_app_server",
  enabled: true,
  localOnly: true,
  permitsSensitiveData: false,
  models: ["codex-model"],
  defaultModel: "codex-model",
} as HarnessProfile;

const response: WritingTransformResponse = {
  content: "Generated report prose.",
  provenance: {
    providerProfileId: "provider-1",
    model: "model-1",
    promptVersion: "writing-transform/v1",
    sourceSha256: "a".repeat(64),
    instruction: "Make it concise.",
    generatedAt: "2026-07-15T12:00:00Z",
  },
  usage: { inputTokens: 10, outputTokens: 5, totalTokens: 15 },
};

describe("AIWritingDialog", () => {
  it("keeps the reviewed draft available when a Core save is not confirmed", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn().mockRejectedValueOnce(new Error("Report changed; reread it."))
      .mockResolvedValueOnce(undefined);
    render(<AIWritingDialog
      api={{transformWriting: vi.fn().mockResolvedValue(response)} as unknown as ApiClient}
      engagementId="engagement-1"
      providers={[provider]}
      purpose="report_section"
      title="Transform report note"
      description="Review the result before Core saves it."
      sourceLabel="TLS note"
      sourceText="Port 443 was open."
      initialInstruction="Make it concise."
      applyLabel="Save report section"
      onApply={onApply}
      onClose={vi.fn()}
    />);
    await user.click(screen.getByRole("button", {name: "Generate draft"}));
    expect(await screen.findByRole("textbox", {name: "AI writing draft"})).toHaveValue(response.content);
    await user.click(screen.getByRole("button", {name: "Save report section"}));
    expect(await screen.findByText("Report changed; reread it.")).toBeVisible();
    expect(screen.getByRole("textbox", {name: "AI writing draft"})).toHaveValue(response.content);
    await user.click(screen.getByRole("button", {name: "Save report section"}));
    await waitFor(() => expect(onApply).toHaveBeenCalledTimes(2));
  });

  it("generates an editable draft and applies only the reviewed text", async () => {
    const user = userEvent.setup();
    const transformWriting = vi.fn().mockResolvedValue(response);
    const onApply = vi.fn();
    render(<AIWritingDialog
      api={{ transformWriting } as unknown as ApiClient}
      engagementId="engagement-1"
      providers={[provider]}
      purpose="report_summary"
      title="Draft report"
      description="Draft from selected content."
      sourceLabel="Report context"
      sourceText="One validated medium finding."
      initialInstruction="Make it concise."
      onApply={onApply}
      onClose={vi.fn()}
    />);

    await user.click(screen.getByRole("button", { name: "Generate draft" }));
    await waitFor(() => expect(transformWriting).toHaveBeenCalledWith(expect.objectContaining({
      engagementId: "engagement-1",
      providerId: "provider-1",
      model: "model-1",
      purpose: "report_summary",
      sourceText: "One validated medium finding.",
    }), expect.any(AbortSignal)));
    const draft = await screen.findByRole("textbox", { name: "AI writing draft" });
    await user.clear(draft);
    await user.type(draft, "Reviewed and edited report prose.");
    await user.click(screen.getByRole("button", { name: "Apply draft" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({
      content: "Reviewed and edited report prose.",
      provenance: response.provenance,
    }));
  });

  it("uses a Codex harness when no model provider is configured", async () => {
    const user = userEvent.setup();
    const transformWriting = vi.fn().mockResolvedValue({
      ...response,
      provenance: {
        ...response.provenance,
        providerProfileId: harness.id,
        model: "codex-model",
      },
    });
    render(<AIWritingDialog
      api={{ transformWriting } as unknown as ApiClient}
      engagementId="engagement-1"
      providers={[]}
      harnesses={[harness]}
      purpose="note"
      title="Transform note"
      description="Transform with Codex."
      sourceLabel="Analyst note"
      sourceText="Port 443 was open."
      initialInstruction="Make it concise."
      onApply={vi.fn()}
      onClose={vi.fn()}
    />);

    expect(screen.getByRole("option", { name: /Local Codex · Codex/ })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Generate draft" }));

    await waitFor(() => expect(transformWriting).toHaveBeenCalledWith(
      expect.objectContaining({
        backendKind: "harness",
        providerId: undefined,
        harnessProfileId: "harness-1",
        model: "codex-model",
      }),
      expect.any(AbortSignal),
    ));
  });

  it("reconciles a refreshed harness model catalog before retrying", async () => {
    const user = userEvent.setup();
    const staleHarness = {
      ...harness,
      id: "grok-harness",
      name: "grok",
      models: ["grok-build"],
      defaultModel: "grok-build",
    } as HarnessProfile;
    const refreshedHarness = {
      ...staleHarness,
      models: ["grok-4.6"],
      defaultModel: "grok-4.6",
    } as HarnessProfile;
    const transformWriting = vi.fn()
      .mockRejectedValueOnce(new Error("model 'grok-build' is not supported by the harness"))
      .mockResolvedValueOnce({
        ...response,
        provenance: { ...response.provenance, providerProfileId: staleHarness.id, model: "grok-4.6" },
      });
    const props = {
      api: { transformWriting } as unknown as ApiClient,
      engagementId: "engagement-1",
      providers: [],
      purpose: "report_summary" as const,
      title: "Draft executive summary with AI",
      description: "Draft from selected content.",
      sourceLabel: "Report context",
      sourceText: "One validated medium finding.",
      initialInstruction: "Make it concise.",
      onApply: vi.fn(),
      onClose: vi.fn(),
    };
    const view = render(<AIWritingDialog {...props} harnesses={[staleHarness]} />);

    await user.click(screen.getByRole("button", { name: "Generate draft" }));
    expect(await screen.findByText("model 'grok-build' is not supported by the harness", { exact: false })).toBeVisible();

    view.rerender(<AIWritingDialog {...props} harnesses={[refreshedHarness]} />);
    await waitFor(() => expect(screen.getByRole("combobox", { name: "AI writing model" })).toHaveValue("grok-4.6"));
    expect(screen.queryByText("model 'grok-build' is not supported by the harness", { exact: false })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Generate draft" }));

    await waitFor(() => expect(transformWriting).toHaveBeenLastCalledWith(
      expect.objectContaining({
        backendKind: "harness",
        harnessProfileId: "grok-harness",
        model: "grok-4.6",
      }),
      expect.any(AbortSignal),
    ));
    expect(await screen.findByRole("textbox", { name: "AI writing draft" })).toHaveValue("Generated report prose.");
  });

  it("keeps an edited draft when its runtime goes on hold", async () => {
    const user = userEvent.setup();
    const api = { transformWriting: vi.fn().mockResolvedValue(response) } as unknown as ApiClient;
    const other = { ...provider, id: "provider-2", name: "Second writer" } as ProviderHealth;
    const dialog = (providers: ProviderHealth[]) => <AIWritingDialog api={api} engagementId="e" providers={providers} purpose="note" title="Draft" description="" sourceLabel="Note" sourceText="text" initialInstruction="Make it concise." onApply={vi.fn()} onClose={vi.fn()} />;
    const view = render(dialog([provider, other]));
    await user.click(screen.getByRole("button", { name: "Generate draft" }));
    await user.type(await screen.findByRole("textbox", { name: "AI writing draft" }), " My edit.");
    view.rerender(dialog([{ ...provider, enabled: false }, other]));
    expect(screen.getByRole("combobox", { name: "AI writing runtime" })).toHaveValue("provider:provider-2");
    expect(screen.getByRole("textbox", { name: "AI writing draft" })).toHaveValue("Generated report prose. My edit.");
  });
});
