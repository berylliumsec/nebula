import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useLayoutEffect, useRef } from "react";
import { WorkspaceProvider, useWorkspace, useWorkspaceEvents, useWorkspaceMissions } from "./WorkspaceContext";
import { rememberProject, rememberedNavigation } from "./navigationContinuity";
import { PROJECT_RUNTIME_UNAVAILABLE, ProjectRuntimeRecovery } from "../api/projectRuntime";

const fixture = vi.hoisted(() => ({ methods: {} as Record<string, ReturnType<typeof vi.fn>>, streams: [] as Array<any>, onCommit: undefined as (() => void) | undefined, coreCommits: 0, errors: [] as string[] }));
vi.mock("../api/runtime", () => ({ resolveApiRuntime: async () => ({ state: "ready", baseUrl: "http://core/api/v1" }) }));
vi.mock("../api/client", () => ({ ApiClient: class {
  baseUrl = "http://core/api/v1";
  constructor() { Object.assign(this, fixture.methods); }
} }));
vi.mock("../api/events", () => ({ NebulaEventStream: class {
  options: any;
  constructor(options: any) { this.options = options; fixture.streams.push(this); }
  connect() { this.options.onStateChange("connecting"); }
  disconnect() { this.options.onStateChange("closed"); }
} }));
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn(), setCoreDiagnosticsHealth: vi.fn() }));

const run = (id = "run-1", completedTasks = 2) => ({ id, engagementId: "project", title: id, status: "running", completedTasks, totalTasks: 5, updatedAt: "2026-09-09T12:00:00Z" });
function Probe() {
  const value = useWorkspace();
  const events = useWorkspaceEvents();
  const missions = useWorkspaceMissions();
  useLayoutEffect(() => { fixture.onCommit?.(); });
  return <><output data-testid="state">{JSON.stringify({
    workspace: value.workspaceState, status: value.resourceStatus,
    library: value.libraryItems, harnesses: value.harnesses, assets: value.assets,
    run: missions.run, runs: missions.runs, events,
    approvals: value.approvals, evidence: value.evidence, findings: value.findings, engagement: value.engagement?.id,
    workspacePath: value.engagement?.workspacePath,
    projects: value.engagements.map((project) => project.id),
    observations: value.observations,
  })}</output>{(["library", "harnesses", "activity", "evidence"] as const).map((resource) =>
    <button key={resource} onClick={() => void value.retryResource(resource).catch(() => {})}>Retry {resource}</button>)}
  <button onClick={() => value.selectEngagement("project-b")}>Select project B</button>
  <button onClick={() => value.selectEngagement("project")}>Select project A</button>
  <button onClick={() => void value.createEngagement({name: "Created"}, {select: false})}>Create without selection</button>
  <button onClick={() => void value.refreshProjectLifecycle("project")}>Refresh project lifecycle</button>
  <button onClick={() => missions.selectMission("run-2")}>Select mission 2</button>
  <button onClick={value.reconnect}>Retry Core</button>
  <button onClick={() => void value.resolveApproval(value.approvals[0]?.id ?? "", { decision: "approve" }).catch((error: Error) => fixture.errors.push(error.message))}>Approve first</button></>;
}
const state = () => JSON.parse(screen.getByTestId("state").textContent!);
let workspace: ReturnType<typeof useWorkspace>;
let missions: ReturnType<typeof useWorkspaceMissions>;
function ValueProbe() {
  workspace = useWorkspace();
  missions = useWorkspaceMissions();
  return null;
}
function CoreOnlyProbe() {
  useWorkspace();
  useLayoutEffect(() => { fixture.coreCommits += 1; });
  return null;
}
function ImmediateHarnessRetry() {
  const value = useWorkspace();
  const started = useRef(false);
  useLayoutEffect(() => {
    if (started.current || value.workspaceState !== "ready") return;
    started.current = true;
    fixture.methods.listHarnesses.mockRejectedValueOnce(new Error("Catalog temporarily unavailable"));
    void value.refreshHarnesses().catch(() => {});
  }, [value.workspaceState, value.refreshHarnesses]);
  return null;
}
const mount = async () => {
  render(<WorkspaceProvider><Probe /><CoreOnlyProbe /></WorkspaceProvider>);
  await waitFor(() => expect(["ready", "degraded"]).toContain(state().workspace));
};

beforeEach(() => {
  fixture.onCommit = undefined;
  fixture.streams.length = 0;
  fixture.errors.length = 0;
  fixture.coreCommits = 0;
  vi.restoreAllMocks();
  localStorage.clear();
  window.history.replaceState({}, "", "/");
  rememberProject({key: "core:operator", persistent: true}, "project");
  fixture.methods = Object.fromEntries([
    "listApprovals", "listAssets", "listFindings", "listEvidence", "listObservations", "listKnowledgeSources", "listReports", "listLibraryItems", "listProviders",
  ].map((name) => [name, vi.fn().mockResolvedValue({ items: [] })]));
  Object.assign(fixture.methods, {
    getToken: vi.fn(), initializeContinuity: vi.fn().mockResolvedValue({key: "core:operator", persistent: true}), reconcilePendingRequests: vi.fn().mockResolvedValue([]),
    health: vi.fn().mockResolvedValue({ status: "ok" }),
    listEngagements: vi.fn().mockResolvedValue({ items: [{ id: "project", name: "Project", status: "active" }] }),
    listHarnesses: vi.fn().mockResolvedValue([]), listProviderCatalog: vi.fn().mockResolvedValue([]),
    listOperatorProfiles: vi.fn().mockResolvedValue([]),
    setupStatus: vi.fn().mockResolvedValue({ core: { status: "ready" }, terminal: { status: "ready" } }),
    listRuns: vi.fn().mockResolvedValue({ items: [run()] }),
  });
});

