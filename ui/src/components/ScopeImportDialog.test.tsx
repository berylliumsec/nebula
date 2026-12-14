import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import type {
  EngagementScopePolicy,
  HarnessProfile,
  ProviderHealth,
  ScopeImport,
} from "../api/types";
import { ScopeImportDialog } from "./ScopeImportDialog";

const scope: EngagementScopePolicy = {
  id: "scope:eng-1",
  engagementId: "eng-1",
  allowedCidrs: [],
  allowedDomains: [],
  allowedUrls: [],
  allowedPorts: [443],
  allowAllTargets: false,
  prohibitedActions: [],
  localOnly: true, toolSuggestions: false, webSearch: false, webSearchDisclosesScope: false, alwaysLoadedTools: [],
  maxConcurrency: 1,
  grants: [],
  revision: 4,
};

const provider: ProviderHealth = {
  id: "provider-1",
  revision: 1,
  name: "Local structured model",
  providerType: "vllm",
  kind: "local",
  local: true,
  state: "healthy",
  enabled: true,
  models: ["model-1"],
  modelAllowlist: ["model-1"],
  permitsSensitiveData: true,
  autoShareToolResults: false,
  residency: [],
  options: {},
  metadata: {},
  modelCount: 1,
  privacy: "local_only",
  capabilities: ["strict structured output"],
};

const imported: ScopeImport = {
  id: "import-1",
  engagementId: "eng-1",
  artifactId: "artifact-1",
  filename: "scope.csv",
  sourceType: "csv",
  sourceSha256: "a".repeat(64),
  baseScopeRevision: 4,
  status: "ready",
  candidates: [
    {
      id: "allowed",
      targetType: "cidr",
      classification: "allowed",
      rawValue: "192.0.2.7",
      normalizedValue: "192.0.2.7/32",
      sourceLocation: "row 2",
      sourceExcerpt: "In scope",
      warnings: [],
    },
    {
      id: "excluded",
      targetType: "domain",
      classification: "excluded",
      rawValue: "admin.example.test",
      normalizedValue: "admin.example.test",
      sourceLocation: "row 3",
      sourceExcerpt: "Excluded",
      warnings: [],
    },
  ],
  warnings: [],
  usage: { inputTokens: 10, outputTokens: 5, totalTokens: 15 },
  appliedCandidateIds: [],
  revision: 2,
};

describe("ScopeImportDialog", () => {
  it("requires per-entry review and applies only selectable allowed targets", async () => {
    const createScopeImport = vi.fn().mockResolvedValue(imported);
    const applyScopeImport = vi.fn().mockResolvedValue({
      scope: { ...scope, allowedCidrs: ["192.0.2.7/32"], revision: 5 },
      scopeImport: { ...imported, status: "applied" },
    });
    const onApplied = vi.fn();
    const onClose = vi.fn();
    render(
      <ScopeImportDialog
        api={
          {
            createScopeImport,
            applyScopeImport,
            discardScopeImport: vi.fn(),
          } as unknown as ApiClient
        }
        engagementId="eng-1"
        scope={scope}
        providers={[provider]}
        onApplied={onApplied}
        onClose={onClose}
      />,
    );

    fireEvent.change(screen.getByLabelText("Choose scope document"), {
      target: {
        files: [new File(["target"], "scope.csv", { type: "text/csv" })],
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Analyze document" }));

    await screen.findByText("192.0.2.7/32");
    expect(
      screen.getByRole("checkbox", { name: /192\.0\.2\.7\/32/ }),
    ).toBeChecked();
    // Excluded targets are warnings only: the allowlist cannot enforce them.
    expect(
      screen.queryByRole("checkbox", { name: /admin\.example\.test/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: /Out of scope · 1 · warning only/ }),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 target" }));

    await waitFor(() =>
      expect(applyScopeImport).toHaveBeenCalledWith(
        "eng-1",
        "import-1",
        ["allowed"],
        4,
      ),
    );
    expect(onApplied).toHaveBeenCalledWith(
      expect.objectContaining({ revision: 5 }),
      1,
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("uses a Codex harness when no strict-output provider is configured", async () => {
    const createScopeImport = vi.fn().mockResolvedValue(imported);
    const harness = {
      id: "harness-1",
      name: "Local Codex",
      kind: "codex_app_server",
      enabled: true,
      localOnly: true,
      permitsSensitiveData: false,
      autoShareToolResults: false,
      models: ["codex-model"],
      defaultModel: "codex-model",
    } as HarnessProfile;
    render(
      <ScopeImportDialog
        api={{ createScopeImport } as unknown as ApiClient}
        engagementId="eng-1"
        scope={scope}
        providers={[]}
        harnesses={[harness]}
        onApplied={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByRole("option", { name: /Local Codex · Codex/ })).toBeVisible();
    fireEvent.change(screen.getByLabelText("Choose scope document"), {
      target: {
        files: [new File(["target"], "scope.txt", { type: "text/plain" })],
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Analyze document" }));

    await waitFor(() => expect(createScopeImport).toHaveBeenCalledWith(
      expect.objectContaining({
        backendKind: "harness",
        providerId: undefined,
        harnessProfileId: "harness-1",
        model: "codex-model",
      }),
    ));
  });

  it("reloads a scope changed elsewhere and keeps the review for a second apply", async () => {
    const applyScopeImport = vi
      .fn()
      .mockRejectedValueOnce(new ApiError("revision conflict", 409))
      .mockResolvedValueOnce({
        scope: { ...scope, revision: 6 },
        scopeImport: { ...imported, status: "applied" },
      });
    const latest = { ...scope, allowedDomains: ["other.test"], revision: 5 };
    const getEngagementScope = vi.fn().mockResolvedValue(latest);
    const onScopeRefreshed = vi.fn();
    const api = {
      createScopeImport: vi.fn().mockResolvedValue(imported),
      applyScopeImport,
      getEngagementScope,
      discardScopeImport: vi.fn(),
    } as unknown as ApiClient;
    const props = {
      api,
      engagementId: "eng-1",
      providers: [provider],
      onApplied: vi.fn(),
      onScopeRefreshed,
      onClose: vi.fn(),
    };
    const { rerender } = render(<ScopeImportDialog {...props} scope={scope} />);
    fireEvent.change(screen.getByLabelText("Choose scope document"), {
      target: { files: [new File(["target"], "scope.csv", { type: "text/csv" })] },
    });
    fireEvent.click(screen.getByRole("button", { name: "Analyze document" }));
    fireEvent.click(await screen.findByRole("button", { name: "Apply 1 target" }));
    await screen.findByText(/changed elsewhere \(now revision 5\)/);
    expect(onScopeRefreshed).toHaveBeenCalledWith(latest);
    rerender(<ScopeImportDialog {...props} scope={latest} />);
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 target" }));
    await waitFor(() =>
      expect(applyScopeImport).toHaveBeenLastCalledWith("eng-1", "import-1", ["allowed"], 5),
    );
  });

  it("explains that a Local only project cannot send the brief to a cloud runtime", () => {
    render(
      <ScopeImportDialog
        api={{} as ApiClient}
        engagementId="eng-1"
        scope={scope}
        providers={[{ ...provider, local: false, kind: "commercial", privacy: "cloud" } as ProviderHealth]}
        onApplied={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText(/This project is Local only/)).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: /Allow this request/ })).not.toBeInTheDocument();
  });
});
