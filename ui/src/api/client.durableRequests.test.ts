import "fake-indexeddb/auto";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { createStore, del, get, set } from "idb-keyval";
import { ApiClient } from "./client";
import { PendingRequestStore, RequestNotSentError } from "./durableRequests";
import type { ChatStreamEvent } from "./types";
import { diagnosticsFallbackErrors } from "../diagnostics";

const identity = {core_id: "core", principal_id: "operator"};
const json = (value: unknown, status = 200, headers = {}) => new Response(JSON.stringify(value), {status, headers: {"Content-Type": "application/json", ...headers}});
const receipt = () => json({state: "accepted", receipt: {command_id: "command", project_id: "project", sequence: 1, accepted_at_ms: 1}}, 202, {"Retry-After": "0.001", "X-Nebula-Command-Id": "command"});
const request = {backend: "provider" as const, providerId: "provider", model: "model", engagementId: "project", messages: [{role: "user" as const, content: "Once"}]};
const done = {type: "done", provider_id: "provider", model: "model", session_id: "session", turn_id: "turn", message: {id: "answer", role: "assistant", content: "Finished"}};
const stream = (...events: unknown[]) => new Response(events.map(event => `data: ${JSON.stringify(event)}\n\n`).join(""), {headers: {"Content-Type": "text/event-stream", "X-Nebula-Command-Id": "command"}});
beforeEach(async () => { await del("immutable-attempts/v1", createStore("nebula-pending-requests", "requests")); });
afterEach(() => { vi.restoreAllMocks(); });

