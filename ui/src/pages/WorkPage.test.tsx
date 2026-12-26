import { act, render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { WorkPage } from "./WorkPage";
import { startingProject } from "../test/projectRuntimeStarting";

const { workspace, saved, live } = vi.hoisted(() => {
  const project: { id: string; name: string; status: string; workEnabled: boolean; parentEngagementId?: string } = { id: "project-1", name: "Documentation portal", status: "active", workEnabled: true };
  const saved = {
    enabled: true,
    agents: [] as Array<{ session_id: string; engagement_id: string; title: string; state: "working" | "waiting"; turn_id: string }>,
    sessions: [{ id: "session-1", title: "Search implementation" }],
    sessionActivity: [{ sessionId: "session-1", state: "working" }],
    item: { id: "item-1", engagement_id: project.id, title: "Build the search page", description: "Add filters", status: "in_progress", priority: "normal", assignee_session_id: "session-1", source_kind: "chat", source_id: "session-1", created_at: "2026-01-01T12:00:00Z", updated_at: "2026-01-01T12:00:00Z", last_update_at: null, revision: 1 } as Record<string, unknown>,
    items: [] as Array<Record<string, unknown>>,
    updates: [] as Array<Record<string, unknown>>,
    // Hooks set by a test: a change another client makes just before this PATCH lands, and Core's 409 for a stale revision.
    beforePatch: undefined as undefined | ((item: Record<string, unknown>) => void),
    conflict: (() => new Error("conflict")) as () => Error,
    rollup: undefined as undefined | Record<string, unknown>,
  };
  const live = {
    onChange: undefined as undefined | ((kind: "work" | "projects") => void),
    onReady: undefined as undefined | (() => void),
  };
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.startsWith("work/items?") || /^engagements\/[^/]+\/work(\?|$)/.test(path) && !init?.method) {
      const query = new URLSearchParams(path.split("?")[1]);
      const offset = Number(query.get("offset") ?? 0);
      const limit = Number(query.get("limit") ?? 500);
      return saved.items.slice(offset, offset + limit);
    }
    if (path === "work/agents") return saved.agents;
    if (path.endsWith("/work/setting") && init?.method === "PATCH") { saved.enabled = !saved.enabled; return { work_enabled: saved.enabled }; }
    if (path.endsWith("/work") && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      const projectId = path.split("/")[1];
      // Like Core, a request ID keeps returning its first item, whatever its status.
      const existing = body.request_id && saved.items.find((candidate) => candidate.engagement_id === projectId && candidate.request_id === body.request_id);
      if (existing) return existing;
      const tracked = saved.items.filter((candidate) => String(candidate.id).startsWith("tracked-item")).length;
      const item = { ...saved.item, ...body, id: tracked ? `tracked-item-${tracked + 1}` : "tracked-item", engagement_id: projectId, last_update_at: null };
      saved.items = [item, ...saved.items];
      return item;
    }
    if (/\/work\/[^/]+$/.test(path)) {
      const item = saved.items.find((candidate) => candidate.id === path.split("/").at(-1));
      if (init?.method === "PATCH" && item) {
        saved.beforePatch?.(item);
        const { expected_revision: expected, ...changes } = JSON.parse(String(init.body));
        // Like Core: a stated revision must match; without one the write applies to the latest item.
        if (expected !== undefined && expected !== item.revision) throw saved.conflict();
        Object.assign(item, changes, { revision: Number(item.revision) + 1 });
      }
      return item;
    }
    if (path.endsWith("/work/item-1/updates") && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      // Like Core: a blocker saves Blocked, and a check-in without a status keeps the item's current one.
      const status = body.blocker ? "blocked" : body.status ?? saved.item.status;
      const update = { id: "update-1", engagement_id: project.id, item_id: "item-1", summary: body.summary, next_step: body.next_step, blocker: body.blocker, status, actor_kind: "operator", actor_id: "operator", source_session_id: null, source_turn_id: null, source_run_id: null, created_at: "2026-01-01T13:00:00Z" };
      saved.updates = [update]; saved.item.status = status; saved.item.last_update_at = update.created_at;
      return update;
    }
    if (path.endsWith("/work/item-1/updates")) return saved.updates;
    if (path.endsWith("/work-stage-rollup")) return saved.rollup ?? { engagement_id: project.id, stage: null, finished: false, open_items: 0, closed_items: 0, leads: [] };
    return [];
  });
  return {
    saved,
    live,
    workspace: { api: { request, listChatSessions: vi.fn(async () => ({ items: saved.sessions })), listChatSessionActivity: vi.fn(async () => saved.sessionActivity), watchWorkChanges: vi.fn((onChange: typeof live.onChange, onReady: typeof live.onReady, signal: AbortSignal) => {
      live.onChange = onChange; live.onReady = onReady;
      return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
    }) },
      coreState: "online", engagement: project, engagements: [project], retryResource: vi.fn(async () => undefined) },
  };
});

vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => workspace }));

