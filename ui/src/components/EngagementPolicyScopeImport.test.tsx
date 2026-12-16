import {fireEvent, render, screen, waitFor, within} from "@testing-library/react";
import {beforeEach, describe, expect, it, vi} from "vitest";
import {MemoryRouter} from "react-router-dom";
import {DialogProvider} from "./DialogSystem";
import {EngagementPolicySettings} from "./EngagementPolicySettings";

const fixture = vi.hoisted(() => ({api: {} as Record<string, ReturnType<typeof vi.fn>>}));
const provider = {id: "local", name: "Local structured", enabled: true, local: true, kind: "local", privacy: "local_only", permitsSensitiveData: true, models: ["model-1"], capabilities: ["strict structured output"]};
vi.mock("../state/WorkspaceContext", () => ({useWorkspace: () => ({api: fixture.api, coreState: "online", engagement: {id: "bounty"}, previewMode: false, providers: [provider], harnesses: []})}));
const scope = (revision: number, allowedDomains: string[]) => ({engagementId: "bounty", revision, allowedCidrs: [], allowedDomains, allowedUrls: [], allowedPorts: [443], prohibitedActions: [], localOnly: true, alwaysLoadedTools: [], maxConcurrency: 1, allowAllTargets: false, toolSuggestions: false, webSearch: false, webSearchDisclosesScope: false, grants: []});
const imported = {
  id: "import-1", engagementId: "bounty", filename: "brief.md", status: "ready", baseScopeRevision: 3, warnings: [], appliedCandidateIds: [], revision: 2,
  usage: {inputTokens: 1, outputTokens: 1, totalTokens: 2},
  candidates: [
    {id: "in", targetType: "domain", classification: "allowed", rawValue: "*.shop.example", normalizedValue: "*.shop.example", sourceLocation: "In scope", sourceExcerpt: "", warnings: ["covers excluded target admin.shop.example; applying this candidate also authorizes it"]},
    {id: "out", targetType: "domain", classification: "excluded", rawValue: "admin.shop.example", normalizedValue: "admin.shop.example", sourceLocation: "Out of scope", sourceExcerpt: "", warnings: []},
  ],
};
function view() { return <MemoryRouter><DialogProvider><EngagementPolicySettings /></DialogProvider></MemoryRouter>; }
beforeEach(() => {
  fixture.api = {
    getEngagementScope: vi.fn(async () => scope(3, ["old.example"])), getAutomationPolicy: vi.fn(async () => ({engagementId: "bounty", revision: 1, executionMode: "docker", approvalPolicy: "on_boundary", networkEnabled: false, maxTimeoutMs: 300000})),
    listVpnProfiles: vi.fn(async () => []), listScopeToolCandidates: vi.fn(async () => []), getTypeSafeIntegration: vi.fn(async () => ({available: false})), getWebSearchRuntime: vi.fn(async () => ({runtimeAvailable: false, engines: []})),
    createScopeImport: vi.fn(async () => imported),
    applyScopeImport: vi.fn(async () => ({scope: scope(4, ["old.example", "*.shop.example"]), scopeImport: {...imported, status: "applied"}})),
    discardScopeImport: vi.fn(),
  };
});

describe("Network scope document import", () => {
  it("imports a reviewed brief from Network scope and shows the saved allowlist", async () => {
    render(view());
    const domains = await screen.findByRole("textbox", {name: /^Allowed domains/});
    await waitFor(() => expect(domains).toHaveValue("old.example"));
    fireEvent.click(screen.getByRole("button", {name: "Import from document"}));
    const dialog = await screen.findByRole("dialog", {name: "Import scope targets"});
    fireEvent.change(within(dialog).getByLabelText("Choose scope document"), {target: {files: [new File(["scope"], "brief.md", {type: "text/markdown"})]}});
    fireEvent.click(within(dialog).getByRole("button", {name: "Analyze document"}));
    await within(dialog).findByRole("heading", {name: /Out of scope · 1 · warning only/});
    expect(within(dialog).getByText(/cannot block these/)).toBeVisible();
    expect(within(dialog).getByText(/applying this candidate also authorizes it/)).toBeVisible();
    // An excluded target is information only; it offers no checkbox to imply a choice.
    expect(within(dialog).queryByRole("checkbox", {name: /^admin\.shop\.example/})).not.toBeInTheDocument();
    expect(within(dialog).getByRole("checkbox", {name: /\*\.shop\.example/})).toBeChecked();
    fireEvent.click(within(dialog).getByRole("button", {name: "Apply 1 target"}));
    await waitFor(() => expect(fixture.api.applyScopeImport).toHaveBeenCalledWith("bounty", "import-1", ["in"], 3));
    await waitFor(() => expect(domains).toHaveValue("old.example\n*.shop.example"));
    expect(screen.queryByRole("dialog", {name: "Import scope targets"})).not.toBeInTheDocument();
  });

  it("asks before replacing unsaved scope edits with the imported result", async () => {
    render(view());
    const domains = await screen.findByRole("textbox", {name: /^Allowed domains/});
    await waitFor(() => expect(domains).toHaveValue("old.example"));
    fireEvent.change(domains, {target: {value: "old.example\ndraft.example"}});
    fireEvent.click(screen.getByRole("button", {name: "Import from document"}));
    const confirm = await screen.findByRole("dialog", {name: "Discard unsaved scope edits?"});
    fireEvent.click(within(confirm).getByRole("button", {name: "Cancel"}));
    await waitFor(() => expect(screen.queryByRole("dialog", {name: "Discard unsaved scope edits?"})).not.toBeInTheDocument());
    expect(domains).toHaveValue("old.example\ndraft.example");
    expect(screen.queryByRole("dialog", {name: "Import scope targets"})).not.toBeInTheDocument();
  });
});
