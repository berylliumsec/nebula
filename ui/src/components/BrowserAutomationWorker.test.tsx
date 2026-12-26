import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { BrowserAutomationWorker } from "./BrowserAutomationWorker";

const h = vi.hoisted(() => ({
  listeners: new Map<string, (event: { payload: unknown }) => void>(),
  native: {} as Record<string, ReturnType<typeof vi.fn>>,
  workspace: {} as Record<string, unknown>,
}));
vi.mock("@tauri-apps/api/event", () => ({ listen: async (name: string, handler: (event: { payload: unknown }) => void) => { h.listeners.set(name, handler); return () => undefined; } }));
vi.mock("../api/runtime", async (original) => ({ ...(await original<object>()), isTauriRuntime: () => true, desktopDeviceId: async () => "desktop-1" }));
vi.mock("../api/workbenchBrowser", async (original) => ({ ...(await original<object>()), workbenchBrowser: h.native }));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => h.workspace }));
vi.mock("../diagnostics", async (original) => ({ ...(await original<object>()), logCaughtDiagnostic: vi.fn(async () => undefined) }));

const page = "https://app.example.test/";
const scope = { id: "scope", revision: 3, allowAllTargets: false, bypassPermissions: false, allowedCidrs: [] as string[], allowedDomains: ["app.example.test"], allowedUrls: [], allowedPorts: [], notAfter: undefined as string | undefined };
type Job = Record<string, any>;
let core: { crawl?: Job; tab?: Job };
let api: Record<string, ReturnType<typeof vi.fn>>;
let answer: Record<string, unknown>;

/** Core as the worker sees it: revisions, states and counters move only when a save succeeds. */
beforeEach(() => {
  vi.useFakeTimers();
  h.listeners.clear();
  core = {};
  answer = { state: "complete", result: { status: 200, links: [] } };
  for (const name of ["stopProxy", "configureProxy", "applyProxyScope", "applyProxyRule", "clearProxyScope", "decideProxyIntercept", "executeAutomationCommand"]) h.native[name] = vi.fn(async () => undefined);
  h.native.proxyInstance = vi.fn(async () => "proxy-1");
  h.native.executeAction = vi.fn(async (_tab: string, _project: string, action: { actionId: string }) => {
    setTimeout(() => h.listeners.get("nebula-browser-action")!({ payload: { actionId: action.actionId, tabId: "tab", ...answer } }), 10);
  });
  const nextState: Record<string, string> = { start: "running", progress: "running", complete: "complete", fail: "failed" };
  api = {
    getSecurityBrowserAutomation: vi.fn(async () => ({ leases: [], commands: [], rules: [] })),
    getSecurityBrowserWorkspace: vi.fn(async (project: string) => ({ traffic: [], sessions: [{ id: `session-${project}`, deviceOwner: "desktop-1", activeTabId: "tab", proxyEnabled: false, captureMode: "metadata", tabs: [{ id: "tab", url: page }] }] })),
    getEngagementScope: vi.fn(async () => scope),
    getSecurityBrowserResearch: vi.fn(async () => ({ intercepts: [], crawlJobs: core.crawl ? [core.crawl] : [], repeaterTabs: core.tab ? [core.tab] : [] })),
    transitionSecurityBrowserCrawl: vi.fn(async (crawl: Job, action: string, _actor: string, progress: Job = {}) => {
      if (crawl.revision !== core.crawl!.revision) throw new ApiError("revision conflict", 409);
      const changes = Object.fromEntries(Object.entries(progress).filter(([, value]) => value !== undefined));
      core.crawl = { ...core.crawl, error: undefined, ...changes, state: nextState[action], revision: crawl.revision + 1 };
      return core.crawl;
    }),
    transitionSecurityBrowserRepeaterTab: vi.fn(async (tab: Job, action: string, _actor: string, error?: string) => {
      core.tab = { ...tab, state: nextState[action], error, revision: tab.revision + 1 };
      return core.tab;
    }),
    recordSecurityBrowserSiteNode: vi.fn(async () => ({})),
    recordSecurityBrowserRepeaterResult: vi.fn(async (tab: Job) => { core.tab = { ...tab, state: "ready", requestCount: tab.requestCount + 1 }; return {}; }),
    checkSecurityBrowserNavigation: vi.fn(async () => ({ allowed: true })),
  };
  Object.assign(h.workspace, { api, engagements: [{ id: "one" }], workspaceState: "ready" });
});
afterEach(() => vi.useRealTimers());