describe("workspace resource recovery", () => {
  it.each(["other-core:operator", "core:device:other"])("ignores another scope and legacy project preference for %s", async key => {
    localStorage.setItem("nebula.engagement", "project");
    fixture.methods.initializeContinuity.mockResolvedValue({key, persistent: true});
    fixture.methods.listEngagements.mockResolvedValue({items: [
      {id: "project-b", name: "Other project", status: "active"},
      {id: "project", name: "Remembered in another scope", status: "active"},
    ]});
    await mount();
    expect(state().engagement).toBe("project-b");
    expect(fixture.methods.listRuns).toHaveBeenCalledTimes(1);
    expect(fixture.methods.listRuns.mock.calls[0][0]).toBe("project-b");
  });

  it("publishes providers and harnesses while a slower catalog read is still pending", async () => {
    fixture.methods.setupStatus.mockReturnValue(new Promise(() => {}));
    fixture.methods.listHarnesses.mockResolvedValue([{ id: "codex", name: "codex" }]);
    render(<WorkspaceProvider><Probe /></WorkspaceProvider>);
    await waitFor(() => expect(state().harnesses).toEqual([{ id: "codex", name: "codex" }]));
    expect(state().status.harnesses.state).toBe("ready");
    expect(state().status.providers.state).toBe("empty");
    expect(state().workspace).not.toBe("ready");
  });

  it("gives a canonical project URL authority over scoped memory without duplicate loads", async () => {
    window.history.replaceState({}, "", "/projects/project-b/findings");
    fixture.methods.listEngagements.mockResolvedValue({items: [
      {id: "project", name: "Remembered", status: "active"},
      {id: "project-b", name: "Explicit", status: "active"},
    ]});
    await mount();
    expect(state().engagement).toBe("project-b");
    expect(fixture.methods.listRuns).toHaveBeenCalledTimes(1);
    expect(rememberedNavigation({key: "core:operator", persistent: true})?.projectId).toBe("project-b");
  });

  it("keeps scoped project memory when the project catalog cannot be read", async () => {
    fixture.methods.listEngagements.mockRejectedValue(new Error("Projects temporarily unavailable"));
    await mount();
    expect(state().engagement).toBeUndefined();
    expect(rememberedNavigation({key: "core:operator", persistent: true})?.projectId).toBe("project");
  });

  it("makes host-only recovery available without waiting for Core catalogs", async () => {
    fixture.methods.health.mockResolvedValue({status: "degraded", apiReady: false, recoveryPath: "/settings#memory-budget-settings"});
    await mount();
    expect(state().workspace).toBe("degraded");
    expect(fixture.methods.listEngagements).not.toHaveBeenCalled();
    expect(fixture.methods.listProviders).not.toHaveBeenCalled();
    expect(fixture.methods.listHarnesses).not.toHaveBeenCalled();
    expect(fixture.methods.setupStatus).not.toHaveBeenCalled();
    fixture.methods.health.mockResolvedValue({status: "ok", apiReady: true});
    fireEvent.click(screen.getByText("Retry Core"));
    await waitFor(() => expect(state().workspace).toBe("ready"));
    expect(fixture.methods.listEngagements).toHaveBeenCalledOnce();
  });

  it("refreshes the selected project folder from the exact Core record", async () => {
    fixture.methods.listEngagements.mockResolvedValue({items: [
      {id: "project", name: "Project", status: "active", workspacePath: "/srv/old"},
    ]});
    fixture.methods.getProjectLifecycle = vi.fn().mockResolvedValue({
      id: "project", name: "Project", status: "active", revision: 2, workspacePath: "/srv/new",
    });
    await mount();
    expect(state().workspacePath).toBe("/srv/old");
    fireEvent.click(screen.getByText("Refresh project lifecycle"));
    await waitFor(() => expect(state().workspacePath).toBe("/srv/new"));
    expect(fixture.methods.getProjectLifecycle).toHaveBeenCalledWith("project");
    expect(fixture.methods.listEngagements).toHaveBeenCalledTimes(1);
  });

  it("adds a created project without changing the selected project before navigation", async () => {
    fixture.methods.createEngagement = vi.fn().mockResolvedValue({id: "created", name: "Created", status: "draft"});
    await mount();
    expect(state().engagement).toBe("project");
    const resourceCalls = fixture.methods.listAssets.mock.calls.length;

    fireEvent.click(screen.getByText("Create without selection"));
    await waitFor(() => expect(state().projects).toContain("created"));
    expect(state().engagement).toBe("project");
    expect(state().workspace).toBe("ready");
    expect(rememberedNavigation({key: "core:operator", persistent: true})?.projectId).toBe("project");
    expect(fixture.methods.listAssets).toHaveBeenCalledTimes(resourceCalls);
  });

  it("makes the selected project ready while evidence is still loading", async () => {
    let finishEvidence!: (value: unknown) => void;
    fixture.methods.listEvidence.mockImplementationOnce(() => new Promise((resolve) => { finishEvidence = resolve; }));
    fixture.methods.listObservations.mockResolvedValue({ items: [{ id: "note-1", title: "Ready note" }] });

    render(<WorkspaceProvider><Probe /></WorkspaceProvider>);
    await waitFor(() => expect(state().engagement).toBe("project"));
    await waitFor(() => expect(state().status.notes.state).toBe("ready"));
    expect(state().observations).toEqual([{ id: "note-1", title: "Ready note" }]);
    expect(state().status.evidence.state).toBe("loading");
    expect(state().workspace).toBe("ready");
    expect(state().evidence).toEqual([]);
    expect(fixture.methods.listObservations).toHaveBeenCalledTimes(1);

    await act(async () => finishEvidence({ items: [{ id: "evidence-1" }] }));
    await waitFor(() => expect(state().evidence).toEqual([{ id: "evidence-1" }]));
    expect(state().status.evidence.state).toBe("ready");
  });

  it("shows an evidence failure after startup and restores the collection on retry", async () => {
    let failEvidence!: (error: Error) => void;
    fixture.methods.listEvidence.mockImplementationOnce(() => new Promise((_, reject) => { failEvidence = reject; }));

    render(<WorkspaceProvider><Probe /></WorkspaceProvider>);
    await waitFor(() => expect(state().workspace).toBe("ready"));
    expect(state().status.evidence.state).toBe("loading");

    await act(async () => failEvidence(new Error("Evidence listing stopped")));
    await waitFor(() => expect(state().status.evidence.state).toBe("failed"));
    expect(state().workspace).toBe("degraded");

    fixture.methods.listEvidence.mockResolvedValueOnce({ items: [{ id: "recovered-evidence" }] });
    fireEvent.click(screen.getByText("Retry evidence"));
    await waitFor(() => expect(state().evidence).toEqual([{ id: "recovered-evidence" }]));
    expect(state().status.evidence.state).toBe("ready");
    await waitFor(() => expect(state().workspace).toBe("ready"));
  });

  it("keeps a collection retry that finishes after a project switch out of the new project", async () => {
    fixture.methods.listEngagements.mockResolvedValue({ items: [
      { id: "project", name: "Linked project A", status: "active" },
      { id: "project-b", name: "Linked project B", status: "active" },
    ] });
    await mount();
    let finishStale!: (value: unknown) => void;
    fixture.methods.listEvidence.mockImplementationOnce(() => new Promise((resolve) => { finishStale = resolve; }));
    fireEvent.click(screen.getByText("Retry evidence"));
    await waitFor(() => expect(fixture.methods.listEvidence.mock.lastCall?.[0]).toBe("project"));

    fixture.methods.listEvidence.mockResolvedValueOnce({ items: [{ id: "evidence-b" }] });
    fireEvent.click(screen.getByText("Select project B"));
    await waitFor(() => expect(state().evidence).toEqual([{ id: "evidence-b" }]));
    await act(async () => finishStale({ items: [{ id: "evidence-a" }] }));
    expect(state().engagement).toBe("project-b");
    expect(state().evidence).toEqual([{ id: "evidence-b" }]);
    expect(state().status.evidence.state).toBe("ready");
  });

  describe("work that finishes after the operator selected another project", () => {
    const created = { id: "from-a", engagementId: "project", title: "From A", status: "draft", evidenceIds: [], revision: 2 };
    const open = async () => {
      fixture.methods.listEngagements.mockResolvedValue({ items: [
        { id: "project-c", name: "Project C", status: "active" },
        { id: "project", name: "Project A", status: "active" },
        { id: "project-b", name: "Project B", status: "active" },
      ] });
      fixture.methods.listRuns.mockImplementation(async (project: string) => ({ items: [{ ...run(`run-${project}`), engagementId: project }] }));
      fixture.methods.listEvidence.mockImplementation(async (project: string) => ({ items: [{ id: `evidence-${project}`, engagementId: project }], nextCursor: "200" }));
      render(<WorkspaceProvider><Probe /><ValueProbe /></WorkspaceProvider>);
      await waitFor(() => expect(state().evidence).toEqual([{ id: "evidence-project", engagementId: "project" }]));
    };
    const openB = async () => {
      act(() => workspace.selectEngagement("project-b"));
      await waitFor(() => expect(state().evidence).toEqual([{ id: "evidence-project-b", engagementId: "project-b" }]));
    };
    const shown = () => ({
      engagement: workspace.engagement?.id, assets: workspace.assets, findings: workspace.findings, evidence: workspace.evidence,
      observations: workspace.observations, sources: workspace.knowledgeSources, reports: workspace.reports,
      runs: missions.runs, run: missions.run, mission: new URLSearchParams(window.location.search).get("mission"),
    });

    it.each([
      ["addAsset", "createAsset"], ["createFinding", "createFinding"], ["uploadEvidence", "uploadEvidence"],
      ["createObservation", "createObservation"], ["createReport", "createReport"], ["ingestKnowledgeSource", "ingestKnowledgeSource"],
      ["ingestKnowledgeUrlSource", "ingestKnowledgeUrlSource"], ["startMission", "createMission"],
      ["retryMission", "retryMission"],
    ] as const)("returns the result of %s without adding it to the new project", async (action, method) => {
      let finish!: (value: unknown) => void;
      fixture.methods[method] = vi.fn(() => new Promise((resolve) => { finish = resolve; }));
      await open();
      const start = workspace[action] as (request: unknown) => Promise<unknown>;
      let pending!: Promise<unknown>;
      act(() => { pending = start(action === "retryMission" ? "run-project" : { engagementId: "project" }); });
      await openB();
      const before = shown();
      await act(async () => { finish(created); await pending; });
      await expect(pending).resolves.toBe(created);
      expect(shown()).toEqual(before);
    });

    it("does not show a stopped mission in a new project without missions", async () => {
      let finish!: (value: unknown) => void;
      fixture.methods.stopRun = vi.fn(() => new Promise((resolve) => { finish = resolve; }));
      await open();
      fixture.methods.listRuns.mockResolvedValue({ items: [] });
      let pending!: Promise<unknown>;
      act(() => { pending = workspace.stopMission("run-project"); });
      await openB();
      const stopped = { ...run("run-project"), engagementId: "project", status: "cancelled" };
      await act(async () => { finish(stopped); await pending; });
      await expect(pending).resolves.toBe(stopped);
      expect(missions.run).toBeUndefined();
    });

    it("adds a finished write to the project it belongs to, and still reports a failure after a switch", async () => {
      fixture.methods.ingestKnowledgeUrlSource = vi.fn().mockResolvedValue(created);
      await open();
      await act(async () => { await workspace.ingestKnowledgeUrlSource({ engagementId: "project" } as never); });
      expect(workspace.knowledgeSources).toEqual([created]);
      let fail!: (error: Error) => void;
      fixture.methods.ingestKnowledgeUrlSource.mockImplementation(() => new Promise((_resolve, reject) => { fail = reject; }));
      let pending!: Promise<unknown>;
      act(() => { pending = workspace.ingestKnowledgeUrlSource({ engagementId: "project" } as never).catch((error: Error) => error.message); });
      await openB();
      await act(async () => { fail(new Error("Page could not be read")); await pending; });
      await expect(pending).resolves.toBe("Page could not be read");
    });

    it("keeps older evidence out of the new project, which can load its own meanwhile", async () => {
      await open();
      let finish!: (value: unknown) => void;
      fixture.methods.listEvidence.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
      let older!: Promise<void>;
      act(() => { older = workspace.loadMoreEvidence!(); });
      await openB();
      fixture.methods.listEvidence.mockResolvedValueOnce({ items: [{ id: "older-b", engagementId: "project-b" }], nextCursor: "200" });
      await act(async () => { await Promise.race([workspace.loadMoreEvidence!(), new Promise((resolve) => setTimeout(resolve, 100))]); });
      expect(workspace.evidence.map((item) => item.id)).toEqual(["evidence-project-b", "older-b"]);
      await act(async () => { finish({ items: [{ id: "older-a", engagementId: "project" }], nextCursor: "400" }); await older; });
      expect(workspace.evidence.map((item) => item.id)).toEqual(["evidence-project-b", "older-b"]);
    });

    it("does not adopt the previous project's report", async () => {
      await open();
      const adopt = workspace.adoptConfirmedReport;
      await openB();
      act(() => adopt(created as never));
      expect(workspace.reports).toEqual([]);
    });

    it("stays on the new project when a rename or archive of the previous one finishes", async () => {
      let finish!: (value: unknown) => void;
      fixture.methods.renameEngagementAtRevision = vi.fn(() => new Promise((resolve) => { finish = resolve; }));
      fixture.methods.setEngagementArchived = vi.fn(() => new Promise((resolve) => { finish = resolve; }));
      await open();
      let pending!: Promise<unknown>;
      act(() => { pending = workspace.renameEngagementAtRevision("project", "Renamed", 1); });
      await openB();
      await act(async () => { finish({ id: "project", name: "Renamed", status: "active" }); await pending; });
      expect(workspace.engagement?.id).toBe("project-b");

      act(() => workspace.selectEngagement("project"));
      await waitFor(() => expect(state().evidence).toEqual([{ id: "evidence-project", engagementId: "project" }]));
      act(() => { pending = workspace.setEngagementArchived("project", true); });
      await openB();
      await act(async () => { finish(undefined); await pending; });
      await expect(pending).resolves.toBe("project-b");
      expect(workspace.engagement?.id).toBe("project-b");
    });
  });

  it("shows a selected project before its resources finish and does not reload global catalogs", async () => {
    fixture.methods.listEngagements.mockResolvedValue({ items: [
      { id: "project", name: "Project A", status: "active" },
      { id: "project-b", name: "Project B", status: "active" },
    ] });
    await mount();
    let finishAssets!: (value: unknown) => void;
    fixture.methods.listAssets.mockImplementationOnce(() => new Promise((resolve) => { finishAssets = resolve; }));

    fireEvent.click(screen.getByText("Select project B"));
    expect(state().engagement).toBe("project-b");
    expect(state().workspace).toBe("ready");
    expect(state().assets).toEqual([]);
    await waitFor(() => expect(fixture.methods.listAssets).toHaveBeenCalledTimes(2));
    expect(fixture.methods.health).toHaveBeenCalledTimes(1);
    expect(fixture.methods.listEngagements).toHaveBeenCalledTimes(1);
    expect(fixture.methods.listProviders).toHaveBeenCalledTimes(1);

    await act(async () => finishAssets({ items: [{ id: "asset-b" }] }));
    await waitFor(() => expect(state().assets).toEqual([{ id: "asset-b" }]));
    fireEvent.click(screen.getByText("Select project A"));
    expect(state().engagement).toBe("project");
    expect(state().assets).toEqual([]);
    await waitFor(() => expect(fixture.methods.listAssets).toHaveBeenCalledTimes(3));
    expect(fixture.methods.listEngagements).toHaveBeenCalledTimes(1);

    let finishStaleAssets!: (value: unknown) => void;
    fixture.methods.listAssets.mockImplementationOnce(() => new Promise((resolve) => { finishStaleAssets = resolve; }));
    fireEvent.click(screen.getByText("Select project B"));
    await waitFor(() => expect(fixture.methods.listAssets).toHaveBeenCalledTimes(4));
    fireEvent.click(screen.getByText("Select project A"));
    await act(async () => finishStaleAssets({ items: [{ id: "stale-b" }] }));
    expect(state().engagement).toBe("project");
    expect(state().assets).toEqual([]);
  });

  it("switches missions and their event streams without reloading the project", async () => {
    localStorage.setItem("nebula.mission", "run-1");
    fixture.methods.listRuns.mockResolvedValue({ items: [run("run-1"), run("run-2")] });
    fixture.methods.listAssets.mockResolvedValue({ items: [{ id: "asset-1" }] });
    await mount();
    await waitFor(() => expect(state().run?.id).toBe("run-1"));
    await waitFor(() => expect(fixture.streams.at(-1)?.options.cursor.runId).toBe("run-1"));
    const listCalls = fixture.methods.listRuns.mock.calls.length;
    const assetCalls = fixture.methods.listAssets.mock.calls.length;

    fireEvent.click(screen.getByText("Select mission 2"));
    await waitFor(() => expect(state().run?.id).toBe("run-2"));
    await waitFor(() => expect(fixture.streams.at(-1)?.options.cursor.runId).toBe("run-2"));
    expect(state().assets).toEqual([{ id: "asset-1" }]);
    expect(fixture.methods.listRuns).toHaveBeenCalledTimes(listCalls);
    expect(fixture.methods.listAssets).toHaveBeenCalledTimes(assetCalls);
    expect(fixture.methods.health).toHaveBeenCalledTimes(1);
    expect(fixture.methods.listEngagements).toHaveBeenCalledTimes(1);
  });

  it("does not let a queued catalog-health effect overwrite observed connection loss", async () => {
    await mount();
    fixture.methods.listLibraryItems.mockResolvedValue({items: [{id: "refreshed"}]});
    fixture.onCommit = () => {
      if (state().library[0]?.id !== "refreshed") return;
      fixture.onCommit = undefined;
      window.dispatchEvent(new Event("offline"));
    };
    fireEvent.click(screen.getByText("Retry library"));
    await waitFor(() => expect(state().library).toEqual([{id: "refreshed"}]));
    expect(state().workspace).toBe("failed");
    act(() => window.dispatchEvent(new Event("online")));
    await waitFor(() => expect(state().workspace).toBe("ready"));
  });

  it("reconnects after a browser network transition without discarding the selected workspace", async () => {
    window.history.replaceState({}, "", "/?mission=run-1");
    fixture.methods.listLibraryItems.mockResolvedValue({items: [{id: "retained"}]});
    await mount();
    act(() => window.dispatchEvent(new Event("offline")));
    await waitFor(() => expect(state().workspace).toBe("failed"));
    expect(state().library).toEqual([{id: "retained"}]);
    act(() => window.dispatchEvent(new Event("online")));
    await waitFor(() => expect(state().workspace).toBe("ready"));
    expect(state().run.id).toBe("run-1");
    expect(new URLSearchParams(location.search).get("mission")).toBe("run-1");
    expect(fixture.methods.health).toHaveBeenCalledTimes(3);
  });

  it("keeps health polling armed after an offline retry fails", async () => {
    let finishRuns!: (value: unknown) => void;
    fixture.methods.listRuns.mockImplementationOnce(() => new Promise((resolve) => { finishRuns = resolve; }));
    await mount();
    await waitFor(() => expect(fixture.methods.listRuns).toHaveBeenCalledTimes(1));
    act(() => window.dispatchEvent(new Event("offline")));
    await waitFor(() => expect(state().workspace).toBe("failed"));
    await act(async () => finishRuns({ items: [run()] }));
    expect(state().workspace).toBe("failed");
    fixture.methods.health.mockRejectedValueOnce(new Error("Core remains offline"));
    fireEvent.click(screen.getByText("Retry Core"));
    await waitFor(() => expect(state().workspace).toBe("failed"));
    act(() => window.dispatchEvent(new Event("online")));
    await waitFor(() => expect(state().workspace).toBe("ready"));
    expect(state().engagement).toBe("project");
    expect(fixture.methods.health).toHaveBeenCalledTimes(4);
  });

  it("retries the global Library even without a selected project", async () => {
    fixture.methods.listEngagements.mockResolvedValue({ items: [] });
    fixture.methods.listLibraryItems.mockRejectedValueOnce(new Error("temporary"));
    await mount();
    expect(state().status.library.state).toBe("failed");
    fixture.methods.listLibraryItems.mockResolvedValue({ items: [{ id: "library-item" }] });
    fireEvent.click(screen.getByText("Retry library"));
    await waitFor(() => expect(state().library).toEqual([{ id: "library-item" }]));
    expect(fixture.methods.listLibraryItems).toHaveBeenCalledTimes(2);
    expect(state().status.library.state).toBe("ready");
    expect(state().workspace).toBe("ready");
  });

  it("exposes a failed harness catalog and restores its choices on retry", async () => {
    fixture.methods.listHarnesses.mockRejectedValueOnce(new Error("catalog unavailable"));
    await mount();
    expect(state().workspace).toBe("degraded");
    expect(state().status.harnesses.state).toBe("failed");
    fixture.methods.listHarnesses.mockResolvedValue([{ id: "harness" }]);
    fireEvent.click(screen.getByText("Retry harnesses"));
    await waitFor(() => expect(state().harnesses).toEqual([{ id: "harness" }]));
    expect(state().status.harnesses.state).toBe("ready");
    expect(state().workspace).toBe("ready");
  });

  it("retains the last harness catalog after a refresh fails and replaces it on retry", async () => {
    const enabled = { id: "codex", enabled: true };
    fixture.methods.listHarnesses.mockResolvedValue([enabled]);
    await mount();
    fixture.methods.listHarnesses.mockRejectedValueOnce(new Error("Catalog temporarily unavailable"));

    fireEvent.click(screen.getByText("Retry harnesses"));
    await waitFor(() => expect(state().status.harnesses.state).toBe("failed"));
    expect(state().harnesses).toEqual([enabled]);
    expect(state().engagement).toBe("project");

    fixture.methods.listHarnesses.mockResolvedValueOnce([{ ...enabled, enabled: false }]);
    fireEvent.click(screen.getByText("Retry harnesses"));
    await waitFor(() => expect(state().status.harnesses.state).toBe("ready"));
    expect(state().harnesses).toEqual([{ ...enabled, enabled: false }]);
    expect(fixture.methods.listEngagements).toHaveBeenCalledTimes(1);
  });

  it("settles a harness failure when refresh starts in the ready commit", async () => {
    const enabled = { id: "codex", enabled: true };
    fixture.methods.listHarnesses.mockResolvedValue([enabled]);

    render(<WorkspaceProvider><Probe /><ImmediateHarnessRetry /></WorkspaceProvider>);
    await waitFor(() => expect(state().status.harnesses.state).toBe("failed"));
    expect(state().harnesses).toEqual([enabled]);
    expect(fixture.methods.listHarnesses).toHaveBeenCalledTimes(2);
  });

  it("keeps the newest harness catalog when overlapping refreshes finish out of order", async () => {
    await mount();
    let finishOlder!: (value: unknown) => void;
    fixture.methods.listHarnesses.mockImplementationOnce(() => new Promise(resolve => { finishOlder = resolve; }));
    fireEvent.click(screen.getByText("Retry harnesses"));
    fixture.methods.listHarnesses.mockResolvedValueOnce([{ id: "codex", enabled: false }]);
    fireEvent.click(screen.getByText("Retry harnesses"));
    await waitFor(() => expect(state().harnesses).toEqual([{ id: "codex", enabled: false }]));

    await act(async () => finishOlder([{ id: "codex", enabled: true }]));
    expect(state().harnesses).toEqual([{ id: "codex", enabled: false }]);
    expect(state().status.harnesses.state).toBe("ready");
  });

  it("restores mission history, URL selection, and the stream after activity fails", async () => {
    window.history.replaceState({}, "", "/?mission=run-1");
    fixture.methods.listRuns.mockRejectedValueOnce(new Error("unavailable"));
    await mount();
    expect(state().runs).toEqual([]);
    expect(fixture.streams).toHaveLength(0);
    fixture.methods.listRuns.mockResolvedValue({ items: [run(), run("run-2")] });
    fireEvent.click(screen.getByText("Retry activity"));
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    expect(state().runs).toHaveLength(2);
    expect(state().run.id).toBe("run-1");
    expect(fixture.streams[0].options.cursor.runId).toBe("run-1");
    expect(new URLSearchParams(location.search).get("mission")).toBe("run-1");
  });
});

