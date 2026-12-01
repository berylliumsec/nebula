import { act, render, screen, waitFor, within } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { App } from "../App";
import { DialogProvider } from "../components/DialogSystem";
import { ThemeProvider } from "../state/ThemeContext";
import { WorkspaceProvider } from "../state/WorkspaceContext";
import "./SessionsPage";

const originalScrollIntoView = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  vi.stubGlobal("matchMedia", vi.fn().mockImplementation((query: string) => ({
    matches: false, media: query,
    addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })));
});

afterEach(() => {
  if (originalScrollIntoView) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", originalScrollIntoView);
  else Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

it("keeps the saved chat list visible while Core reconnects", async () => {
  const entity = { created_at: "2026-07-12T10:00:00Z", updated_at: "2026-07-12T11:00:00Z", revision: 1 };
  const session = {
    ...entity, id: "session-1", engagement_id: "engagement-1", title: "Retained fixture",
    provider_profile_id: "provider-1", model: "model-1", metadata: { message_count: 1 },
  };
  let reachable = true;
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockImplementation(async input => {
    const path = new URL(String(input)).pathname;
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (!reachable) throw new TypeError("Network unreachable");
    if (path.endsWith("/health")) return json({ status: "ok", version: "3.0.0", mode: "local", runner: "unavailable" });
    if (path.endsWith("/engagements")) return json([{ ...entity, id: "engagement-1", name: "Reconnect review", description: "", status: "active", tags: [], metadata: {} }]);
    if (path.endsWith("/providers")) return json([{ ...entity, id: "provider-1", name: "Local analyst", provider_type: "vllm", endpoint: null, enabled: true, is_local: true, secret_ref: null, model_allowlist: ["model-1"], capabilities: { streaming: true }, privacy: { local_only: true, residency: [], permits_sensitive_data: false }, metadata: { default_model: "model-1" } }]);
    if (path.endsWith("/chat-sessions")) return json([session]);
    if (path.endsWith("/chat-sessions/session-1")) return json(session);
    if (path.endsWith("/task-plans")) return json({ session_id: "session-1", plans: [], directives: [] });
    if (path.endsWith("/state")) return json({ schema: "nebula.session-state/v1", session_id: "session-1", revision: 1, turn_id: null, harness_turn_id: null, execution: "idle", busy: false, detail: "Ready", connection: "connected", actions: [], pending: [], decisions: [] });
    if (path.endsWith("/pending-turn")) return json(null);
    if (path.endsWith("/goal")) return json({ detail: "Goal not found" }, 404);
    return json([]);
  }));
  localStorage.setItem("nebula.conversations.open", "true");
  window.history.replaceState(null, "", "/projects/engagement-1/workbench?view=chat");
  render(<BrowserRouter><ThemeProvider><WorkspaceProvider><DialogProvider><App /></DialogProvider></WorkspaceProvider></ThemeProvider></BrowserRouter>);
  const list = await screen.findByRole("complementary", { name: "Conversations" }, { timeout: 10_000 });
  await within(list).findByTitle("Retained fixture", undefined, { timeout: 10_000 });

  reachable = false;
  act(() => window.dispatchEvent(new Event("offline")));
  await screen.findByText("Nebula Core is unavailable.");
  expect(within(list).getByTitle("Retained fixture")).toBeInTheDocument();
  expect(within(list).getByText("Reconnecting…")).toHaveAttribute("role", "status");

  reachable = true;
  act(() => window.dispatchEvent(new Event("online")));
  await waitFor(() => expect(within(list).queryByText("Reconnecting…")).not.toBeInTheDocument(), { timeout: 10_000 });
  expect(within(list).getByTitle("Retained fixture")).toBeInTheDocument();
}, 30_000);