const polls = async (count: number) => { for (let index = 0; index < count; index += 1) await act(async () => { await vi.advanceTimersByTimeAsync(1_500); }); };
const crawlJob = (extra: Job = {}): Job => ({ id: "crawl", revision: 1, sessionId: "session-one", state: "running", frontier: [[`${page}a`, 0]], visitedUrls: [], requestsCompleted: 0, nodesDiscovered: 0, maxRequests: 10, maxDepth: 1, checkpoint: 0, ...extra });
const requested = () => h.native.executeAction.mock.calls.map((call) => call[2].arguments.url);

describe("bounded crawls", () => {
  it("counts a page Core refuses to save, says so, and goes on to the next URL", async () => {
    core.crawl = crawlJob({ frontier: [[`${page}a`, 0], [`${page}b`, 0]] });
    api.recordSecurityBrowserSiteNode.mockRejectedValueOnce(new ApiError("target is outside Project scope", 422));
    render(<BrowserAutomationWorker />);
    await polls(8);
    expect(requested()).toEqual([`${page}a`, `${page}b`]);
    expect(core.crawl).toMatchObject({ state: "complete", requestsCompleted: 2, nodesDiscovered: 1, error: `Core refused to save ${page}a: target is outside Project scope` });
  });

  it("retries only the save while Core is unavailable", async () => {
    core.crawl = crawlJob();
    api.recordSecurityBrowserSiteNode.mockRejectedValueOnce(new Error("network")).mockRejectedValueOnce(new Error("network"));
    render(<BrowserAutomationWorker />);
    await polls(8);
    expect(requested()).toEqual([`${page}a`]);
    expect(core.crawl).toMatchObject({ state: "complete", requestsCompleted: 1, nodesDiscovered: 1 });
  });

  it("does not repeat a request whose crawl was paused before its result was saved", async () => {
    core.crawl = crawlJob({ frontier: [[`${page}a`, 0], [`${page}b`, 0]] });
    render(<BrowserAutomationWorker />);
    await act(async () => { await vi.advanceTimersByTimeAsync(5); });
    core.crawl = { ...core.crawl, state: "paused", revision: 2 };
    await polls(3);
    core.crawl = { ...core.crawl, state: "running", revision: 3 };
    await polls(4);
    expect(requested()).toEqual([`${page}a`, `${page}b`]);
    expect(core.crawl).toMatchObject({ state: "complete", requestsCompleted: 2 });
  });

  it("counts a request that failed in the browser", async () => {
    core.crawl = crawlJob();
    answer = { state: "failed", detail: "NetworkError" };
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(core.crawl).toMatchObject({ state: "failed", requestsCompleted: 1, error: "NetworkError" });
  });

  it("skips queued URLs the current scope no longer allows without requesting them", async () => {
    core.crawl = crawlJob({ frontier: [["https://old.example.test/a", 0], [`${page}b`, 0], ["https://old.example.test/c", 0]] });
    render(<BrowserAutomationWorker />);
    await polls(6);
    expect(requested()).toEqual([`${page}b`]);
    expect(core.crawl).toMatchObject({ state: "complete", requestsCompleted: 1, error: "Skipped 2 URLs outside Project scope, including https://old.example.test/a" });
  });

  it("stops with its queue intact once the scope window has closed", async () => {
    core.crawl = crawlJob();
    api.getEngagementScope.mockResolvedValue({ ...scope, notAfter: "2020-01-01T00:00:00Z" });
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(requested()).toEqual([]);
    expect(core.crawl).toMatchObject({ state: "failed", frontier: [[`${page}a`, 0]], error: "Crawl stopped before its next request. The Project scope window is not currently active." });
  });

  it("asks Core about an address the interface cannot match, and skips it when refused", async () => {
    core.crawl = crawlJob({ frontier: [["http://[2001:db8::1]/", 0]] });
    api.getEngagementScope.mockResolvedValue({ ...scope, allowedCidrs: ["2001:db8:1::/48"] });
    api.checkSecurityBrowserNavigation.mockRejectedValue(new ApiError("outside scope", 403));
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(requested()).toEqual([]);
    expect(core.crawl).toMatchObject({ state: "complete", error: "Skipped 1 URL outside Project scope: http://[2001:db8::1]/" });
  });
});