describe("mission snapshot and replay integration", () => {
  const completion = { id: "event", runId: "run-1", kind: "task.completed", sequence: 3, occurredAt: "2026-09-09T11:00:00Z", payload: {} };
  it("keeps unrelated workspace consumers stable during event and mission updates", async () => {
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    const before = fixture.coreCommits;
    const stream = fixture.streams[0];
    act(() => stream.options.onEvent({ ...completion, kind: "tool.output" }));
    expect(state().events).toHaveLength(1);
    expect(fixture.coreCommits).toBe(before);
    fixture.methods.listRuns.mockResolvedValue({ items: [run("run-1", 3)] });
    await act(async () => stream.options.onReplayComplete());
    await waitFor(() => expect(state().run.completedTasks).toBe(3));
    expect(fixture.coreCommits).toBe(before);
  });

  it("keeps historical replay out of snapshot counters and refreshes on live progress", async () => {
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    const stream = fixture.streams.at(-1)!;
    act(() => stream.options.onEvent(completion));
    expect(state().run.completedTasks).toBe(2);
    expect(state().run.updatedAt).toBe("2026-09-09T12:00:00Z");
    await act(async () => stream.options.onReplayComplete());
    expect(state().run.completedTasks).toBe(2);
    fixture.methods.listRuns.mockResolvedValue({ items: [run("run-1", 3)] });
    await act(async () => stream.options.onEvent({ ...completion, sequence: 4, kind: "run.progress" }));
    expect(state().run.completedTasks).toBe(3);
    expect(state().runs[0].completedTasks).toBe(3);
    act(() => stream.options.onStateChange("reconnecting"));
    act(() => stream.options.onEvent(completion));
    expect(state().run.completedTasks).toBe(3);
    await act(async () => stream.options.onReplayComplete());
    expect(state().run.completedTasks).toBe(3);
  });

  it("drops an approval card when its run was cancelled", async () => {
    fixture.methods.listApprovals.mockResolvedValue({ items: [{ id: "approval-1" }] });
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    expect(state().approvals).toHaveLength(1);
    fixture.methods.listApprovals.mockResolvedValue({ items: [] });
    act(() => fixture.streams[0].options.onEvent({ ...completion, kind: "run.cancelled", payload: {} }));
    await waitFor(() => expect(state().approvals).toEqual([]));
  });

  it("drops an approval card when Core reports that it expired", async () => {
    fixture.methods.listApprovals.mockResolvedValue({ items: [{ id: "approval-1" }] });
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    expect(state().approvals).toHaveLength(1);
    fixture.methods.listApprovals.mockResolvedValue({ items: [] });
    act(() => fixture.streams[0].options.onEvent({ ...completion, kind: "approval.expired", payload: { approval_id: "approval-1", status: "expired" } }));
    await waitFor(() => expect(state().approvals).toEqual([]));
  });

  it("reads findings and evidence again after a tool ends, one read at a time", async () => {
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    const stream = fixture.streams.at(-1)!;
    const { listFindings, listEvidence } = fixture.methods;
    const calls = () => [listFindings.mock.calls.length, listEvidence.mock.calls.length];
    const before = calls();
    const send = (kind: string) => stream.options.onEvent({ ...completion, id: kind, kind });
    // A replay of many old events is one read, once it is complete.
    act(() => { for (let index = 0; index < 5; index += 1) send("tool.complete"); });
    expect(calls()).toEqual(before);
    await act(async () => stream.options.onReplayComplete());
    expect(calls()).toEqual(before.map((count) => count + 1));

    let finish!: (value: unknown) => void;
    listFindings.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    listFindings.mockResolvedValue({ items: [{ id: "finding-1" }] });
    listEvidence.mockResolvedValue({ items: [{ id: "evidence-1" }] });
    await act(async () => { send("tool.running"); send("tool.complete"); send("tool.failed"); send("tool.complete"); });
    expect(calls()).toEqual(before.map((count) => count + 2));
    await act(async () => finish({ items: [] }));
    await waitFor(() => expect(state().findings).toEqual([{ id: "finding-1" }]));
    expect(state().evidence).toEqual([{ id: "evidence-1" }]);
    expect(state().status).toMatchObject({ findings: { state: "ready" }, evidence: { state: "ready" } });
    expect(calls()).toEqual(before.map((count) => count + 3));
  });

  it("refetches when another event arrives during a snapshot request", async () => {
    await mount();
    await waitFor(() => expect(fixture.streams).toHaveLength(1));
    const stream = fixture.streams.at(-1)!;
    let finish!: (value: unknown) => void;
    fixture.methods.listRuns.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    act(() => stream.options.onReplayComplete());
    act(() => stream.options.onEvent({ ...completion, kind: "run.progress" }));
    fixture.methods.listRuns.mockResolvedValue({ items: [run("run-1", 4)] });
    await act(async () => finish({ items: [run("run-1", 3)] }));
    await waitFor(() => expect(state().run.completedTasks).toBe(4));
  });
});