describe("durable client transport", () => {
  it("waits through both receipt shapes and returns the actual mutation result", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(receipt())
      .mockResolvedValueOnce(json({state: "running", command_id: "command"}, 202, {"Retry-After": "0.001"}))
      .mockResolvedValueOnce(json({id: "approval", status: "approved"}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect(await client.request("approvals/approval/decision", {method: "POST", body: '{"decision":"approve"}'})).toEqual({id: "approval", status: "approved"});
    expect(new Headers(fetch.mock.calls[1][1]?.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9]{48}$/);
    expect(fetch.mock.calls.slice(2).every(([, init]) => init?.method === "GET")).toBe(true);
    expect(await client.getPendingRequests()).toEqual([]);
  });

  it.each([
    ["a resource", {id: "run-1", status: "queued", revision: 1}],
    ["an envelope-shaped resource", {state: "running", command_id: "command"}],
  ])("returns a final 202 replay marked complete as %s instead of waiting for its deadline", async (_label, final) => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({state: "accepted", receipt: {command_id: "command"}}, 202, {"Retry-After": "0.001", "X-Nebula-Command-Id": "command", "X-Nebula-Request-State": "pending"}))
      .mockResolvedValueOnce(json({state: "running", command_id: "command"}, 202, {"Retry-After": "0.001", "X-Nebula-Request-State": "pending"}))
      .mockResolvedValueOnce(json(final, 202, {"X-Nebula-Command-Id": "command", "X-Nebula-Request-State": "complete"}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect(await client.request("missions", {method: "POST", body: '{"objective":"Review"}'})).toEqual(final);
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(fetch.mock.calls.slice(2).map(([url, init]) => [new URL(String(url)).pathname, init?.method])).toEqual([
      ["/api/v1/runtime/requests/command/response", "GET"], ["/api/v1/runtime/requests/command/response", "GET"],
    ]);
    expect(await client.getPendingRequests()).toEqual([]);
  });

  it("downloads a ready engagement bundle with a plain streamed GET, never a saved command", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(new Response("PK-bundle", {headers: {"Content-Type": "application/zip"}}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    const response = await client.downloadEngagementExport("project", "export-1");
    expect(await response.text()).toBe("PK-bundle");
    const [url, init] = fetch.mock.calls[1];
    expect(new URL(String(url)).pathname).toBe("/api/v1/engagements/project/bundle-exports/export-1/download");
    expect(init?.method ?? "GET").toBe("GET");
    expect(new Headers(init?.headers).get("X-Nebula-Sensitive-Data-Acknowledged")).toBe("true");
    expect(await client.getPendingRequests()).toEqual([]);
  });

  it("treats an unmarked 202 resource from an older or direct Core as the final answer", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({id: "render", status: "queued", revision: 1}, 202, {"X-Nebula-Command-Id": "command"}))
      .mockResolvedValueOnce(json({id: "run-1", status: "queued", revision: 1}, 202));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect(await client.request("reports/report/renders", {method: "POST", body: "{}"})).toEqual({id: "render", status: "queued", revision: 1});
    expect(await client.request("runs/run-0/retry", {method: "POST", body: "{}"})).toEqual({id: "run-1", status: "queued", revision: 1});
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(fetch.mock.calls.every(([url]) => !String(url).includes("/runtime/requests/"))).toBe(true);
    expect(await client.getPendingRequests()).toEqual([]);
  });

  it.each([
    ["marked pending", {"X-Nebula-Request-State": "pending"}],
    ["unmarked from an older Core", {}],
  ])("follows a chat turn's saved acceptance (%s) to its stream", async (_label, marker) => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({state: "accepted", turn_id: "turn", session_id: "session"}, 202, {"X-Nebula-Command-Id": "command", ...marker}))
      .mockResolvedValueOnce(stream(done));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect((await client.streamChat(request, () => {}))?.message.content).toBe("Finished");
    expect(String(fetch.mock.calls[2][0])).toContain("/runtime/requests/command/response");
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("uses the same immutable key for an explicit retry after an unknown outcome", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockRejectedValueOnce(new TypeError("connection lost"))
      .mockResolvedValueOnce(json({saved: true}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    const init = {method: "PUT", body: '{"value": 1}'};
    await expect(client.request("settings", init)).rejects.toThrow("connection lost");
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(await client.getPendingRequests()).toHaveLength(1);
    await client.request("settings", init);
    expect(new Headers(fetch.mock.calls[1][1]?.headers).get("Idempotency-Key")).toBe(new Headers(fetch.mock.calls[2][1]?.headers).get("Idempotency-Key"));
  });

  it("reconciles an unanswered submission on reopen using only authenticated reads", async () => {
    const firstFetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"));
    const first = new ApiClient({fetch: firstFetch}); await first.initializeContinuity();
    await expect(first.request("chat/completions", {method: "POST", body: JSON.stringify({engagement_id: "project", messages: [{role: "user", content: "Once"}]})})).rejects.toThrow();
    const reopenedFetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({command_id: "command", project_id: "project", state: "running", turn_id: "turn", session_id: "session", stream_after: 0, stream_ready: true}));
    const reopened = new ApiClient({token: "rotated", fetch: reopenedFetch}); await reopened.initializeContinuity();
    expect(await reopened.reconcilePendingRequests()).toEqual([expect.objectContaining({commandId: "command", status: expect.objectContaining({session_id: "session"})})]);
    expect(reopenedFetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
    expect(new Headers(reopenedFetch.mock.calls[1][1]?.headers).get("Authorization")).toBe("Bearer rotated");
    expect(String(reopenedFetch.mock.calls[1][0])).toContain("/runtime/requests/lookup?idempotency_key=");
  });

  it("keeps an unknown request when lookup has not found it yet", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"))
      .mockResolvedValueOnce(json({detail: "unavailable"}, 404));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await expect(client.request("settings", {method: "PUT", body: "{}"})).rejects.toThrow();
    expect(await client.reconcilePendingRequests()).toHaveLength(1);
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "PUT")).toHaveLength(1);
  });

  it.each(["succeeded", "failed", "uncertain"])("clears a saved record on reopen once Core reports it %s", async (state) => {
    const firstFetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"));
    const first = new ApiClient({fetch: firstFetch}); await first.initializeContinuity();
    await expect(first.request("settings", {method: "PUT", body: "{}"})).rejects.toThrow();
    const reopenedFetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({command_id: "command", project_id: "project", state}));
    const reopened = new ApiClient({fetch: reopenedFetch}); await reopened.initializeContinuity();
    expect(await reopened.reconcilePendingRequests()).toEqual([]);
    expect(reopenedFetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  });

  it("clears a record Core never received once an hour has passed", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"))
      .mockResolvedValueOnce(json({detail: "unavailable"}, 404));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await expect(client.request("settings", {method: "PUT", body: "{}"})).rejects.toThrow();
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 61 * 60_000);
    expect(await client.reconcilePendingRequests()).toEqual([]);
  });

  it.each<[string, (client: ApiClient) => Promise<unknown>]>([
    ["an MCP import's env values and headers", client => client.importMcpServers({dryRun: true, onConflict: "skip", config: {mcpServers: {
      gh: {command: "npx", env: {GITHUB_PERSONAL_ACCESS_TOKEN: "synthetic-secret"}}, web: {url: "https://mcp.example.test", headers: {"X-Key": "synthetic-secret"}}}}})],
    ["a VPN profile's inline key", client => client.createVpnProfile({name: "a", filename: "a.ovpn", config: "<key>synthetic-secret</key>", persistence: "vault"})],
    ["an MCP server's arguments", client => client.createMcpServer({name: "a", arguments: ["--api-key=synthetic-secret"]})],
    ["a credential", client => client.createCredential("synthetic-secret", "vault")],
    ["any other route", client => client.request("future/route", {method: "POST", body: '{"anything":"synthetic-secret"}'})],
  ])("sends %s without storing it, and a retry keeps its key", async (_label, send) => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockImplementation(async () => json({detail: "Core could not save it"}, 500));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await expect(send(client)).rejects.toThrow("Core could not save it");
    expect(String(fetch.mock.calls[1][1]?.body)).toContain("synthetic-secret");
    const stored = await get("immutable-attempts/v1", createStore("nebula-pending-requests", "requests"));
    expect(stored).toHaveLength(1);
    expect(JSON.stringify(stored)).not.toContain("synthetic-secret");
    await expect(send(client)).rejects.toThrow("Core could not save it");
    const keys = fetch.mock.calls.slice(1).map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"));
    expect(keys[1]).toBe(keys[0]);
  });

  describe("a failure Core saved as the answer", () => {
    // Core's own rule: a key it has answered gets that saved answer again.
    const core = (first: () => Response, later: () => Response) => {
      const saved = new Map<string, () => Response>();
      const fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        if (String(url).endsWith("runtime/identity")) return json(identity);
        const key = new Headers(init?.headers).get("Idempotency-Key")!;
        if (!saved.has(key)) saved.set(key, saved.size ? later : first);
        return saved.get(key)!();
      });
      return { fetch: fetch as unknown as typeof globalThis.fetch, ran: () => saved.size };
    };
    const complete = { "X-Nebula-Command-Id": "command", "X-Nebula-Request-State": "complete" };
    const stream = (...events: unknown[]) => new Response(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(""),
      { headers: { "Content-Type": "text/event-stream", ...complete } });

    it.each([500, 502, 503])("lets the operator try again after a %s", async (status) => {
      const fake = core(() => json({ detail: "connection refused" }, status, complete), () => json({ ok: true }, 200, complete));
      const client = new ApiClient({ fetch: fake.fetch }); await client.initializeContinuity();
      await expect(client.request("mcp-servers/a/probe", { method: "POST" })).rejects.toThrow("connection refused");
      await expect(client.request("mcp-servers/a/probe", { method: "POST" })).resolves.toEqual({ ok: true });
      expect(fake.ran()).toBe(2);
    });

    it("lets the operator retry a final answer again after the retry failed", async () => {
      const done = { type: "done", provider_id: "p", model: "m", session_id: "s", turn_id: "t", message: { id: "a", role: "assistant", content: "Finished" } };
      const fake = core(() => stream({ type: "error", turn_id: "t", detail: "provider failed" }), () => stream(done));
      const client = new ApiClient({ fetch: fake.fetch }); await client.initializeContinuity();
      const resume = () => client.resumeChatTurn("t", { backend: "provider", messages: [] }, () => {});
      await expect(resume()).rejects.toThrow("provider failed");
      await expect(resume()).resolves.toMatchObject({ message: { content: "Finished" } });
      expect(fake.ran()).toBe(2);
    });
  });

  it("clears text an older build stored on connecting, even to a Core without a storage identity", async () => {
    const database = createStore("nebula-pending-requests", "requests");
    await set("immutable-attempts/v1", [{key: "old", scope: "core:operator", method: "POST", path: "vpn-profiles", fingerprint: "f",
      headers: [], body: '{"config":"synthetic-secret"}', replayable: true, createdAt: 1, state: "unconfirmed"}], database);
    const client = new ApiClient({fetch: vi.fn<typeof globalThis.fetch>().mockResolvedValue(json({detail: "not found"}, 404))});
    await client.initializeContinuity();
    await vi.waitFor(async () => expect(JSON.stringify(await get("immutable-attempts/v1", database))).not.toContain("synthetic-secret"));
    expect(await get("immutable-attempts/v1", database)).toEqual([expect.objectContaining({key: "old"})]);
  });

  it("rejects before sending when durable persistence is unavailable", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(json(identity));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    vi.spyOn(PendingRequestStore.prototype, "prepare").mockRejectedValue(new RequestNotSentError("Nothing was sent. Enable storage."));
    await expect(client.request("settings", {method: "PUT", body: "{}"})).rejects.toThrow("Nothing was sent");
    expect(fetch).toHaveBeenCalledOnce();
  });

  it("recovers lost chat acceptance with lookup and response GET instead of resubmission", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"))
      .mockResolvedValueOnce(json({command_id: "command", project_id: "project", state: "running", turn_id: "turn", session_id: "session"}))
      .mockResolvedValueOnce(stream(done));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect((await client.streamChat(request, () => {}))?.message.content).toBe("Finished");
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
    expect(String(fetch.mock.calls[3][0])).toContain("/runtime/requests/command/response");
  });

  it("uses the resumed command response boundary when resume acceptance is lost", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockRejectedValueOnce(new TypeError("lost"))
      .mockResolvedValueOnce(json({command_id: "command", project_id: "project", state: "running", turn_id: "turn", session_id: "session", stream_after: 8}))
      .mockResolvedValueOnce(stream({...done, sequence: 9, epoch: "durable-v1"}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await client.resumeChatTurn("turn", request, () => {});
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
    expect(fetch.mock.calls.some(([url]) => String(url).includes("/turns/turn/events"))).toBe(false);
    expect(String(fetch.mock.calls[3][0])).toContain("/runtime/requests/command/response");
  });

  it("rejects an oversized incomplete SSE frame without unbounded buffering or reposting", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockResolvedValueOnce(new Response(`data: ${"x".repeat(1024 * 1024)}`));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await expect(client.streamChat(request, () => {})).rejects.toThrow("safe frame size");
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(await client.getPendingRequests()).toHaveLength(1);
  });

  it("retains a command that needs reconciliation instead of treating 409 as a rejected submission", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({state: "uncertain", command_id: "command", detail: "Needs reconciliation"}, 409, {"X-Nebula-Command-Id": "command"}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    await expect(client.request("approvals/approval/decision", {method: "POST", body: "{}"})).rejects.toMatchObject({status: 409});
    expect(await client.getPendingRequests()).toHaveLength(1);
  });

  it("uses a visible ephemeral limitation for legacy servers without identity", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json({detail: "not found"}, 404));
    const client = new ApiClient({fetch});
    expect(await client.initializeContinuity()).toMatchObject({persistent: false, limitation: expect.stringContaining("only in this window")});
  });

  it("records malformed successful identity without leaking its values or enabling persistence", async () => {
    const identityCanary = "canary-core-identity-value";
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json({core_id: identityCanary, principal_id: null}));
    const client = new ApiClient({fetch});
    const scope = await client.initializeContinuity();
    expect(scope).toMatchObject({persistent: false, limitation: expect.stringContaining("only in this window")});
    expect(await client.initializeContinuity()).toBe(scope);
    expect(fetch).toHaveBeenCalledOnce();
    const record = diagnosticsFallbackErrors().filter(item => item.event_code === "interface.client.continuity_identity_invalid").at(-1);
    expect(record).toMatchObject({level: "error", stage: "continuity-identity", exception_type: "Error"});
    expect(JSON.stringify(record)).not.toContain(identityCanary);
  });

  it("retains submission identity when a viewer closes before any headers arrive", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockImplementationOnce((_input, init) => new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("Viewer closed", "AbortError")), {once: true});
      }));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    const controller = new AbortController();
    const pending = client.streamChat(request, () => {}, controller.signal);
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    controller.abort();
    await expect(pending).rejects.toMatchObject({name: "AbortError"});
    expect(await client.getPendingRequests()).toHaveLength(1);
    expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("reports completed work accurately if local receipt cleanup fails", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity))
      .mockResolvedValueOnce(json({saved: true}, 200, {"X-Nebula-Command-Id": "command"}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    vi.spyOn(PendingRequestStore.prototype, "remove").mockRejectedValue(new RequestNotSentError("Storage blocked"));
    await expect(client.request("settings", {method: "PUT", body: "{}"})).rejects.toMatchObject({name: "PendingRequestError", message: expect.stringContaining("Core completed the request")});
    expect(await client.getPendingRequests()).toHaveLength(1);
  });

  it("keeps ordinary direct-stream events alongside receipt acceptance", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockResolvedValueOnce(stream(done));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    const events: ChatStreamEvent[] = [];
    await client.streamChat(request, event => events.push(event));
    expect(events.map(event => event.type)).toEqual(["accepted", "done"]);
  });

  it("resolves binary export receipts without replacing the requested media type", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockResolvedValueOnce(receipt())
      .mockResolvedValueOnce(new Response("zip-bytes", {headers: {"Content-Type": "application/zip"}}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    expect(await (await client.exportDiagnostics()).text()).toBe("zip-bytes");
    expect(new Headers(fetch.mock.calls[1][1]?.headers).get("Accept")).toBe("application/zip");
    expect(new Headers(fetch.mock.calls[2][1]?.headers).get("Accept")).toBe("application/zip");
    expect(new Headers(fetch.mock.calls[1][1]?.headers).has("Idempotency-Key")).toBe(true);
  });

  it("keeps raw upload bytes and preconditions while resolving the saved receipt", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(json(identity)).mockResolvedValueOnce(receipt())
      .mockResolvedValueOnce(json({engagement_id: "project", path: "file", size: 5, sha256: "hash", overwritten: true}));
    const client = new ApiClient({fetch}); await client.initializeContinuity();
    const file = new Blob(["proof"]);
    expect((await client.uploadWorkspaceFile("project", "file", file, true, undefined, "expected")).size).toBe(5);
    expect(fetch.mock.calls[1][1]?.body).toBe(file);
    const headers = new Headers(fetch.mock.calls[1][1]?.headers);
    expect(headers.get("If-Match")).toBe("expected");
    expect(headers.get("Content-Type")).toBe("application/octet-stream");
    expect(headers.has("Idempotency-Key")).toBe(true);
  });

  it("delivers a notebook event as large as the worker allows", async () => {
    const image = "A".repeat(1_900_000);
    const event = {sequence: 1, event_type: "notebook.output", payload: {kind: "display_data", content: {data: {"image/png": image}}}};
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response(`id: 1\nevent: notebook\ndata: ${JSON.stringify(event)}\n\n`));
    const received = vi.fn();
    await new ApiClient({fetch}).watchNotebookRun("project", "run", 0, received, new AbortController().signal);
    expect(received).toHaveBeenCalledExactlyOnceWith(event);
  });

  it.each([["work", 1], ["notebook", 4]] as const)("bounds incomplete %s event frames", async (kind, mebibytes) => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(new Response("x".repeat(mebibytes * 1024 * 1024 + 1)));
    const client = new ApiClient({fetch});
    const signal = new AbortController().signal;
    const pending = kind === "work" ? client.watchWorkChanges(() => {}, () => {}, signal)
      : client.watchNotebookRun("project", "run", 0, () => {}, signal);
    await expect(pending).rejects.toThrow("safe frame size");
    expect(fetch).toHaveBeenCalledOnce();
  });
});