function openItem() {
  return render(<MemoryRouter initialEntries={["/projects/project-1/work/item-1"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
}

describe("Work operator journey", () => {
  beforeEach(() => {
    saved.enabled = true; saved.agents = []; saved.updates = []; saved.item.status = "in_progress"; saved.item.last_update_at = null;
    saved.sessions = [{ id: "session-1", title: "Search implementation" }];
    saved.sessionActivity = [{ sessionId: "session-1", state: "working" }];
    saved.item.source_kind = "chat"; saved.item.source_id = "session-1"; saved.item.assignee_session_id = "session-1"; saved.item.description = "Add filters";
    live.onChange = undefined; live.onReady = undefined;
    saved.items = [saved.item]; workspace.engagements = [workspace.engagement];
    saved.item.revision = 1; saved.beforePatch = undefined;
    saved.conflict = () => new ApiError("work item changed; read its current revision", 409);
    vi.clearAllMocks();
  });

  it("shows the assigned active conversation, saves a check-in, and keeps the item selected", async () => {
    const user = userEvent.setup();
    openItem();
    expect(await screen.findByRole("heading", { name: "Build the search page" })).toBeVisible();
    expect(screen.getByText("Search implementation · Working")).toBeVisible();
    expect(screen.getByRole("link", { name: "Search implementation" })).toHaveAttribute("href", "/projects/project-1/workbench?view=chat&session=session-1");
    const form = screen.getByRole("heading", { name: "Post an update" }).closest("form")!;
    await user.type(within(form).getByRole("textbox", { name: "Progress" }), "Filters render in search results");
    await user.selectOptions(within(form).getByRole("combobox", { name: "Status" }), "review");
    await user.click(within(form).getByRole("button", { name: "Save update" }));
    expect(await screen.findByText("Filters render in search results")).toBeVisible();
    expect(screen.getByRole("heading", { name: "Build the search page" })).toBeVisible();
  });

  it("waits for a starting project's board instead of failing, then shows the saved item", async () => {
    const { projectRuntime, unavailable } = startingProject();
    const api = workspace.api as typeof workspace.api & { projectRuntime?: unknown };
    api.projectRuntime = projectRuntime;
    const original = api.request.getMockImplementation()!;
    api.request.mockImplementationOnce(async (path: string) => { throw unavailable(path); });
    try {
      openItem();
      await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith("engagements/project-1/work?offset=0&limit=500", expect.any(Object)));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(await screen.findByRole("heading", { name: "Build the search page" }, { timeout: 4_000 })).toBeVisible();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } finally {
      delete api.projectRuntime;
      api.request.mockImplementation(original);
    }
  });

  it("shows Create item in progress while a cold project's worker takes the write", async () => {
    const user = userEvent.setup();
    let finish!: () => void;
    const original = workspace.api.request.getMockImplementation()!;
    workspace.api.request.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/work") && init?.method === "POST") await new Promise<void>((resolve) => { finish = resolve; });
      return original(path, init);
    });
    try {
      openItem();
      await user.click(await screen.findByRole("button", { name: "New item" }));
      const dialog = screen.getByRole("dialog", { name: "New work item" });
      await user.type(within(dialog).getByRole("textbox", { name: "Title" }), "Cold start item");
      await user.click(within(dialog).getByRole("button", { name: "Create item" }));
      const create = within(dialog).getByRole("button", { name: "Create item" });
      // Busy, not a dead control: announced as in progress until Core answers.
      expect(create).toHaveAttribute("aria-busy", "true");
      expect(create.querySelector(".spin")).not.toBeNull();
      await act(async () => { finish(); });
      expect(await screen.findByRole("heading", { name: "Cold start item" })).toBeVisible();
    } finally {
      workspace.api.request.mockImplementation(original);
    }
  });

  it("shows that a check-in with a blocker is saved as Blocked and restores the chosen status without one", async () => {
    const user = userEvent.setup();
    openItem();
    const form = (await screen.findByRole("heading", { name: "Post an update" })).closest("form")!;
    const status = within(form).getByRole("combobox", { name: "Status" });
    await user.selectOptions(status, "review");
    await user.type(within(form).getByRole("textbox", { name: "Blocker" }), "Waiting for API keys");
    expect(status).toHaveValue("blocked");
    expect(status).toBeDisabled();
    expect(status).toHaveAccessibleDescription("A blocker saves this update as Blocked.");
    await user.clear(within(form).getByRole("textbox", { name: "Blocker" }));
    expect(status).toHaveValue("review");
    expect(status).toBeEnabled();
    expect(status).not.toHaveAccessibleDescription();
    await user.type(within(form).getByRole("textbox", { name: "Blocker" }), "Waiting for API keys");
    await user.type(within(form).getByRole("textbox", { name: "Progress" }), "Filters need the search API");
    await user.click(within(form).getByRole("button", { name: "Save update" }));
    expect(workspace.api.request).toHaveBeenCalledWith("engagements/project-1/work/item-1/updates", expect.objectContaining({ method: "POST", body: expect.stringContaining('"blocker":"Waiting for API keys","status":"blocked"') }));
    expect(await screen.findByText("Blocked: Waiting for API keys")).toBeVisible();
    expect(status).toHaveValue("blocked");
    expect(status).toBeEnabled();
  });

  it("keeps an unsent check-in with the item it was typed on", async () => {
    const user = userEvent.setup();
    saved.items = [saved.item, { ...saved.item, id: "item-2", title: "Write the guide", source_kind: "manual", source_id: null, assignee_session_id: null }];
    openItem();
    await screen.findByRole("heading", { name: "Build the search page" });
    const form = () => within(screen.getByRole("heading", { name: "Post an update" }).closest("form")!);
    await user.type(form().getByRole("textbox", { name: "Progress" }), "Search is broken");
    await user.type(form().getByRole("textbox", { name: "Next step" }), "Reindex");
    await user.type(form().getByRole("textbox", { name: "Blocker" }), "Waiting for access");
    await user.click(screen.getByRole("link", { name: /Write the guide/ }));
    await screen.findByRole("heading", { name: "Write the guide" });
    for (const name of ["Progress", "Next step", "Blocker"]) expect(form().getByRole("textbox", { name })).toHaveValue("");
    expect(form().getByRole("button", { name: "Save update" })).toBeDisabled();
    await user.click(screen.getAllByRole("link", { name: /Build the search page/ }).find((link) => link.classList.contains("work-card"))!);
    await screen.findByRole("heading", { name: "Build the search page" });
    expect(form().getByRole("textbox", { name: "Progress" })).toHaveValue("Search is broken");
    expect(form().getByRole("textbox", { name: "Blocker" })).toHaveValue("Waiting for access");
  });

  it.each([["item", "/projects/project-1/work/item-2"], ["project", "/projects/project-2/work/item-2"]])("shows the %s opened while a check-in was saving, not the one it was saved to", async (_kind, target) => {
    const user = userEvent.setup();
    const other = { ...saved.item, id: "item-2", engagement_id: target.split("/")[2], title: "Write the guide", source_kind: "manual", source_id: null, assignee_session_id: null };
    const sameProject = other.engagement_id === "project-1";
    const update = { id: "update-2", engagement_id: other.engagement_id, item_id: "item-2", summary: "Guide outline is ready", next_step: null, blocker: null, status: "in_progress", actor_kind: "operator", actor_id: "operator", source_session_id: null, source_engagement_id: null, source_turn_id: null, source_run_id: null, created_at: "2026-01-01T13:00:00Z" };
    const original = workspace.api.request.getMockImplementation()!;
    let finish!: () => void;
    const saving = new Promise<void>((resolve) => { finish = resolve; });
    if (sameProject) saved.items = [saved.item, other];
    else workspace.engagements = [workspace.engagement, { ...workspace.engagement, id: "project-2", name: "Guides" }];
    workspace.api.request.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/item-1/updates") && init?.method === "POST") { await saving; return original(path, init); }
      if (path.endsWith("/item-2/updates")) return [update];
      if (path.startsWith("engagements/project-2/work?")) return [other];
      return original(path, init);
    });
    try {
      render(<MemoryRouter initialEntries={["/projects/project-1/work/item-1"]}><Link to={target}>Open the other item</Link><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
      await screen.findByRole("heading", { name: "Build the search page" });
      await user.type(screen.getByRole("textbox", { name: "Progress" }), "Filters work");
      await user.click(screen.getByRole("button", { name: "Save update" }));
      await user.click(screen.getByRole("link", { name: "Open the other item" }));
      expect(await screen.findByText("Guide outline is ready")).toBeVisible();
      await user.type(screen.getByRole("textbox", { name: "Progress" }), "Next draft");
      await act(async () => { finish(); });
      await waitFor(() => expect(screen.getByRole("button", { name: "Save update" })).toBeEnabled());
      expect(screen.getByRole("heading", { name: "Write the guide" })).toBeVisible();
      expect(screen.getByText("Guide outline is ready")).toBeVisible();
      expect(screen.getByRole("textbox", { name: "Progress" })).toHaveValue("Next draft");
    } finally { workspace.api.request.mockImplementation(original); }
  });

  it("starts with agent tools on and keeps saved Work when they are disabled", async () => {
    const user = userEvent.setup();
    openItem();
    const agentTools = await screen.findByRole("button", { name: "Disable agent tools" });
    expect(agentTools).toHaveTextContent("Agent tools");
    expect(agentTools).toHaveAttribute("data-state", "on");
    await user.click(agentTools);
    expect(await screen.findByRole("button", { name: "Enable agent tools" })).toHaveAttribute("data-state", "off");
    expect(screen.getByRole("heading", { name: "Build the search page" })).toBeVisible();
  });

  it("shows active conversations even before an agent links a Work item", async () => {
    saved.agents = [
      { session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" },
      { session_id: "session-3", engagement_id: "project-1", title: "Approve documentation", state: "waiting", turn_id: "turn-3" },
    ];
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    expect(await screen.findByText("Review documentation")).toBeVisible();
    expect(screen.getByText(/No Work item linked/)).toBeVisible();
    expect(screen.getByRole("link", { name: "Open Review documentation" })).toHaveAttribute("href", "/projects/project-1/workbench?view=chat&session=session-2");
    expect(screen.getByRole("region", { name: "Needs attention" })).toHaveTextContent("Approve documentation");
    await userEvent.setup().click(screen.getByRole("button", { name: "1 Waiting" }));
    expect(screen.getByRole("region", { name: "Waiting details" })).toHaveTextContent("Documentation portal · Waiting for input");
    expect(workspace.api.request).toHaveBeenCalledWith("work/agents", expect.any(Object));
    expect(workspace.api.listChatSessionActivity).not.toHaveBeenCalled();
  });

  it("shows project ownership for every working conversation and opens status counts", async () => {
    const user = userEvent.setup();
    saved.sessions = [
      { id: "session-1", title: "Search implementation" },
      { id: "session-2", title: "Independent accessibility review" },
    ];
    saved.sessionActivity = [
      { sessionId: "session-1", state: "working" },
      { sessionId: "session-2", state: "working" },
    ];
    saved.items = [saved.item, { ...saved.item, id: "item-2", title: "Review blocked search results", status: "blocked", assignee_session_id: null }, { ...saved.item, id: "item-3", title: "Check accessibility", status: "review", assignee_session_id: null }];
    render(<MemoryRouter initialEntries={["/projects/project-1/work"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);

    const working = await screen.findByRole("region", { name: "Working now details" });
    expect(within(working).getByRole("link", { name: /Search implementation/ })).toHaveAttribute("href", "/projects/project-1/workbench?view=chat&session=session-1");
    expect(within(working).getByRole("link", { name: /Independent accessibility review/ })).toHaveAttribute("href", "/projects/project-1/workbench?view=chat&session=session-2");
    expect(within(working).getAllByText(/Documentation portal · Working/)).toHaveLength(2);
    expect(within(working).getByText(/No Work item linked/)).toBeVisible();
    expect(within(working).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/item-1");

    await user.click(screen.getByRole("button", { name: "1 In progress" }));
    expect(within(screen.getByRole("region", { name: "In progress details" })).getByRole("link", { name: /Build the search page/ })).toHaveAttribute("href", "/projects/project-1/work/item-1");
    await user.click(screen.getByRole("button", { name: "1 Blocked" }));
    const blocked = screen.getByRole("region", { name: "Blocked details" });
    expect(within(blocked).getByRole("link", { name: /Review blocked search results/ })).toHaveAttribute("href", "/projects/project-1/work/item-2");
    expect(within(blocked).getByText(/Documentation portal · Unassigned/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "1 In review" }));
    expect(within(screen.getByRole("region", { name: "In review details" })).getByRole("link", { name: /Check accessibility/ })).toHaveAttribute("href", "/projects/project-1/work/item-3");
  });

  it("creates a durable Work item for an untracked conversation in its project", async () => {
    const user = userEvent.setup();
    saved.agents = [{ session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" }];
    const view = render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("Review documentation");
    await user.click(screen.getByRole("button", { name: "Track work" }));
    const dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    expect(dialog).toHaveTextContent("Documentation portal · Review documentation");
    expect(within(dialog).getByRole("textbox", { name: "Title" })).toHaveValue("Review documentation");
    await user.click(within(dialog).getByRole("button", { name: "Create and link" }));
    expect(workspace.api.request).toHaveBeenCalledWith("engagements/project-1/work", expect.objectContaining({ method: "POST", body: expect.stringContaining('"assignee_session_id":"session-2"') }));
    await user.click(screen.getByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/tracked-item");
    view.unmount();
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/tracked-item");
  });

  it("tracks a conversation again after its tracked item is Done without duplicating the open item", async () => {
    const user = userEvent.setup();
    saved.agents = [{ session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" }];
    saved.items.push({ ...saved.item, id: "finished-item", title: "First review", status: "done", assignee_session_id: "session-2", source_id: "session-2", request_id: "track:session-2" });
    const first = render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("Review documentation");
    await user.click(screen.getByRole("button", { name: "Track work" }));
    let dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    await user.clear(within(dialog).getByRole("textbox", { name: "Title" }));
    await user.type(within(dialog).getByRole("textbox", { name: "Title" }), "Second review");
    await user.click(within(dialog).getByRole("button", { name: "Create and link" }));
    expect(workspace.api.request).toHaveBeenCalledWith("engagements/project-1/work", expect.objectContaining({ method: "POST", body: expect.stringContaining('"request_id":"track:session-2:after:finished-item"') }));
    await user.click(await screen.findByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/tracked-item");
    expect(saved.items.find((item) => item.id === "tracked-item")).toMatchObject({ title: "Second review", status: "in_progress", assignee_session_id: "session-2" });

    // Another client tracked the conversation while this page still showed it untracked: the same open item comes back.
    first.unmount();
    saved.items.find((item) => item.id === "tracked-item")!.status = "done";
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: "Track work" }));
    dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    saved.items.unshift({ ...saved.item, id: "other-client-item", title: "Third review", status: "in_progress", assignee_session_id: "session-2", source_id: "session-2", request_id: "track:session-2:after:tracked-item" });
    await user.click(within(dialog).getByRole("button", { name: "Create and link" }));
    await user.click(await screen.findByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/other-client-item");
    expect(saved.items.filter((item) => item.assignee_session_id === "session-2" && item.status !== "done").map((item) => item.id)).toEqual(["other-client-item"]);
  });

  it("links an existing open item and reports a stale assignment without replacing it", async () => {
    const user = userEvent.setup();
    saved.agents = [{ session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" }];
    saved.items.push({ ...saved.item, id: "available-item", title: "Finish documentation", status: "ready", assignee_session_id: null, source_kind: "manual", source_id: null });
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("Review documentation");
    await user.click(screen.getByRole("button", { name: "Track work" }));
    const dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Work item" }), "available-item");
    saved.items.find((item) => item.id === "available-item")!.assignee_session_id = "another-session";
    await user.click(within(dialog).getByRole("button", { name: "Link item" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("assigned to another conversation");
    expect(workspace.api.request).not.toHaveBeenCalledWith("engagements/project-1/work/available-item", expect.objectContaining({ method: "PATCH" }));
    saved.items.find((item) => item.id === "available-item")!.assignee_session_id = null;
    await user.click(within(dialog).getByRole("button", { name: "Link item" }));
    expect(workspace.api.request).toHaveBeenCalledWith("engagements/project-1/work/available-item", expect.objectContaining({ method: "PATCH", body: '{"assignee_session_id":"session-2","expected_revision":1}' }));
    expect(await screen.findByRole("button", { name: "1 Working now" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/available-item");
  });

  it("links an item only at the revision it read, so a concurrent claim is not overwritten", async () => {
    const user = userEvent.setup();
    saved.agents = [{ session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" }];
    saved.items.push({ ...saved.item, id: "available-item", title: "Finish documentation", status: "ready", assignee_session_id: null, source_kind: "manual", source_id: null, revision: 3 });
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("Review documentation");
    await user.click(screen.getByRole("button", { name: "Track work" }));
    const dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Work item" }), "available-item");
    // Another conversation claims the item after this page read it and before its write lands.
    saved.beforePatch = (item) => {
      saved.beforePatch = undefined;
      Object.assign(item, { assignee_session_id: "another-session", revision: Number(item.revision) + 1 });
    };
    await user.click(within(dialog).getByRole("button", { name: "Link item" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("This item was assigned to another conversation. Refresh Work and choose another item.");
    expect(saved.items.find((item) => item.id === "available-item")).toMatchObject({ assignee_session_id: "another-session", revision: 4 });

    // A change that leaves the item unassigned (an edit elsewhere) is read again and the link goes through at the new revision.
    Object.assign(saved.items.find((item) => item.id === "available-item")!, { assignee_session_id: null });
    saved.beforePatch = (item) => {
      saved.beforePatch = undefined;
      Object.assign(item, { title: "Finish the documentation", revision: Number(item.revision) + 1 });
    };
    await user.click(within(dialog).getByRole("button", { name: "Link item" }));
    await user.click(await screen.findByRole("button", { name: "1 Working now" }));
    expect(within(screen.getByRole("region", { name: "Working now details" })).getByRole("link", { name: "Work item" })).toHaveAttribute("href", "/projects/project-1/work/available-item");
    expect(saved.items.find((item) => item.id === "available-item")).toMatchObject({ assignee_session_id: "session-2", title: "Finish the documentation", revision: 6 });
  });

  it("does not link an item that was marked Done after the list loaded", async () => {
    const user = userEvent.setup();
    saved.agents = [{ session_id: "session-2", engagement_id: "project-1", title: "Review documentation", state: "working", turn_id: "turn-2" }];
    saved.items.push({ ...saved.item, id: "available-item", title: "Finish documentation", status: "ready", assignee_session_id: null, source_kind: "manual", source_id: null, revision: 3 });
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("Review documentation");
    await user.click(screen.getByRole("button", { name: "Track work" }));
    const dialog = screen.getByRole("dialog", { name: "Track conversation work" });
    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Work item" }), "available-item");
    // Another client finishes the item while the dialog is open.
    Object.assign(saved.items.find((item) => item.id === "available-item")!, { status: "done", revision: 4 });
    await user.click(within(dialog).getByRole("button", { name: "Link item" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("This item was marked Done. Choose another item.");
    expect(vi.mocked(workspace.api.request).mock.calls.some(([path, init]) => path.endsWith("/available-item") && init?.method === "PATCH")).toBe(false);
    expect(saved.items.find((item) => item.id === "available-item")).toMatchObject({ assignee_session_id: null, status: "done", revision: 4 });
  });

  it("keeps the status the operator picked when a live update changes the item, and leaves an untouched status to Core", async () => {
    const user = userEvent.setup();
    openItem();
    const form = (await screen.findByRole("heading", { name: "Post an update" })).closest("form")!;
    const status = within(form).getByRole("combobox", { name: "Status" });
    expect(status).toHaveValue("in_progress");
    // An agent moves the item to Review; an operator who has not touched Status sees it, and a check-in does not move it back.
    saved.item = { ...saved.item, status: "review", revision: 2 }; saved.items = [saved.item];
    await act(async () => live.onChange?.("work"));
    expect(status).toHaveValue("review");
    await user.type(within(form).getByRole("textbox", { name: "Progress" }), "Docs are drafted");
    await user.click(within(form).getByRole("button", { name: "Save update" }));
    expect(await screen.findByText("Docs are drafted")).toBeVisible();
    expect(JSON.parse(String(vi.mocked(workspace.api.request).mock.calls.find(([path, init]) => path.endsWith("/updates") && init?.method === "POST")![1]!.body))).not.toHaveProperty("status");
    expect(saved.item.status).toBe("review");

    // The operator picks Done; an agent then moves the item to Blocked while they are still writing.
    await user.selectOptions(status, "done");
    saved.item = { ...saved.item, status: "blocked", revision: 4 }; saved.items = [saved.item];
    await act(async () => live.onChange?.("work"));
    expect(status).toHaveValue("done");
    await user.type(within(form).getByRole("textbox", { name: "Progress" }), "Published");
    await user.click(within(form).getByRole("button", { name: "Save update" }));
    expect(await screen.findByText("Published")).toBeVisible();
    expect(saved.item.status).toBe("done");
    expect(status).toHaveValue("done");
  });

  it("waits for the operator to refresh instead of polling", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByText("No agents are working right now.");
    const loadedCalls = workspace.api.request.mock.calls.length;
    vi.useFakeTimers();
    try {
      await vi.advanceTimersByTimeAsync(60_000);
      expect(workspace.api.request).toHaveBeenCalledTimes(loadedCalls);
    } finally {
      vi.useRealTimers();
    }
    await user.click(screen.getByRole("button", { name: "Refresh Work" }));
    expect(workspace.api.request.mock.calls.length).toBeGreaterThan(loadedCalls);
  });

  it("shows a posted agent update when Core signals a change", async () => {
    openItem();
    expect(await screen.findByText("No check-ins yet.")).toBeVisible();
    saved.updates = [{ id: "external-update", engagement_id: "project-1", item_id: "item-1", summary: "External agent update", status: "review", actor_kind: "agent", actor_id: "session-1", source_session_id: "session-1", created_at: "2026-01-01T14:00:00Z" }];
    await act(async () => { live.onReady?.(); live.onChange?.("work"); });
    expect(await screen.findByText("External agent update")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open conversation" })).toHaveAttribute("href", "/projects/project-1/workbench?view=chat&session=session-1");
    expect(screen.getByRole("status")).toHaveTextContent("Live");
  });

  it("shows the newest imported status update above the original brief and earlier check-ins", async () => {
    const user = userEvent.setup();
    saved.item.source_kind = "import";
    saved.item.description = "Initial Recon result";
    saved.updates = [{
      id: "first-update", engagement_id: "project-1", item_id: "item-1",
      summary: "Triage 69 indexed", status: "in_progress", actor_kind: "agent",
      actor_id: "session-1", source_session_id: "session-1", created_at: "2026-01-01T13:00:00Z",
    }];
    const view = openItem();
    const current = await screen.findByRole("region", { name: "Current progress" });
    expect(within(current).getByText("Triage 69 indexed")).toBeVisible();
    expect(screen.getByText("Initial Recon result")).not.toBeVisible();

    saved.updates = [{
      id: "second-update", engagement_id: "project-1", item_id: "item-1",
      summary: "Triage 70 indexed", next_step: "Resolve target body", status: "in_progress",
      actor_kind: "agent", actor_id: "session-1", source_session_id: "session-1",
      created_at: "2026-01-01T14:00:00Z",
    }, ...saved.updates];
    await act(async () => { live.onChange?.("work"); });
    expect(within(current).getByText("Triage 70 indexed")).toBeVisible();
    expect(within(current).getByText("Next: Resolve target body")).toBeVisible();
    expect(within(view.container.querySelector(".work-timeline")!).getByText("Triage 69 indexed")).toBeVisible();
    expect(screen.getAllByText("Triage 70 indexed")).toHaveLength(1);
    await user.click(screen.getByText("Original brief"));
    expect(screen.getByText("Initial Recon result")).toBeVisible();
  });

  it("links a child project check-in to its parent conversation", async () => {
    saved.updates = [{
      id: "parent-update", engagement_id: "project-1", item_id: "item-1",
      summary: "Research checkpoint", status: "in_progress", actor_kind: "agent",
      actor_id: "parent-session", source_session_id: "parent-session",
      source_engagement_id: "parent-project", created_at: "2026-01-01T14:00:00Z",
    }];
    openItem();
    expect(await screen.findByText("Research checkpoint")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open conversation" })).toHaveAttribute(
      "href", "/projects/parent-project/workbench?view=chat&session=parent-session"
    );
  });

  it("pages Work items and lets the operator find a project in a large import", async () => {
    const user = userEvent.setup();
    saved.items = Array.from({ length: 501 }, (_, index) => ({ ...saved.item, id: `import-${index}`, title: `Imported item ${index}`, assignee_session_id: null }));
    workspace.engagements = [workspace.engagement, ...Array.from({ length: 100 }, (_, index) => ({
      id: `project-${index + 2}`, name: `Sample project ${index + 1}`, status: "active", workEnabled: false,
    }))];
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    expect(await screen.findByText("Showing 80 rows. Search to narrow the list.")).toBeVisible();
    expect(workspace.api.request).toHaveBeenCalledWith("work/items?offset=500&limit=500", expect.any(Object));
    expect(screen.queryByRole("link", { name: /Sample project 100/ })).not.toBeInTheDocument();
    await user.type(screen.getByRole("searchbox", { name: "Search projects" }), "Sample project 100");
    expect(screen.getByRole("link", { name: /Sample project 100/ })).toBeVisible();
  });

  it("shows a project's blocked item behind a full page of newer finished ones", async () => {
    saved.items = [
      ...Array.from({ length: 500 }, (_, index) => ({ ...saved.item, id: `done-${index}`, title: `Finished ${index}`, status: "done", assignee_session_id: null })),
      { ...saved.item, status: "blocked" },
    ];
    openItem();
    expect(await screen.findByRole("heading", { name: "Build the search page" })).toBeVisible();
  });

  it("marks a project with no active work as idle", async () => {
    saved.items = [];
    saved.agents = [];
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    const row = await screen.findByRole("link", { name: /Documentation portal/ });
    expect(row).toHaveTextContent("Idle");
    expect(row).toHaveTextContent("Agent tools on · No check-ins yet");
  });

  it("groups subprojects under their parent and finds them by name", async () => {
    const user = userEvent.setup();
    workspace.engagements = [workspace.engagement, { id: "child-1", name: "Review plan", status: "active", workEnabled: true, parentEngagementId: "project-1" }];
    saved.items = [saved.item, { ...saved.item, id: "child-item", engagement_id: "child-1", title: "Review the plan", status: "blocked", last_update_at: "2026-01-02T12:00:00Z" }];
    saved.agents = [{ session_id: "child-session", engagement_id: "child-1", title: "Plan review agent", state: "working", turn_id: "child-turn" }];
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    expect(await screen.findByText("1 subprojects · Agent tools on")).toBeVisible();
    const parent = screen.getByRole("link", { name: /Documentation portal/ });
    // Only non-zero counts are listed; an inactive project reads as idle.
    expect(parent).toHaveTextContent("1 working, 1 in progress, 1 blocked");
    expect(parent).not.toHaveTextContent(/waiting|review/);
    expect(screen.getByRole("link", { name: /Latest check-in: Review the plan/ })).toHaveAttribute("href", "/projects/child-1/work/child-item");
    const projects = screen.getByRole("region", { name: "Projects" });
    expect(within(projects).queryByRole("link", { name: /^Review plan/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show subprojects of Documentation portal" }));
    expect(within(projects).getByRole("link", { name: /^Review plan/ })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Hide subprojects of Documentation portal" }));
    await user.type(screen.getByRole("searchbox", { name: "Search projects" }), "Review plan");
    expect(screen.getByRole("link", { name: /Documentation portal/ })).toBeVisible();
    expect(within(projects).getByRole("link", { name: /^Review plan/ })).toBeVisible();
  });

  it("puts the current project's board and selected item above subproject search", async () => {
    const user = userEvent.setup();
    workspace.engagements = [workspace.engagement, { id: "child-1", name: "Review plan", status: "active", workEnabled: true, parentEngagementId: "project-1" }];
    openItem();

    const board = await screen.findByRole("region", { name: "Project board" });
    const detail = screen.getByRole("complementary", { name: "Build the search page" });
    const subprojects = screen.getByRole("region", { name: "Subprojects" });
    expect(board.compareDocumentPosition(subprojects) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(detail.compareDocumentPosition(subprojects) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    await user.type(within(subprojects).getByRole("searchbox", { name: "Search subprojects" }), "Review plan");
    expect(within(subprojects).getByRole("link", { name: /Review plan/ })).toBeVisible();
    expect(within(board).getByRole("link", { name: /Build the search page/ })).toHaveAttribute("href", "/projects/project-1/work/item-1");
  });

  it("keeps other top-level projects visible when one project has many subprojects", async () => {
    workspace.engagements = [workspace.engagement, ...Array.from({ length: 90 }, (_, index) => ({
      id: `child-${index}`, name: `Child project ${index}`, status: "active", workEnabled: true, parentEngagementId: "project-1",
    })), { id: "other-project", name: "Other portfolio", status: "active", workEnabled: true }];
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await screen.findByRole("button", { name: "Show subprojects of Documentation portal" });
    await userEvent.setup().click(screen.getByRole("button", { name: "Show subprojects of Documentation portal" }));
    expect(screen.getByRole("link", { name: /Other portfolio/ })).toBeVisible();
    expect(screen.getByText("Showing 80 rows. Search to narrow the list.")).toBeVisible();
  });
});

describe("Work stages", () => {
  const stages = [
    { key: "draft", label: "Draft", flagWhenEmpty: true },
    { key: "review", label: "Review", flagWhenEmpty: true },
    { key: "ship", label: "Ship", flagWhenEmpty: false },
  ];
  const staged = (overrides: Record<string, unknown> = {}) => ({ ...workspace.engagement, workStages: stages, revision: 4, ...overrides });

  beforeEach(() => {
    saved.items = [{ ...saved.item, stage: "draft", status: "blocked" }];
    saved.item.revision = 1; saved.beforePatch = undefined;
    workspace.engagements = [staged(), { id: "project-2", name: "Release notes", status: "active", workEnabled: true }] as typeof workspace.engagements;
    vi.clearAllMocks();
  });

  it("shows each project's stages on All projects, flags gaps and filters to them", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    const strip = await screen.findByRole("list", { name: "Documentation portal stages" });
    expect(within(strip).getByRole("link", { name: "Draft: 1 open, 1 blocked" })).toHaveAttribute("href", "/projects/project-1/work?group=stage&stage=draft");
    expect(within(strip).getByRole("link", { name: "Review: none yet" })).toBeVisible();
    expect(within(strip).getByRole("link", { name: /^Ship: 0 open/ })).toBeVisible();
    expect(screen.getByRole("link", { name: "Define stages" })).toHaveAttribute("href", "/projects/project-2/work?stages=edit");
    await user.click(screen.getByRole("button", { name: /Missing a stage/ }));
    expect(screen.getByRole("list", { name: "Documentation portal stages" })).toBeVisible();
    expect(screen.queryByText("Release notes")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Status" }));
    expect(screen.queryByRole("list", { name: "Documentation portal stages" })).toBeNull();
    expect(screen.getByText("Release notes")).toBeVisible();
  });

  it("shows the derived project stage, records a final outcome with a reason and keeps a parent open while a child is", async () => {
    const user = userEvent.setup();
    workspace.engagements = [staged({
      workKinds: [
        { key: "track", label: "Track", parentKind: null, firstStage: null, lastStage: "review" },
        { key: "lead", label: "Lead", parentKind: "track", firstStage: "review", lastStage: null },
      ],
      workOutcomes: [
        { key: "won", label: "Won", final: true, tone: "green" },
        { key: "paused", label: "Paused", final: false, tone: "orange" },
      ],
    })] as typeof workspace.engagements;
    saved.items = [
      { ...saved.item, kind: "track", stage: "review", status: "in_progress" },
      { ...saved.item, id: "item-2", title: "Acme lead", kind: "lead", parent_item_id: "item-1", stage: "ship", status: "in_progress", revision: 1 },
    ];
    saved.rollup = { engagement_id: "project-1", stage: "ship", finished: false, open_items: 2, closed_items: 0, leads: [{ id: "item-2", engagement_id: "project-1", title: "Acme lead", kind: "lead" }] };
    try {
      render(<MemoryRouter initialEntries={["/projects/project-1/work/item-1?group=stage"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
      expect(await screen.findByText(/Stage:/)).toHaveTextContent("Stage: Ship");
      const board = screen.getByRole("region", { name: "Project board by stage" });
      expect(within(board).getByText("Under Build the search page")).toBeVisible();
      // A track keeps to Draft–Review.
      expect(within(screen.getByRole("combobox", { name: "Stage" })).queryByRole("option", { name: "Ship" })).toBeNull();
      await user.selectOptions(screen.getByRole("combobox", { name: "Outcome" }), "won");
      expect(screen.getByRole("note")).toHaveTextContent("Close its open items first: Acme lead");
      await user.type(screen.getByRole("textbox", { name: "Reason" }), "Chosen supplier.");
      expect(screen.getByRole("button", { name: "Close as Won" })).toBeDisabled();

      // Close the child first, then the parent.
      saved.items[1] = { ...saved.items[1], outcome: "won", outcome_reason: "Signed.", status: "done" };
      live.onChange?.("work");
      await waitFor(() => expect(screen.getByRole("button", { name: "Close as Won" })).toBeEnabled());
      await user.click(screen.getByRole("button", { name: "Close as Won" }));
      const patch = workspace.api.request.mock.calls.find(([path, init]) => path === "engagements/project-1/work/item-1" && init?.method === "PATCH");
      expect(JSON.parse(String(patch?.[1]?.body))).toEqual({ outcome: "won", outcome_reason: "Chosen supplier.", expected_revision: 1 });
      saved.items[0] = { ...saved.items[0], status: "done" };
      live.onChange?.("work");
      await user.click(await screen.findByRole("button", { name: "Reopen" }));
      const reopen = workspace.api.request.mock.calls.filter(([path, init]) => path === "engagements/project-1/work/item-1" && init?.method === "PATCH").at(-1);
      expect(JSON.parse(String(reopen?.[1]?.body))).toEqual({ outcome: null, expected_revision: 2 });
    } finally {
      saved.rollup = undefined;
    }
  });

  it("groups the board by stage from the URL and moves an item to another stage", async () => {
    const user = userEvent.setup();
    render(<MemoryRouter initialEntries={["/projects/project-1/work/item-1?group=stage"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
    const board = await screen.findByRole("region", { name: "Project board by stage" });
    expect(within(board).getByRole("heading", { name: "Draft" })).toBeVisible();
    expect(within(board).getByRole("heading", { name: "Review" })).toBeVisible();
    await user.selectOptions(screen.getByRole("combobox", { name: "Stage" }), "ship");
    const patch = workspace.api.request.mock.calls.find(([path, init]) => path === "engagements/project-1/work/item-1" && init?.method === "PATCH");
    expect(JSON.parse(String(patch?.[1]?.body))).toEqual({ stage: "ship", expected_revision: 1 });
    expect(saved.items[0].stage).toBe("ship");
    expect(screen.getByRole("link", { name: "Close item" })).toHaveAttribute("href", "/projects/project-1/work?group=stage");
  });

  it("edits stages against the project revision and reports a conflict", async () => {
    const user = userEvent.setup();
    const original = workspace.api.request.getMockImplementation()!;
    let conflict = false;
    workspace.api.request.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/work/stages") && init?.method === "PATCH") {
        if (conflict) throw new ApiError("project Work stages changed; read its current revision", 409);
        return { ...staged(), work_stages: JSON.parse(String(init.body)).stages };
      }
      return original(path, init);
    });
    try {
      render(<MemoryRouter initialEntries={["/projects/project-1/work?stages=edit"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
      const dialog = await screen.findByRole("dialog", { name: "Work stages" });
      await user.click(within(dialog).getByRole("button", { name: "Remove Ship" }));
      await user.click(within(dialog).getByRole("button", { name: "Add stage" }));
      await user.type(within(dialog).getByRole("textbox", { name: "Stage 3 name" }), "Final check");
      await user.click(within(dialog).getByRole("button", { name: "Move Final check up" }));
      await user.click(within(dialog).getByRole("button", { name: "Save stages" }));
      const patch = workspace.api.request.mock.calls.find(([path, init]) => path === "engagements/project-1/work/stages" && init?.method === "PATCH");
      expect(JSON.parse(String(patch?.[1]?.body))).toEqual({
        stages: [
          { key: "draft", label: "Draft", flag_when_empty: true, criteria: "" },
          { key: "final-check", label: "Final check", flag_when_empty: false, criteria: "" },
          { key: "review", label: "Review", flag_when_empty: true, criteria: "" },
        ],
        kinds: [],
        outcomes: [],
        expected_revision: 4,
      });
      expect(workspace.retryResource).toHaveBeenCalledWith("projects");
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Work stages" })).toBeNull());

      conflict = true;
      await user.click(screen.getByRole("button", { name: "Stages" }));
      const again = await screen.findByRole("dialog", { name: "Work stages" });
      await user.click(within(again).getByRole("button", { name: "Save stages" }));
      expect(await within(again).findByRole("alert")).toHaveTextContent("Stages changed somewhere else");
    } finally {
      workspace.api.request.mockImplementation(original);
    }
  });

  it("gives subprojects their parent's stages and treats an item-less parent as a container", async () => {
    const user = userEvent.setup();
    const parent = { id: "portfolio", name: "Portfolio", status: "active", workEnabled: true, workStages: stages, revision: 7 };
    workspace.engagements = [
      parent,
      staged({ workStages: [], parentEngagementId: "portfolio" }),
      { id: "project-2", name: "Release notes", status: "active", workEnabled: true, parentEngagementId: "portfolio" },
    ] as typeof workspace.engagements;
    const view = render(<MemoryRouter initialEntries={["/projects"]}><Routes><Route path="/projects" element={<WorkPage />} /></Routes></MemoryRouter>);
    await user.click(await screen.findByRole("button", { name: "Show subprojects of Portfolio" }));
    const strip = await screen.findByRole("list", { name: "Documentation portal stages" });
    expect(within(strip).getByRole("link", { name: "Draft: 1 open, 1 blocked" })).toBeVisible();
    // The sibling with no items still shows the inherited stages as gaps; the parent has no strip of its own.
    expect(within(screen.getByRole("list", { name: "Release notes stages" })).getByRole("link", { name: "Draft: none yet" })).toBeVisible();
    expect(screen.queryByRole("list", { name: "Portfolio stages" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Define stages" })).toBeNull();
    await user.click(screen.getByRole("button", { name: /Missing a stage/ }));
    expect(screen.getByRole("list", { name: "Release notes stages" })).toBeVisible();
    expect(screen.queryByRole("list", { name: "Portfolio stages" })).toBeNull();
    view.unmount();

    render(<MemoryRouter initialEntries={["/projects/project-1/work?group=stage&stages=edit"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
    const board = await screen.findByRole("region", { name: "Project board by stage" });
    expect(within(board).getByText("Using Portfolio's stages.")).toBeVisible();
    expect(within(board).getByRole("heading", { name: "Draft" })).toBeVisible();
    const dialog = await screen.findByRole("dialog", { name: "Work stages" });
    expect(dialog).toHaveTextContent("Documentation portal uses Portfolio's stages.");
    expect(within(dialog).getByRole("textbox", { name: "Stage 1 name" })).toHaveValue("Draft");
  });

  it("counts a parent's subprojects by stage and lists those that did or did not reach one", async () => {
    const user = userEvent.setup();
    workspace.engagements = [
      { id: "portfolio", name: "Portfolio", status: "active", workEnabled: true, workStages: stages, revision: 7 },
      staged({ workStages: [], parentEngagementId: "portfolio" }),
      { id: "project-2", name: "Release notes", status: "active", workEnabled: true, parentEngagementId: "portfolio" },
    ] as typeof workspace.engagements;
    render(<MemoryRouter initialEntries={["/projects/portfolio/work"]}><Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /></Routes></MemoryRouter>);
    const rollup = await screen.findByRole("list", { name: "Subprojects by stage" });
    // The roll-up reads Core's shared listing, so a parent's page never waits on each subproject's worker.
    expect(workspace.api.request).toHaveBeenCalledWith("work/items?offset=0&limit=500", expect.any(Object));
    const draft = await within(rollup).findByRole("link", { name: "Draft: 1 of 2 subprojects, 1 blocked" });
    expect(within(rollup).getByRole("link", { name: "Review: 0 of 2 subprojects" })).toHaveTextContent("None yet");
    const subprojects = screen.getByRole("region", { name: "Subprojects" });
    expect(within(subprojects).getAllByRole("link").map((link) => link.textContent)).toEqual([expect.stringContaining("Documentation portal"), expect.stringContaining("Release notes")]);

    await user.click(draft);
    expect(draft).toHaveAttribute("aria-current", "true");
    expect(within(subprojects).getByRole("button", { name: "Reached Draft 1" })).toHaveAttribute("aria-pressed", "true");
    expect(within(subprojects).getAllByRole("link").map((link) => link.textContent)).toEqual([expect.stringContaining("Documentation portal")]);
    await user.click(within(subprojects).getByRole("button", { name: "Not yet 1" }));
    expect(within(subprojects).getAllByRole("link").map((link) => link.textContent)).toEqual([expect.stringContaining("Release notes")]);
    await user.click(within(subprojects).getByRole("button", { name: "Show all subprojects" }));
    expect(within(subprojects).getAllByRole("link")).toHaveLength(2);
    expect(within(rollup).getByRole("link", { name: /^Draft:/ })).not.toHaveAttribute("aria-current");
  });

  describe("a save that finishes after the operator moved on", () => {
    const Where = () => <output aria-label="where">{useLocation().pathname}</output>;
    const openAt = (at: string) => render(<MemoryRouter initialEntries={[at]}>
      <Link to="/projects/project-1/work/item-1">go item-1</Link><Link to="/projects/project-1/work/item-2">go item-2</Link><Link to="/elsewhere">go elsewhere</Link><Where />
      <Routes><Route path="/projects/:projectId/work/:itemId?" element={<WorkPage />} /><Route path="*" element={null} /></Routes>
    </MemoryRouter>);
    const outcomes = () => {
      workspace.engagements = [staged({ workOutcomes: [{ key: "won", label: "Won", final: true, tone: "green" }] })] as typeof workspace.engagements;
      saved.items = [saved.item, { ...saved.item, id: "item-2", title: "Second item" }];
    };
    const reason = () => screen.getByRole("textbox", { name: /Reason/ });
    const typeOutcome = async (user: ReturnType<typeof userEvent.setup>, text: string) => {
      await user.selectOptions(await screen.findByRole("combobox", { name: "Outcome" }), "won");
      await user.type(reason(), text);
    };
    /** Hold the first matching request; the returned call lets it finish. */
    const hold = (matches: (path: string, init?: RequestInit) => boolean) => {
      const original = workspace.api.request.getMockImplementation()!;
      let open!: () => void;
      const gate = new Promise<void>((resolve) => { open = resolve; });
      let held = false;
      workspace.api.request.mockImplementation(async (path: string, init?: RequestInit) => {
        if (held || !matches(path, init)) return original(path, init);
        held = true;
        await gate;
        return original(path, init);
      });
      return async () => {
        expect(held).toBe(true);
        await act(async () => { open(); await new Promise((resolve) => setTimeout(resolve, 100)); });
        workspace.api.request.mockImplementation(original);
      };
    };

    it("keeps the outcome typed on another item", async () => {
      const user = userEvent.setup();
      outcomes();
      openAt("/projects/project-1/work/item-1");
      await typeOutcome(user, "first");
      const finish = hold((path, init) => path.endsWith("/work/item-1") && init?.method === "PATCH");
      await user.click(screen.getByRole("button", { name: "Close as Won" }));
      await user.click(screen.getByText("go item-2"));
      await waitFor(() => expect(reason()).toHaveValue(""));
      await typeOutcome(user, "typed on item two");
      await finish();
      expect(saved.item).toMatchObject({ outcome: "won", outcome_reason: "first" });
      expect(reason()).toHaveValue("typed on item two");
      expect(screen.getByRole("combobox", { name: "Outcome" })).toHaveValue("won");
      delete saved.item.outcome; delete saved.item.outcome_reason;
    });

    it("keeps a conflict message after the reload it causes, on its own item only", async () => {
      const user = userEvent.setup();
      outcomes();
      openAt("/projects/project-1/work/item-1");
      await typeOutcome(user, "first");
      saved.beforePatch = (item) => { item.revision = 9; };
      await user.click(screen.getByRole("button", { name: "Close as Won" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("This item changed. Its latest version is shown; set the outcome again.");
      await act(async () => { live.onChange?.("work"); await new Promise((resolve) => setTimeout(resolve, 100)); });
      expect(screen.getByRole("alert")).toHaveTextContent("This item changed.");
      await user.click(screen.getByText("go item-2"));
      await waitFor(() => expect(reason()).toHaveValue(""));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("leaves another item's buttons usable meanwhile, and its own disabled", async () => {
      const user = userEvent.setup();
      outcomes();
      openAt("/projects/project-1/work/item-1");
      await typeOutcome(user, "first");
      const finish = hold((path, init) => path.endsWith("/work/item-1") && init?.method === "PATCH");
      await user.click(screen.getByRole("button", { name: "Close as Won" }));
      await user.click(screen.getByText("go item-2"));
      await waitFor(() => expect(reason()).toHaveValue(""));
      await typeOutcome(user, "second");
      expect(screen.getByRole("button", { name: "Close as Won" })).toBeEnabled();
      await user.click(screen.getByText("go item-1"));
      await waitFor(() => expect(reason()).toHaveValue(""));
      await typeOutcome(user, "again");
      expect(screen.getByRole("button", { name: "Close as Won" })).toBeDisabled();
      await finish();
      delete saved.item.outcome; delete saved.item.outcome_reason;
    });

    it("creates the item without pulling the operator back", async () => {
      const user = userEvent.setup();
      openAt("/projects/project-1/work");
      await user.click((await screen.findAllByRole("button", { name: /New (work )?item/ }))[0]);
      await user.type(screen.getByRole("textbox", { name: "Title" }), "Later");
      const finish = hold((path, init) => path.endsWith("/work") && init?.method === "POST");
      await user.click(screen.getByRole("button", { name: "Create item" }));
      await user.click(screen.getByText("go elsewhere"));
      await finish();
      expect(saved.items).toContainEqual(expect.objectContaining({ title: "Later" }));
      expect(screen.getByLabelText("where")).toHaveTextContent("/elsewhere");
    });
  });
});