describe("offline and stale-link safety", () => {
  it("keeps an approval card when the decision cannot reach Core", async () => {
    fixture.methods.listApprovals.mockResolvedValue({ items: [{ id: "approval-1", status: "pending", toolName: "nmap" }] });
    fixture.methods.decideApproval = vi.fn().mockResolvedValue({ id: "approval-1", status: "approved" });
    await mount();
    expect(state().approvals).toHaveLength(1);
    act(() => window.dispatchEvent(new Event("offline")));
    await waitFor(() => expect(state().workspace).toBe("failed"));

    fireEvent.click(screen.getByText("Approve first"));

    await waitFor(() => expect(fixture.errors).toEqual(["Nebula Core must be online to decide an approval."]));
    expect(state().approvals).toHaveLength(1);
    expect(fixture.methods.decideApproval).not.toHaveBeenCalled();
  });

  it("keeps the remembered project when a link names an archived project", async () => {
    window.history.replaceState({}, "", "/projects/archived/findings");
    fixture.methods.listEngagements.mockResolvedValue({ items: [
      { id: "project", name: "Project", status: "active" },
      { id: "archived", name: "Archived", status: "archived" },
    ] });
    await mount();
    expect(state().engagement).toBeUndefined();
    expect(rememberedNavigation({key: "core:operator", persistent: true})?.projectId).toBe("project");
  });

  it("starts without browser storage", async () => {
    const blocked = () => { throw new DOMException("Storage is blocked.", "SecurityError"); };
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(blocked);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(blocked);
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(blocked);
    await mount();
    expect(state().engagement).toBe("project");
  });

  it("keeps project collections loading, not failed, while the project's worker is away, then loads them when it answers", async () => {
    // An idle project's worker has retired: Core answers project reads 503 until it is readmitted.
    let away = true;
    const recovery = new ProjectRuntimeRecovery(async () => ({ answered: !away }));
    const idle = (path: string) => {
      recovery.unavailable(path);
      return Object.assign(new Error("idle"), { status: 503, code: PROJECT_RUNTIME_UNAVAILABLE });
    };
    fixture.methods.projectRuntime = recovery as unknown as ReturnType<typeof vi.fn>;
    fixture.methods.listAssets = vi.fn(async () => {
      if (away) throw idle("assets");
      recovery.answered("assets");
      return { items: [{ id: "asset", engagementId: "project" }] };
    });
    fixture.methods.listRuns = vi.fn(async () => {
      if (away) throw idle("runs");
      return { items: [run()] };
    });
    await mount();
    await waitFor(() => expect(state().status.assets.state).toBe("loading"));
    expect(state().status.activity.state).toBe("loading");
    // Nothing failed: no "could not be loaded" banner and no limited-features state.
    expect(state().workspace).toBe("ready");
    away = false;
    await waitFor(() => expect(state().status.assets.state).toBe("ready"), { timeout: 5000 });
    await waitFor(() => expect(state().status.activity.state).toBe("ready"));
    expect(state().assets).toHaveLength(1);
    expect(state().runs).toHaveLength(1);
  });

  it("reads the profile a provider check moved on, instead of giving its revision to older settings", async () => {
    const provider = { id: "provider", revision: 3, name: "Cached", providerType: "openrouter", state: "unchecked", enabled: true, models: [], modelAllowlist: [], options: {}, metadata: {} };
    fixture.methods.listProviders.mockResolvedValue({ items: [provider] });
    fixture.methods.refreshProviderHealth = vi.fn().mockResolvedValue({ providerId: "provider", healthy: true, models: ["a"], unlistedModels: [], providerRevision: 5 });
    fixture.methods.getProvider = vi.fn().mockResolvedValue({ ...provider, revision: 5, name: "Changed elsewhere", metadata: { model_catalog_revision: "new" } });
    render(<WorkspaceProvider><Probe /><ValueProbe /></WorkspaceProvider>);
    await waitFor(() => expect(workspace.providers).toHaveLength(1));
    await act(() => workspace.refreshProvider("provider"));
    expect(workspace.providers[0]).toMatchObject({ revision: 5, name: "Changed elsewhere", state: "healthy", models: ["a"], metadata: { model_catalog_revision: "new" } });
    fixture.methods.refreshProviderHealth.mockResolvedValue({ providerId: "provider", healthy: true, models: ["a"], unlistedModels: [], providerRevision: 6 });
    fixture.methods.getProvider.mockRejectedValue(new Error("Core is busy"));
    await act(() => workspace.refreshProvider("provider"));
    expect(workspace.providers[0]).toMatchObject({ revision: 5, state: "healthy" });
  });
});