describe("native proxy settings", () => {
  const rule = { id: "rule-1", sessionId: "session-one", match: {}, action: { type: "block" }, priority: 1, enabled: true };
  const leases: Job[] = [];
  beforeEach(() => {
    leases.length = 0;
    api.getSecurityBrowserAutomation.mockImplementation(async () => ({ leases: [...leases], commands: [], rules: [rule] }));
    api.getSecurityBrowserWorkspace.mockResolvedValue({ traffic: [], sessions: [{ id: "session-one", deviceOwner: "desktop-1", activeTabId: "tab", proxyEnabled: true, captureMode: "metadata", tabs: [{ id: "tab", url: page }] }] });
  });
  const applied = () => [h.native.configureProxy, h.native.applyProxyScope, h.native.applyProxyRule].map((call) => call.mock.calls.length);

  it("applies rules and scope again when the native proxy was replaced", async () => {
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(applied()).toEqual([1, 1, 1]);
    h.native.proxyInstance.mockResolvedValue(undefined);
    await polls(2);
    expect(applied()).toEqual([1, 1, 1]);
    h.native.proxyInstance.mockResolvedValue("proxy-2");
    await polls(2);
    expect(applied()).toEqual([2, 2, 2]);
  });

  it("applies them again after an ended lease stopped the proxy", async () => {
    leases.push({ id: "lease", sessionId: "session-one", status: "active" });
    render(<BrowserAutomationWorker />);
    await polls(2);
    leases[0] = { ...leases[0], status: "revoked" };
    await polls(1);
    expect(h.native.stopProxy).toHaveBeenCalledTimes(1);
    await polls(2);
    expect(applied()).toEqual([2, 2, 2]);
  });

  it("keeps what is applied while the desktop does not name its proxy", async () => {
    h.native.proxyInstance.mockRejectedValue(new Error("unknown command"));
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(applied()).toEqual([1, 1, 1]);
  });
});

describe("Repeater requests", () => {
  const post = (extra: Job = {}): Job => ({ id: "tab-1", revision: 1, sessionId: "session-one", state: "queued", requestCount: 0, method: "POST", url: `${page}pay`, headers: [], bodyTemplate: "", ...extra });

  it("keeps a response whose save failed and saves it later without sending again", async () => {
    core.tab = post();
    answer = { state: "complete", result: { status: 201 } };
    api.recordSecurityBrowserRepeaterResult.mockRejectedValueOnce(new Error("network"));
    render(<BrowserAutomationWorker />);
    await polls(5);
    expect(h.native.executeAction).toHaveBeenCalledTimes(1);
    expect(api.recordSecurityBrowserRepeaterResult).toHaveBeenCalledTimes(2);
    expect(core.tab).toMatchObject({ state: "ready", requestCount: 1 });
  });

  it("says the request was answered when Core refuses to save the response", async () => {
    core.tab = post();
    answer = { state: "complete", result: { status: 201 } };
    api.recordSecurityBrowserRepeaterResult.mockRejectedValue(new ApiError("invalid header", 422));
    render(<BrowserAutomationWorker />);
    await polls(4);
    expect(h.native.executeAction).toHaveBeenCalledTimes(1);
    expect(core.tab).toMatchObject({ state: "failed", error: "The request was sent and answered (HTTP 201), but Core refused to save the response. invalid header" });
  });

  it("runs in one project while another project cannot be read", async () => {
    h.workspace.engagements = [{ id: "broken" }, { id: "one" }];
    core.tab = post();
    const read = api.getSecurityBrowserResearch.getMockImplementation() as () => Promise<unknown>;
    api.getSecurityBrowserResearch.mockImplementation(async (project: string) => { if (project === "broken") throw new Error("503"); return read(); });
    render(<BrowserAutomationWorker />);
    await polls(3);
    expect(h.native.executeAction).toHaveBeenCalledTimes(1);
  });
});
