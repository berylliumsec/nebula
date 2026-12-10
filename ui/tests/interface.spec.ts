import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";

// Service-worker-owned requests bypass Playwright routes after reload. These
// tests exercise mocked Core state, so preserve that authority on navigation.
const reloadTest = test.extend({ serviceWorkers: "block" });

/** Smallest comfortable touch target, in CSS pixels. */
const MIN_TOUCH_TARGET = 44;

/**
 * Assert a control is at least {@link MIN_TOUCH_TARGET} across.
 *
 * Mobile emulation scales the layout by the device pixel ratio, so a control
 * the stylesheet sizes at 44px can measure 43.999969482421875. Comparing the
 * raw float makes a correctly sized control fail on some viewports only, so
 * measurements are rounded to hundredths first: a genuinely small control
 * (40px, 43.9px) still fails.
 */
function expectTouchTarget(measurement: number | undefined, label?: string): void {
  expect(Math.round((measurement ?? 0) * 100) / 100, label).toBeGreaterThanOrEqual(MIN_TOUCH_TARGET);
}

async function activateControl(target: Locator): Promise<void> {
  if (test.info().project.use.hasTouch) await target.tap();
  else await target.click();
}

/** Open the goal through its visible entry point when a wide workspace uses the context rail. */
async function openConversationGoal(page: Page) {
  const panel = page.getByRole("region", {name: "Conversation goal", exact: true});
  const opener = page.getByRole("button", {name: "View full goal and evidence gates", exact: true});
  await expect.poll(async () => await panel.isVisible() || await opener.isVisible()).toBe(true);
  if (!await panel.isVisible()) {
    try {
      await opener.click({timeout: 3_000});
    } catch (error) {
      // A responsive rerender can replace the opener with the already-open panel.
      if (!await panel.isVisible()) throw error;
    }
  }
  await expect(panel).toBeVisible();
  return panel;
}

async function installCoreQueueFixture(page: Page) {
  const queue: {revision: number; paused: boolean; items: {id: string; key: string; status: string; turn_id?: string; request: {messages: {content: string}[]}}[]} = {revision: 0, paused: false, items: []};
  const actions: string[] = [];
  await page.route("**/api/v1/chat/sessions/*/queue", async route => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON(); actions.push(body.action);
      if (body.expected_revision !== queue.revision) {await route.fulfill({status: 409, json: {detail: "Queue changed"}}); return;}
      if (body.action === "enqueue") {const item = {id: String(queue.items.length + 1), key: body.idempotency_key, status: "queued", request: body.request}; if (body.first || body.interrupt) queue.items.unshift(item); else queue.items.push(item); if (body.paused) queue.paused = true; if (body.interrupt) {queue.paused = false; actions.push("interrupt");}}
      if (body.action === "pause" || body.action === "resume") queue.paused = body.action === "pause";
      queue.revision++;
    }
    await route.fulfill({status: 200, json: queue});
  });
  return {queue, actions};
}

const workspaces = [
  ["workbench", "/", "Workbench"],
  ["findings", "/findings", "Findings"],
  ["reports", "/reports", "Reports"],
  ["project", "/project", "Scratch Project"],
  ["library", "/library", "Library"],
  ["settings", "/settings", "Settings"],
] as const;

const firstRunThemeTest = "Quiet Lens is the first-run default theme";


const entity = {
  created_at: "2026-07-12T10:00:00Z",
  updated_at: "2026-07-12T11:00:00Z",
  revision: 1,
};

const runtime = {
  source_image: "docker.io/kalilinux/kali-rolling:latest",
  interpreter: "/bin/bash",
  arguments: ["--noprofile", "--norc", "-i"],
  base_image: `docker.io/kalilinux/kali-rolling@sha256:${"b".repeat(64)}`,
  base_image_digest: `sha256:${"b".repeat(64)}`,
  image: `sha256:${"c".repeat(64)}`,
  image_digest: `sha256:${"c".repeat(64)}`,
  installed_packages: ["kali-linux-headless", "iputils-ping"],
  runner_profile_id: "local",
  runner_profile_revision: 1,
  runner_runtime: "podman",
  runner_isolation: "rootless",
  runner_executable: "/usr/bin/podman",
  runner_platform: "linux/amd64",
};

const network = { mode: "unrestricted", runtime_network: "bridge", published_ports: [] };
const security = {
  container_user: "root",
  root_filesystem: "writable",
  linux_capabilities: [],
  no_new_privileges: true,
  host_network: false,
  runtime_socket: false,
  host_shell: false,
};
const limits = {
  cpu_count: 2,
  memory_mb: 2048,
  pids: 512,
  timeout_seconds: 1800,
  output_bytes_per_stream: 2_000_000,
};

async function installTruthfulCore(page: Page) {
  await page.addInitScript(() => {
    (globalThis as typeof globalThis & { __terminalFrames?: unknown[] }).__terminalFrames = [];
    class PreviewTerminalWebSocket extends EventTarget {
      static readonly CONNECTING = 0;
      static readonly OPEN = 1;
      static readonly CLOSING = 2;
      static readonly CLOSED = 3;
      readonly url: string;
      readonly protocol = "nebula.container-terminal.v1";
      readonly extensions = "";
      readonly bufferedAmount = 0;
      readonly binaryType = "blob";
      readyState = PreviewTerminalWebSocket.CONNECTING;
      sequence = 1;

      constructor(url: string | URL) {
        super();
        this.url = String(url);
        globalThis.setTimeout(() => {
          this.readyState = PreviewTerminalWebSocket.OPEN;
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({
            type: "ready",
            max_duration_seconds: 0,
            idle_timeout_seconds: 1800,
            reconnect_grace_seconds: 600,
            replay_max_bytes: 1_048_576,
            reconnect_ticket: "preview-reconnect-ticket",
            replay_truncated: false,
          }) }));
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({
            type: "output",
            encoding: "base64",
            sequence: 1,
            data: btoa((globalThis as typeof globalThis & {__terminalLongOutput?: boolean}).__terminalLongOutput ? Array.from({length: 150}, (_, i) => `listing-row-${i}\r\n`).join("") + "root@nebula:/workspace# " : "root@nebula:/workspace# "),
          }) }));
        }, 10);
      }

      send(value: string): void {
        try {
          (globalThis as typeof globalThis & { __terminalFrames?: unknown[] }).__terminalFrames?.push(JSON.parse(value));
          const frame = JSON.parse(value);
          if ((globalThis as typeof globalThis & {__terminalLongOutput?: boolean}).__terminalLongOutput && frame.type === "input") {
            this.dispatchEvent(new MessageEvent("message", {data: JSON.stringify({type: "output", encoding: "base64", sequence: ++this.sequence, data: btoa(frame.data)})}));
          }
        } catch {
          // The production transport sends JSON text frames only.
        }
      }
      close(code = 1000, reason = "preview closed"): void {
        if (this.readyState === PreviewTerminalWebSocket.CLOSED) return;
        this.readyState = PreviewTerminalWebSocket.CLOSED;
        this.dispatchEvent(new CloseEvent("close", { code, reason, wasClean: true }));
      }
    }
    Object.defineProperty(globalThis, "WebSocket", {
      configurable: true,
      writable: true,
      value: PreviewTerminalWebSocket,
    });
  });

  // WebKit can replace the underlying page target during full document
  // navigations. Keep the permanent Core fixture on the browser context so
  // the API authority survives every route in the visual-audit journey.
  await page.context().route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    let body: unknown = [];
    let responseStatus = 200;
    if (path.includes("/chat/sessions/") && path.endsWith("/queue")) {
      body = {revision: 0, paused: false, items: []};
    } else if (path.includes("/chat/sessions/") && path.endsWith("/task-plans")) {
      body = {plans: [], directives: []};
    } else if (path.includes("/chat/sessions/") && path.endsWith("/state")) {
      body = {schema: "nebula.session-state/v1", session_id: path.split("/").at(-2), revision: 1,
        turn_id: null, harness_turn_id: null, execution: "idle", busy: false, detail: "",
        connection: "connected", actions: [], pending: [], decisions: []};
    } else if (path.includes("/chat/sessions/") && path.endsWith("/goal")) {
      responseStatus = 404;
      body = { detail: "Goal not found" };
    } else if (path.includes("/chat/sessions/") && path.endsWith("/catch-up")) {
      body = {initialized: true, revision: 0, through_at: entity.updated_at, items: [], pending: [], truncated: false};
    } else if (path.endsWith("/health")) {
      body = {
        status: "ok",
        version: "3.0.0",
        mode: "local",
        runner: "ready",
        human_pty: "unavailable",
        container_terminal: "configured",
        diagnostics: {
          writable: true,
          degraded: false,
          browser_event_ingress: "enabled",
        },
      };
    } else if (path.endsWith("/credentials/vault")) {
      // A healthy host keyring. Without this branch the catch-all answers an
      // array, which reads as an unavailable vault and silently downgrades
      // every credential dialog to session-only storage.
      body = { state: "available" };
    } else if (path.endsWith("/host-cpu-budget")) {
      body = {host_id: "preview-host", host_name: "Preview host", revision: 1, enabled: false,
        cpu_limit: null, cpu_capacity: 4, automatic_cpu_limit: 2, effective_cpu_limit: 2,
        applied_cpu_limit: null, apply_state: "inactive", capacity_clamped: false,
        activation_supported: true, activation_unavailable_reason: null, executor_scope: "report-pdfs",
        executor_state: "disabled", worker_count: 0, active_jobs: 0, queued_jobs: 0, maximum_worker_cpus: 4,
        detail: "Background PDF workers are disabled."};
    } else if (path.endsWith("/host-pressure")) {
      // Settings > Setup renders host admission thresholds. Without this
      // branch the catch-all array crashes the whole Settings workspace.
      const thresholds = {cpu: 0.8, memory: 0.8, load: 0.8, io: 0.8};
      body = {host_id: "preview-host", host_name: "Preview host", revision: 1,
        saved_thresholds: thresholds, effective_thresholds: thresholds,
        readings: {cpu: 0.12, memory: 0.34, load: 0.1, io: 0}, waiting: false,
        pressure_metric: null, reason: null, sample: {load_average_ratio: 0.1, host_io_pressure_ratio: 0},
        concurrency: {provider_limit: 60, background_limit: 58, active: 0, active_background: 0}};
    } else if (path.includes("/memory-budgets/host-commands")) {
      body = {settings: {revision: 1, running_at_once: 8}, running_count: 0, running: [], queued: []};
    } else if (path.endsWith("/memory-budgets/jobs")) {
      body = {items: [], at_limit: false, display_limit: 50};
    } else if (path.endsWith("/memory-budgets")) {
      // Advanced > Usage renders memory budgets; a catch-all array has no
      // capabilities list and crashes the Settings workspace.
      const gib = 1024 ** 3;
      body = {revision: 1,
        policy: {default_job: {max_bytes: 2 * gib, high_bytes: null, swap_bytes: 0}, aggregate_bytes: 12 * gib,
          reserve_bytes: 2 * gib, environment_defaults: {}, profile_overrides: {}},
        administrator_limits: {capacity_bytes: 16 * gib, maximum_job_bytes: 8 * gib, maximum_aggregate_bytes: 14 * gib,
          minimum_reserve_bytes: 2 * gib, maximum_swap_bytes: 2 * gib},
        capabilities: [], profiles: [], reserved_bytes: 0, available_bytes: 12 * gib, effective_aggregate_bytes: 12 * gib,
        held_jobs: 0, queued_jobs: 0, application_state: "unavailable",
        detail: "Policy saved. No runner has verified enforcement."};
    } else if (path.endsWith("/diagnostics/settings")) {
      body = {
        schema: "nebula.diagnostics-settings/v1",
        global_level: "error",
        feature_levels: {},
      };
    } else if (path.endsWith("/diagnostics/files")) {
      body = {
        files: [{ name: "chat.log", size_bytes: 2048, modified_at: "2026-07-14T12:00:00Z" }],
        health: {
          schema: "nebula.diagnostics-status/v1",
          writable: true,
          degraded: false,
          global_level: "error",
          feature_levels: {},
          disk_usage_bytes: 2048,
          dropped_record_count: 0,
        },
      };
    } else if (path.endsWith("/diagnostics/errors")) {
      body = { errors: [{
        schema: "nebula.diagnostic/v1",
        timestamp: "2026-07-14T12:00:00Z",
        sequence: 12,
        level: "ERROR",
        feature: "chat",
        source: "core",
        event_code: "chat.stream.failed",
        message: "The assistant response stream stopped unexpectedly.",
        safe_failure_cause: "The configured model provider stopped the stream.",
        stage: "stream",
        outcome: "failure",
        retryable: true,
        error_id: "err_preview_123",
        request_id: "req_preview_123",
        exception_type: "ProviderError",
        stack_frames: [{ module: "chat", function: "stream", line: 42 }],
        metadata: { component: "response_stream", provider: "local" },
      }] };
    } else if (path.endsWith("/auth/devices")) {
      body = [];
    } else if (path.endsWith("/auth/pairings")) {
      body = {
        secret: "preview-single-use-secret",
        confirmation_code: "123456",
        expires_at: "2026-07-14T12:05:00Z",
      };
    } else if (path.endsWith("/handoffs/handoff-preview")) {
      body = {
        envelope: {
          ...entity,
          id: "handoff-preview",
          engagement_id: "scratch-project",
          source_refs: [{ project_id: "scratch-project", kind: "evidence", id: "evidence-preview", revision: 1 }],
          action_id: "ask_nebula",
          target_ref: null,
          origin_device_id: "paired-mac",
          source_hashes: { "evidence:evidence-preview": "a".repeat(64) },
          source_labels: { "evidence:evidence-preview": "Selected request text" },
          transient: true,
          status: "pending",
          expires_at: "2026-07-15T12:00:00Z",
          consumed_at: null,
          consumed_by_device_id: null,
        },
        sources: [{
          ref: { project_id: "scratch-project", kind: "evidence", id: "evidence-preview", revision: 1 },
          state: "origin_required",
          label: "Selected request text",
        }],
        recovery: "resume_origin",
      };
    } else if (path.endsWith("/setup/status") || path.endsWith("/setup/runtime/refresh")) {
      body = {
        core: { status: "ready", detail: null },
        scratch_project_id: "scratch-project",
        terminal: {
          status: "ready",
          runner_profile_id: "local",
          candidates: [{
            candidate_id: `fixed:${"a".repeat(32)}`,
            runner_profile_id: "local",
            source: "detected",
            name: "Local Podman",
            runtime: "podman",
            executable: "/usr/bin/podman",
            context: null,
            platform: "linux/amd64",
            isolation: "rootless",
            healthy: true,
            detail: "Verified fixed-path local runtime.",
          }],
          image_preparation: {
            phase: "ready",
            operation_id: null,
            project_id: "scratch-project",
            progress_percent: 100,
            progress_indeterminate: false,
            can_cancel: false,
            can_retry: false,
            image_digest: runtime.image_digest,
            started_at: "2026-07-12T09:59:00Z",
            completed_at: "2026-07-12T10:00:00Z",
            detail: "Cached workstation image verified.",
          },
          detail: "Verified fixed-path local runtime.",
        },
        assistant: { status: "needs_model", provider_profile_id: null, detail: "Optional model connection not configured." },
      };
    } else if (path.endsWith("/workspace-folders")) {
      if (request.method() === "POST") {
        const create = request.postDataJSON() as { parent_path: string; name: string };
        responseStatus = 201;
        body = { path: `${create.parent_path}/${create.name}`, parent: create.parent_path, directories: [], truncated: false };
      } else {
        const requested = url.searchParams.get("path") ?? "/home/agent";
        const offset = Number(url.searchParams.get("offset") ?? "0");
        const filter = url.searchParams.get("filter")?.toLocaleLowerCase() ?? "";
        const firstPageDirectories = [{
          name: "a-very-long-project-folder-name-that-must-not-expand-the-dialog",
          path: "/home/agent/a-very-long-project-folder-name-that-must-not-expand-the-dialog",
        }];
        const nextPageDirectories = [{
          name: "z-folder-loaded-from-the-next-page",
          path: "/home/agent/z-folder-loaded-from-the-next-page",
        }];
        const filteredDirectories = [...firstPageDirectories, ...nextPageDirectories]
          .filter(directory => directory.name.toLocaleLowerCase().includes(filter));
        body = {
          path: requested,
          parent: requested === "/home/agent" ? "/home" : "/home/agent",
          directories: requested !== "/home/agent" ? [] : filter ? filteredDirectories : offset === 0 ? firstPageDirectories : nextPageDirectories,
          truncated: requested === "/home/agent" && !filter && offset === 0,
          next_offset: requested === "/home/agent" && !filter && offset === 0 ? 1 : null,
        };
      }
    } else if (path.endsWith("/engagements/scratch-project/automation-policy")) {
      body = {
        ...entity,
        id: "automation-policy-scratch",
        engagement_id: "scratch-project",
        approval_policy: "on_boundary",
        network_enabled: false,
        runner_profile_id: "local",
        vpn_profile_id: null,
        max_timeout_ms: 300000,
        ...(request.method() === "PUT" ? request.postDataJSON() as Record<string, unknown> : {}),
      };
    } else if (path.endsWith("/engagements/scratch-project/scope")) {
      body = {
        ...entity,
        id: "scope-scratch",
        engagement_id: "scratch-project",
        allowed_cidrs: [],
        allowed_domains: ["example.com"],
        allowed_urls: [],
        allowed_ports: [443],
        allow_all_targets: false,
        not_before: null,
        not_after: null,
        prohibited_actions: [],
        local_only: true,
        max_concurrency: 1,
        grants: [],
        revision: 3,
      };
    } else if (path.endsWith("/engagements/scratch-project/browser-workspace")) {
      body = {
        identities: [{ ...entity, id: "browser-identity-preview", engagement_id: "scratch-project", name: "Default identity", description: "Project-isolated preview profile", color: "#7c6cff", storage_partition: "browser-00000000-0000-0000-0000-000000000000", ephemeral: false, is_default: true, revoked_at: null, metadata: {} }],
        sessions: [{ ...entity, id: "browser-session-preview", engagement_id: "scratch-project", name: "Research session", identity_id: "browser-identity-preview", status: "active", capture_mode: "headers", proxy_enabled: false, tabs: [], active_tab_id: null, upstream_proxy_enabled: false, upstream_proxy_url: null, interception_enabled: false, device_owner: null, last_seen_at: entity.updated_at, metadata: {} }],
        traffic: [],
        frames: [],
        actions: [],
        handoffs: [],
      };
    } else if (path.endsWith("/engagements/scratch-project/browser-research")) {
      body = {
        site_nodes: [],
        crawl_jobs: [],
        intercepts: [],
        repeater_tabs: [{
          ...entity,
          id: "repeater-preview",
          engagement_id: "scratch-project",
          session_id: "browser-session-preview",
          identity_id: "browser-identity-preview",
          name: "Profile lookup",
          group: "Ungrouped",
          notes: "",
          protocol: "http",
          method: "GET",
          url: "https://example.com/profile",
          headers: [["Accept", "application/json"]],
          body_template: "",
          history_exchange_ids: ["repeater-result-preview"],
          evidence_ids: [],
          state: "ready",
          request_count: 1,
          error: null,
        }],
        repeater_results: [{
          ...entity,
          id: "repeater-result-preview",
          engagement_id: "scratch-project",
          tab_id: "repeater-preview",
          sequence: 0,
          exchange_id: null,
          status_code: 200,
          response_headers: [["content-type", "application/json"]],
          response_bytes: 128,
          duration_ms: 18,
          response_body_artifact_id: null,
          error: null,
        }],
        token_analyses: [],
      };
    } else if (path.endsWith("/browser-sessions/browser-session-preview/tabs") && request.method() === "PUT") {
      const update = request.postDataJSON() as { tabs: unknown[]; active_tab_id: string | null; device_owner: string };
      body = { ...entity, revision: 2, id: "browser-session-preview", engagement_id: "scratch-project", name: "Research session", identity_id: "browser-identity-preview", status: "active", capture_mode: "headers", proxy_enabled: false, tabs: update.tabs, active_tab_id: update.active_tab_id, upstream_proxy_enabled: false, upstream_proxy_url: null, interception_enabled: false, device_owner: update.device_owner, last_seen_at: entity.updated_at, metadata: {} };
    } else if (path.endsWith("/engagements")) {
      body = [{
        ...entity,
        id: "scratch-project",
        name: "Scratch Project",
        description: "A local workspace ready for terminal testing.",
        status: "active",
        tags: [],
        metadata: { created_by: "system:bootstrap", bootstrap_kind: "scratch_project_v1" },
      }];
    } else if (path.endsWith("/storage")) {
      body = { sources: [], devices: [], volumes: [], incidents: [], actions: [], dispatches: [] };
    } else if (path.endsWith("/container-terminal/public-ip")) {
      body = { address: "203.0.113.42", observed_at: "2026-09-04T10:40:00Z", stale: false };
    } else if (path.endsWith("/container-terminal/capabilities")) {
      body = {
        engagement_id: "scratch-project",
        ready: true,
        source_image: runtime.source_image,
        installed_packages: runtime.installed_packages,
        workspace: "/workspace",
        network,
        security,
        limits,
        idle_timeout_seconds: 1800,
        fresh_container: true,
        detail: null,
      };
    } else if (path.endsWith("/container-terminal/preflight") && request.method() === "POST") {
      body = {
        allowed: true,
        detail: "Request is confined to the Scratch Project workspace.",
        runtime,
        network,
        security,
        limits,
        workspace: "/workspace",
        policy_rule: "human_terminal_unrestricted",
        preview_fingerprint: "d".repeat(64),
        preview_token: "preview.signed",
        expires_at: "2026-07-13T21:00:00Z",
        idle_timeout_seconds: 1800,
        fresh_container: true,
      };
    } else if (path.endsWith("/container-terminals/recover") && request.method() === "POST") {
      body = { sessions: [] };
    } else if (path.endsWith("/container-terminal/recover") && request.method() === "POST") {
      body = { active: false };
    } else if (path.endsWith("/container-terminal/capacity")) {
      body = { active_sessions: 1, available_sessions: 31, max_active_sessions: 32 };
    } else if (path.endsWith("/container-terminal/sessions") && request.method() === "POST") {
      body = {
        session_id: "terminal-preview",
        websocket_ticket: "preview-one-use-ticket",
        ticket_expires_at: "2026-07-13T21:00:00Z",
        websocket_path: "/api/v1/container-terminals/terminal-preview/ws",
        reconnect_grace_seconds: 600,
        replay_max_bytes: 1_048_576,
        last_sequence: 0,
      };
    } else if (path.endsWith("/evidence/upload") && request.method() === "POST") {
      const upload = request.postDataJSON() as { title?: string; evidence_type?: string; metadata?: Record<string, unknown> };
      body = {
        ...entity,
        id: "terminal-screenshot-evidence",
        engagement_id: "scratch-project",
        evidence_type: upload.evidence_type ?? "terminal-screenshot",
        title: upload.title ?? "Terminal screenshot",
        description: "Immutable capture of the visible Nebula terminal viewport.",
        artifact_id: "terminal-screenshot-artifact",
        finding_id: null,
        execution_id: null,
        asset_ids: [],
        sha256: "e".repeat(64),
        captured_at: "2026-07-13T20:00:00Z",
        captured_by: null,
        source_version: "terminal-viewport-v1",
        metadata: upload.metadata ?? {},
      };
    } else if (path.endsWith("/provider-catalog")) {
      body = [{
        flavor: "vllm",
        adapter: "openai_compatible",
        display_name: "Local vLLM",
        local: true,
        default_base_url: "http://127.0.0.1:8000/v1",
        suggested_key_env: null,
        support_tier: "native",
        notes: "Models are discovered from the selected local runtime.",
      }];
    } else if (path.endsWith("/providers/discover-local")) {
      body = [];
    } else if (path.endsWith("/terminal/commands/status")) {
      body = {
        engagement_id: "scratch-project",
        enabled: true,
        capture_mode: "selected_tools",
        record_count: 0,
        recorded_output_count: 0,
        metadata_only_count: 0,
        classification_failure_count: 0,
        degraded_count: 0,
        truncated_count: 0,
        audit_gap_count: 0,
        captured_output_bytes: 0,
        retention_days: 90,
        max_records: 10_000,
        oldest_recorded_at: null,
        newest_recorded_at: null,
      };
    } else if (path.endsWith("/terminal/commands")) {
      body = { records: [], total: 0, offset: 0, limit: 100, next_offset: null };
    } else if (path.endsWith("/terminal/recording-tools")) {
      body = {
        engagement_id: "scratch-project",
        inventory_status: "verified",
        runtime_image_digest: runtime.image_digest,
        manifest_sha256: "f".repeat(64),
        default_tools: ["nmap", "nikto"],
        custom_tools: [],
        disabled_tools: [],
        effective_tools: ["nmap", "nikto"],
        revision: 1,
        updated_at: entity.updated_at,
      };
    } else if (path.endsWith("/workspace/reset-status")) {
      body = {
        engagement_id: "scratch-project",
        can_reset: true,
        active_terminal_count: 0,
        active_execution_count: 0,
        reason_code: null,
        detail: "No active terminal or reviewed execution is using the workspace.",
      };
    } else if (path.endsWith("/workspace/source-control/diff")) {
      body = {
        engagement_id: "scratch-project",
        path: "scanner.py",
        staged: false,
        text: "@@ -1 +1 @@\n-return 'old'\n+return 'changed'",
        truncated: false,
        head: "abcdef123456",
      };
    } else if (path.endsWith("/workspace/source-control")) {
      body = {
        engagement_id: "scratch-project",
        state: "ready",
        branch: "research/mock",
        head: "abcdef123456",
        files: [{
          path: "scanner.py",
          index_status: "unmodified",
          worktree_status: "modified",
          original_path: null,
        }],
        truncated: false,
        detail: "1 changed path.",
      };
    } else if (path.endsWith("/workspace/tasks")) {
      body = {
        engagement_id: "scratch-project",
        tasks: [
          { id: "a".repeat(64), label: "Inspect Python", command: "python --version", kind: "test", source: ".vscode/tasks.json", detail: "VS Code process task", supported: true, unsupported_reason: null },
          { id: "b".repeat(64), label: "Extension-owned task", command: ":", kind: "custom", source: ".vscode/tasks.json", detail: "VS Code task", supported: false, unsupported_reason: "Task type 'npm' requires a VS Code extension and is not executed by Nebula." },
        ],
        scanned_entries: 4,
        truncated: false,
      };
    } else if (path.endsWith("/workspace/debug-configurations")) {
      body = {
        engagement_id: "scratch-project",
        active_path: "scanner.py",
        configurations: [],
        truncated: false,
      };
    } else if (path.endsWith("/workspace")) {
      body = {
        engagement_id: "scratch-project",
        path: "",
        entries: [],
        offset: 0,
        next_offset: null,
        total: 0,
      };
    }
    await route.fulfill({
      status: responseStatus,
      contentType: "application/json",
      body: JSON.stringify(body),
    });
  });
}

/** Saved conversations expose the reloadable context drawer from the composer. */
async function openSessionDetails(page: Page) {
  await page.getByRole("button", { name: /^Open context details/ }).click();
}

async function installDetailsConversation(page: Page) {
  const session = { ...entity, id: "details-chat", engagement_id: "scratch-project", title: "Saved details conversation", backend: "provider", metadata: {} };
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [session] });
    if (path.endsWith("/chat-sessions/details-chat")) return route.fulfill({ json: session });
    if (path.endsWith("/chat/sessions/details-chat/messages")) return route.fulfill({ json: [] });
    if (path.endsWith("/chat/sessions/details-chat/pending-turn")) return route.fulfill({ json: null });
    return route.fallback();
  });
}

async function installButlerSession(page: Page, providerId: string, model: string, sessionId: string) {
  const session = { ...entity, id: sessionId, engagement_id: "scratch-project", title: "Butler", backend: "provider", provider_profile_id: providerId, model, metadata: { control_assistant: true } };
  await page.route("**/api/v1/chat/control-assistant/session**", route => route.fulfill({ json: session }));
  await page.route(`**/api/v1/chat-sessions/${sessionId}/assistant-config`, route => route.fulfill({ json: {
    session_id: sessionId, revision: 1, settings: { backend: "provider", profile_id: providerId, model, tools_enabled: true },
  } }));
  await page.route(`**/api/v1/chat/sessions/${sessionId}/messages**`, route => route.fulfill({ json: [] }));
  await page.route(`**/api/v1/chat/sessions/${sessionId}/pending-turn`, route => route.fulfill({ json: null }));
}

async function openWorkspace(page: Page, route: string, heading: string) {
  if (page.url() === "about:blank") {
    await page.goto(route);
  } else {
    await page.evaluate((nextRoute) => {
      const previous = location.href;
      const next = new URL(nextRoute, location.origin);
      history.pushState({}, "", `${next.pathname}${next.search}${next.hash}`);
      dispatchEvent(new PopStateEvent("popstate"));
      if (new URL(previous).hash !== next.hash) {
        dispatchEvent(new HashChangeEvent("hashchange", { oldURL: previous, newURL: next.href }));
      }
    }, route);
  }
  const target = new URL(route, "http://fixture.test");
  const canonicalSurface = ({ "/": "workbench", "/findings": "findings", "/reports": "reports" } as Record<string, string>)[target.pathname];
  await expect.poll(async () => {
    const current = await page.evaluate(() => `${location.pathname}${location.search}${location.hash}`);
    if (current === route) return true;
    const currentUrl = new URL(current, "http://fixture.test");
    if (target.pathname === "/project") {
      const view = target.searchParams.get("view");
      const canonicalProjectPath = view && ["assets", "evidence", "sources"].includes(view)
        ? new RegExp(`^/projects/[^/]+/${view}$`)
        : /^\/projects\/[^/]+$/;
      return canonicalProjectPath.test(currentUrl.pathname) && currentUrl.hash === target.hash;
    }
    return Boolean(canonicalSurface)
      && new RegExp(`^/projects/[^/]+/${canonicalSurface}$`).test(currentUrl.pathname)
      && currentUrl.search === target.search
      && currentUrl.hash === target.hash;
  }).toBe(true);
  if (heading === "Workbench") {
    if ((page.viewportSize()?.width ?? 1_000) <= 760) {
      await expect(page.getByRole("navigation", { name: "Mobile operator navigation" })).toBeVisible({ timeout: 15_000 });
    } else {
      await expect(page.getByRole("tab", { name: "Terminal", exact: true })).toBeVisible({ timeout: 15_000 });
    }
    await expect(page.getByText("Start in Terminal, edit shared code, browse a target, ask the assistant, or open your project files.")).toHaveCount(0);
  } else {
    await expect(page.getByRole("heading", { name: heading, exact: true })).toBeVisible({ timeout: 15_000 });
  }
  await expect(page.locator("#nebula-boot")).toHaveCount(0);
  await expect(page.getByText("Interface preview")).toHaveCount(0);
  await expect(page.getByText(/Jordan|Acme/i)).toHaveCount(0);
  if (route === "/") {
    const liveTerminal = page.locator(".container-terminal-live");
    await expect(liveTerminal).toBeVisible({ timeout: 20_000 });
    await expect(page.locator(".terminal-connection-status")).toHaveAttribute("title", "Connected");
    await expect(page.getByRole("button", { name: "Screenshot" })).toBeVisible();
  }
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(120);
}

async function setTheme(page: Page, theme: "light" | "dark" | "zero-dark" | "studio-dark" | "quiet-lens") {
  await page.evaluate((value) => {
    const oldValue = localStorage.getItem("nebula.theme");
    localStorage.setItem("nebula.theme", value);
    dispatchEvent(new StorageEvent("storage", { key: "nebula.theme", oldValue, newValue: value }));
  }, theme);
  await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
}

async function setInitialZeroDark(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme.paletteVersion", "2");
    localStorage.setItem("nebula.theme", "zero-dark");
  });
}

async function findPathologicalText(page: Page) {
  return page.locator(".page").evaluateAll((roots) => {
    const issues: string[] = [];
    const candidates = roots.flatMap((root) => [...root.querySelectorAll<HTMLElement>("h1, h2, h3, p, strong, small, dd")]);
    for (const element of candidates) {
      const style = getComputedStyle(element);
      const rect = element.getBoundingClientRect();
      const text = element.textContent?.replace(/\s+/g, " ").trim() ?? "";
      if (!text || text.length < 18 || rect.width <= 0 || rect.height <= 0 || style.visibility === "hidden") continue;
      const lineHeight = Number.parseFloat(style.lineHeight) || Number.parseFloat(style.fontSize) * 1.2;
      if (rect.width < 64 && rect.height > lineHeight * 3.25) {
        issues.push(`${element.tagName.toLowerCase()}.${element.className}: ${Math.round(rect.width)}x${Math.round(rect.height)} "${text.slice(0, 72)}"`);
        continue;
      }
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      let textNode = walker.nextNode() as Text | null;
      while (textNode) {
        const value = textNode.data;
        for (const match of value.matchAll(/[A-Za-z]{8,}/g)) {
          const range = document.createRange();
          range.setStart(textNode, match.index ?? 0);
          range.setEnd(textNode, (match.index ?? 0) + match[0].length);
          const lineTops = new Set([...range.getClientRects()].filter((box) => box.width > 0).map((box) => Math.round(box.top)));
          if (lineTops.size > 2) {
            issues.push(`${element.tagName.toLowerCase()}.${element.className}: word "${match[0]}" split across ${lineTops.size} lines`);
            break;
          }
        }
        textNode = walker.nextNode() as Text | null;
      }
    }
    return issues;
  });
}

reloadTest("assistant upgrade uses the configured harness default for new chats", async ({ page }) => {
  await page.route(/\/api\/v1\/harnesses(?:\?|$)/, async route => route.fulfill({ json: [{
    ...entity, id: "configured-harness", name: "Configured harness", kind: "codex_app_server",
    connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session",
    enabled: true, default_model: "configured-model", privacy: { local_only: true, permits_sensitive_data: true },
    capabilities: { models: ["first-discovered", "configured-model"], checked_at: entity.updated_at, authentication_state: "verified" },
  }] }));
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await expect(page.locator(".chat-composer footer")).toContainText("configured-model");
  await page.reload();
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await expect(page.locator(".chat-composer footer")).toContainText("configured-model");
});

test("assistant upgrade copies saved code with the HTTP clipboard fallback", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    // Observe after the document copy handler, before the browser clears event data.
    window.addEventListener("copy", event => {
      (globalThis as typeof globalThis & { __copiedCode?: string }).__copiedCode = event.clipboardData?.getData("text/plain");
    });
  });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "copy-chat", engagement_id: "scratch-project", title: "Copy regression", backend: "provider", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/copy-chat/messages")) {
      await route.fulfill({ json: [{ ...entity, id: "copy-message", engagement_id: "scratch-project", session_id: "copy-chat", sequence: 1, role: "assistant", content: "```python\nprint('λ')\n```", citations: [], metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/copy-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=copy-chat", "Workbench");
  const copy = page.getByRole("button", { name: "Copy exact code" });
  await copy.click();
  await expect(page.getByRole("status").filter({ hasText: "Copied exact source" })).toHaveText("Copied exact source");
  await expect.poll(() => page.evaluate(() => (globalThis as typeof globalThis & { __copiedCode?: string }).__copiedCode)).toBe("print('λ')\n");
  await expect(page.locator("textarea[readonly]")).toHaveCount(0);
});

reloadTest("assistant upgrade links open workspace files and websites in the matching right pane", async ({ page }) => {
  let openedUrl = "about:blank";
  const linkedNavigations: string[] = [];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{ ...entity, id: "link-chat", engagement_id: "scratch-project", title: "Linked files", backend: "provider", metadata: {} }] });
    if (path.endsWith("/chat/sessions/link-chat/messages")) return route.fulfill({ json: [{ ...entity, id: "link-message", engagement_id: "scratch-project", session_id: "link-chat", sequence: 1, role: "assistant", content: "[Open file](/workspace/notes/review.md#L2) · [Open site](https://example.test/review) · [Outside](/tmp/secret)", citations: [], metadata: {} }] });
    if (path.endsWith("/chat/sessions/link-chat/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith("/workspace/download")) return route.fulfill({ contentType: "text/plain", body: "first line\nsecond line\n" });
    if (path.endsWith("/browser-companion")) return route.fulfill({ json: { session_id: "link-browser", tabs: [{ id: "link-tab", url: openedUrl, title: "Linked page" }] } });
    if (path.endsWith("/browser-companion/link-browser/linked-navigation")) {
      const request = route.request().postDataJSON() as { tab_id: string; url: string };
      expect(request.tab_id).toBe("link-tab");
      linkedNavigations.push(request.url);
      openedUrl = request.url;
      return route.fulfill({ json: { url: openedUrl, title: "Linked page", text: "Preview", page_revision: "link-revision", captured_at: "2026-10-12T12:00:00Z", elements: [] } });
    }
    if (path.endsWith("/browser-companion/link-browser/operations")) return route.fulfill({ json: { tabs: [{ id: "link-tab", url: openedUrl, title: "Linked page" }] } });
    if (path.includes("/browser-companion/link-browser/")) return route.fulfill({ json: path.endsWith("/actions") || path.endsWith("/credentials") || path.endsWith("/files") ? [] : { paused: true } });
    return route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=link-chat", "Workbench");
  const reply = page.locator(".chat-message.assistant .assistant-markdown");
  await reply.getByRole("link", { name: "Open file" }).click();
  const code = page.getByRole("region", { name: "Code 1 beside chat" });
  await expect(code).toBeVisible();
  await expect(code.getByRole("tab", { name: "Code 1" })).toHaveAttribute("aria-selected", "true");
  await expect(code.getByRole("navigation", { name: "Active file path" })).toContainText("review.md");
  await expect(code.locator(".code-editor-panel")).toContainText("second line");
  const splitBounds = await code.evaluate(element => {
    const bounds = element.getBoundingClientRect();
    return [bounds.left, bounds.top, bounds.width, bounds.height].map(Math.round);
  });
  const expandCode = code.getByRole("button", { name: "Expand Code 1 to full screen" });
  expectTouchTarget((await expandCode.boundingBox())?.width, "Expand Code 1");
  expectTouchTarget((await expandCode.boundingBox())?.height, "Expand Code 1");
  await expandCode.click();
  const expandedCode = page.getByRole("dialog", { name: "Code 1 full screen" });
  await expect(expandedCode).toBeVisible();
  await expect(expandedCode.getByRole("navigation", { name: "Active file path" })).toContainText("review.md");
  const fillsViewport = () => expandedCode.evaluate(element => {
    const bounds = element.getBoundingClientRect();
    return Math.abs(bounds.left) <= 1 && Math.abs(bounds.top) <= 1
      && Math.abs(bounds.width - window.innerWidth) <= 1 && Math.abs(bounds.height - window.innerHeight) <= 1;
  });
  await expect.poll(fillsViewport).toBe(true);
  expect((await new AxeBuilder({ page }).include("#side-tool-panel > .side-chat-header").analyze()).violations).toEqual([]);
  await expandedCode.getByRole("button", { name: "Restore Code 1 to split view" }).click();
  await expect(code).toBeVisible();
  await expect.poll(() => code.evaluate(element => {
    const bounds = element.getBoundingClientRect();
    return [bounds.left, bounds.top, bounds.width, bounds.height].map(Math.round);
  })).toEqual(splitBounds);
  const portraitViewport = page.viewportSize();
  if (portraitViewport && portraitViewport.width <= 430) {
    await page.setViewportSize({ width: 844, height: 390 });
    await code.getByRole("button", { name: "Expand Code 1 to full screen" }).click();
    await expect.poll(fillsViewport).toBe(true);
    await expandedCode.getByRole("button", { name: "Restore Code 1 to split view" }).click();
    await expect(code).toBeVisible();
    await page.setViewportSize(portraitViewport);
  }
  await code.getByRole("button", { name: "Expand Code 1 to full screen" }).click();
  await page.keyboard.press("Escape");
  await expect(code).toBeVisible();
  await expect(code.getByRole("button", { name: "Expand Code 1 to full screen" })).toBeFocused();
  await page.reload();
  await expect(code.getByRole("navigation", { name: "Active file path" })).toContainText("review.md");
  await code.getByRole("button", { name: "Close Code 1 tab" }).click();
  await expect(reply.getByRole("link", { name: "Open site" })).toBeVisible();
  expect(await reply.getByText("Outside").evaluate(element => element.closest("a")?.getAttribute("href"))).toBeNull();
  await reply.getByRole("link", { name: "Open site" }).click();
  const browser = page.getByRole("region", { name: "Browser 1 beside chat" });
  await expect(browser).toBeVisible();
  await expect(browser.getByRole("textbox", { name: "Browser address" })).toHaveValue("https://example.test/review");
  expect(linkedNavigations).toEqual(["https://example.test/review"]);
  await page.reload();
  await expect(browser.getByRole("textbox", { name: "Browser address" })).toHaveValue("https://example.test/review");
  expect(linkedNavigations).toHaveLength(1);
  await browser.getByRole("button", { name: "Close Browser 1 tab" }).click();
  await reply.getByRole("link", { name: "Open site" }).click();
  await expect.poll(() => linkedNavigations.length).toBe(2);
});

reloadTest("assistant upgrade recovers failed workspace catalogs and mission replay without double counting", async ({ page }) => {
  const requests = { library: 0, harnesses: 0, runs: 0 };
  const blocked = { library: true, harnesses: true, runs: true };
  await page.addInitScript(() => {
    class ReplaySocket extends EventTarget {
      constructor(url: string | URL) {
        super();
        if (!String(url).includes("/runs/")) return;
        setTimeout(() => {
          this.dispatchEvent(new Event("open"));
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ kind: "event", event: {
            id: "prior-completion", run_id: "recovered-run", sequence: 1, event_type: "task.completed",
            occurred_at: "2026-07-12T10:00:00Z", payload: { summary: "Earlier completed work" },
          } }) }));
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ kind: "replay_complete", after_sequence: 1 }) }));
        }, 10);
      }
      close() { this.dispatchEvent(new CloseEvent("close", { code: 1000 })); }
    }
    Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: ReplaySocket });
  });
  await page.route("**/api/v1/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    const endpoint = pathname.endsWith("/library/items") ? "library" : pathname.split("/").at(-1);
    if (endpoint === "library" || endpoint === "harnesses" || endpoint === "runs") {
      requests[endpoint]++;
      if (blocked[endpoint]) return route.fulfill({ status: 503, json: { detail: "Temporary catalog failure" } });
      if (endpoint === "runs") return route.fulfill({ json: [{ ...entity, id: "recovered-run", engagement_id: "scratch-project", objective: "Saved progress", status: "running", metadata: { name: "Recovered mission", completed_tasks: 2, total_tasks: 5 } }] });
    }
    await route.fallback();
  });
  await openWorkspace(page, "/?view=missions&mission=recovered-run", "Workbench");
  const libraryAttempts = requests.library;
  blocked.library = false;
  await page.getByRole("button", { name: "Retry Library", exact: true }).click();
  await expect.poll(() => requests.library).toBeGreaterThan(libraryAttempts);
  await expect(page.getByRole("button", { name: "Retry Library", exact: true })).toHaveCount(0);
  const harnessAttempts = requests.harnesses;
  blocked.harnesses = false;
  await page.getByRole("button", { name: "Retry Harnesses", exact: true }).click();
  await expect.poll(() => requests.harnesses).toBeGreaterThan(harnessAttempts);
  blocked.runs = false;
  await page.getByRole("button", { name: "Retry Activity", exact: true }).click();
  await expect(page.getByRole("navigation", { name: "Mission history" }).getByText("Recovered mission")).toBeVisible();
  await expect(page.locator(".mission-hero-progress")).toContainText("2complete");
  await expect(page.getByText("Earlier completed work", { exact: true }).first()).toBeVisible();
  await page.reload();
  await expect(page.locator(".mission-hero-progress")).toContainText("2complete");
  await expect(page.getByText("Earlier completed work", { exact: true }).first()).toBeVisible();
});

test.beforeEach(async ({ page }, testInfo) => {
  await installTruthfulCore(page);
  if (testInfo.title !== firstRunThemeTest) {
    await page.addInitScript(() => {
      if (localStorage.getItem("nebula.theme") === null) localStorage.setItem("nebula.theme", "zero-dark");
    });
  }
});

test("stabilization Workbench keeps Automate task clear at a crowded desktop width", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "This checks the crowded desktop shell.");
  await page.setViewportSize({ width: 1586, height: 900 });
  await page.goto("/?view=missions");
  const header = page.locator(".top-bar");
  const action = page.getByRole("region", { name: "Mission controls" }).getByRole("button", { name: "Automate task" });
  await expect(action).toBeVisible();
  const [headerBox, actionBox, navBox] = await Promise.all([
    header.boundingBox(),
    action.boundingBox(),
    header.getByRole("tablist", { name: "Workbench views" }).boundingBox(),
  ]);
  expect(headerBox && actionBox && navBox).toBeTruthy();
  expect(actionBox!.y).toBeGreaterThanOrEqual(navBox!.y + navBox!.height - 1);
  expect(actionBox!.x + actionBox!.width).toBeLessThanOrEqual(headerBox!.x + headerBox!.width);
  const nav = header.getByRole("tablist", { name: "Workbench views" });
  const tools = header.getByRole("button", { name: "Tool assistance" });
  const [navRight, toolsLeft] = await Promise.all([nav.boundingBox(), tools.boundingBox()]);
  expect(navRight && toolsLeft).toBeTruthy();
  expect(navRight!.x + navRight!.width).toBeLessThanOrEqual(toolsLeft!.x + 1);
});

test("stabilization Coding keeps Save and reviewed actions discoverable", async ({ page }) => {
  await page.goto("/?view=code");
  await expect(page.locator(".code-editor-panel")).toBeVisible();
  await page.getByRole("button", { name: "New file", exact: true }).first().click();
  await expect(page.getByRole("button", { name: "Save", exact: true })).toBeVisible();
  await expect(page.getByText("Unsaved draft", { exact: true })).toBeVisible();
  const panel = page.locator(".code-editor-panel");
  await expect(panel.getByRole("button", { name: "Review & run" }).filter({ visible: true })).toBeVisible();
  const actions = panel.getByRole("button", { name: "More editor actions" });
  await actions.click();
  const menu = panel.getByRole("group", { name: "Editor actions" });
  await expect(menu.getByRole("button", { name: /Find in file/ })).toBeVisible();
  await expect(menu.getByRole("button", { name: "Ask Nebula" })).toBeVisible();
  await expect(menu.getByRole("button", { name: "Preserve as Evidence" })).toBeVisible();
  await actions.click();
  await expect(menu).toBeHidden();
});

test("browser keeps native bounds and opens scoped live context as a reviewed AI draft", async ({ browser }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Native browser geometry needs one explicit desktop run.");
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 2,
    colorScheme: "dark",
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  await installTruthfulCore(page);
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme", "zero-dark");
    const calls: Array<{ command: string; args: Record<string, unknown> }> = [];
    const callbacks = new Map<number, (value: unknown) => void>();
    const eventHandlers = new Map<string, number>();
    let callbackId = 0;
    const emit = (event: string, payload: unknown) => {
      const handler = eventHandlers.get(event);
      if (handler !== undefined) callbacks.get(handler)?.({ event, id: 1, payload });
    };
    Object.assign(window, { __NEBULA_BROWSER_CALLS__: calls, __NEBULA_BROWSER_EMIT__: emit });
    Object.assign(window, {
      __TAURI_INTERNALS__: {
        invoke: async (command: string, args: Record<string, unknown> = {}) => {
          calls.push({ command, args });
          if (command === "resolve_backend_connection") {
            return { endpoint: `${location.origin}/api/v1`, token: "", protocol: "nebula-sidecar-v1", source: "local" };
          }
          if (command === "desktop_device_id") return "desktop-playwright";
          if (command === "browser_capabilities") {
            return { engine: "Playwright native-bounds mock", projectStorage: "persistent", interceptionProxy: true, http2Capture: true, websocketCapture: true };
          }
          if (command === "plugin:event|listen") {
            eventHandlers.set(String(args.event), Number(args.handler));
            return args.handler;
          }
          if (command === "plugin:event|unlisten") return undefined;
          if (command === "browser_create_tab") {
            queueMicrotask(() => emit("nebula-browser-page", {
              tabId: args.tabId,
              url: args.url,
              state: "loaded",
            }));
          }
          if (command === "browser_capture_context") {
            queueMicrotask(() => emit("nebula-browser-context", {
              requestId: args.requestId,
              tabId: args.tabId,
              state: "ready",
              context: {
                url: "https://example.com/account",
                title: "Mock target account",
                selectedText: "role=analyst",
                text: "Authenticated account portal",
                truncated: false,
                forms: [{
                  method: "POST",
                  action: "https://example.com/profile",
                  fields: [{ name: "display_name", id: "name", type: "text", autocomplete: "name", required: true }],
                }],
                links: [{ text: "Billing", href: "https://example.com/billing" }],
              },
            }));
          }
          return undefined;
        },
        transformCallback: (callback: (value: unknown) => void) => {
          callbackId += 1;
          callbacks.set(callbackId, callback);
          return callbackId;
        },
        unregisterCallback: (id: number) => callbacks.delete(id),
        convertFileSrc: (path: string) => path,
      },
    });
  });
  await openWorkspace(page, "/", "Workbench");
  await page.getByRole("tab", { name: "Project browser", exact: true }).click();
  await page.getByLabel("Browser engine").selectOption("native");
  await page.getByRole("textbox", { name: "Start browsing" }).fill("example.com");
  await page.getByRole("textbox", { name: "Start browsing" }).press("Enter");
  await expect.poll(() => page.evaluate(() => (
    (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string }> })
      .__NEBULA_BROWSER_CALLS__?.some((call) => call.command === "browser_create_tab")
  ))).toBe(true);
  const addressField = page.getByRole("textbox", { name: "Address or search" });
  await addressField.focus();
  await expect(addressField).toBeFocused();
  await expect.poll(() => addressField.evaluate((address) => {
    const addressShell = address.closest("form")!;
    const addressStyle = getComputedStyle(address);
    const addressShellStyle = getComputedStyle(addressShell);
    return {
      borderWidth: addressStyle.borderTopWidth,
      boxShadow: addressStyle.boxShadow,
      outlineStyle: addressStyle.outlineStyle,
      shellBorderWidth: addressShellStyle.borderTopWidth,
      shellBorderColor: addressShellStyle.borderTopColor,
      shellHasFocusWithin: addressShell.matches(":focus-within"),
    };
  })).toEqual({
    borderWidth: "0px",
    boxShadow: "none",
    outlineStyle: "none",
    shellBorderWidth: "1px",
    shellBorderColor: "rgb(104, 168, 255)",
    shellHasFocusWithin: true,
  });

  const geometry = await page.evaluate(() => {
    const toolbar = document.querySelector<HTMLElement>(".browser-toolbar")!;
    const address = document.querySelector<HTMLInputElement>("#browser-address")!;
    const surface = document.querySelector<HTMLElement>(".browser-surface")!;
    const browserPanel = document.querySelector<HTMLElement>(".workbench-browser")!;
    const toolbarRect = toolbar.getBoundingClientRect();
    const addressRect = address.getBoundingClientRect();
    const surfaceRect = surface.getBoundingClientRect();
    const panelRect = browserPanel.getBoundingClientRect();
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const create = calls.find((call) => call.command === "browser_create_tab");
    return {
      toolbar: { top: toolbarRect.top, bottom: toolbarRect.bottom, height: toolbarRect.height },
      address: { top: addressRect.top, bottom: addressRect.bottom, height: addressRect.height },
      surfaceTop: surfaceRect.top,
      panelBottom: panelRect.bottom,
      scope: create?.args.scope,
      bounds: create?.args.bounds as { x: number; y: number; width: number; height: number },
      devicePixelRatio: window.devicePixelRatio,
    };
  });
  expect(geometry.toolbar.height).toBeGreaterThanOrEqual(48);
  expect(geometry.address.top).toBeGreaterThanOrEqual(geometry.toolbar.top);
  expect(geometry.address.bottom).toBeLessThanOrEqual(geometry.toolbar.bottom);
  expect(geometry.surfaceTop).toBeGreaterThanOrEqual(geometry.toolbar.bottom);
  expect(geometry.bounds.y).toBeGreaterThanOrEqual(geometry.toolbar.bottom);
  expect(geometry.bounds.y * geometry.devicePixelRatio).toBe(
    Math.ceil(geometry.toolbar.bottom * geometry.devicePixelRatio),
  );
  expect(geometry.bounds.y + geometry.bounds.height).toBeLessThanOrEqual(geometry.panelBottom + 1);
  expect(geometry.scope).toEqual(expect.objectContaining({revision: 3, allowedDomains: ["example.com"], allowedPorts: [443], allowAllTargets: false}));
  expect(geometry.devicePixelRatio).toBe(2);
  await expect(page.getByText("In scope")).toBeVisible();

  const callsBeforeResearch = await page.evaluate(() => (
    (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<unknown> }).__NEBULA_BROWSER_CALLS__ ?? []
  ).length);
  await page.getByRole("button", { name: "Security research workbench" }).click();
  const securityWorkspace = page.getByRole("complementary", { name: "Security Browser workspace", exact: true });
  await expect(securityWorkspace).toBeVisible();
  const securityResize = securityWorkspace.getByRole("separator", { name: "Resize Security Browser workspace" });
  await expect(securityResize).toBeVisible();
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const boundsCalls = calls.filter((call) => call.command === "browser_set_bounds");
    const bounds = boundsCalls.at(-1)?.args.bounds as { width?: number } | undefined;
    return bounds?.width ?? 0;
  })).toBeLessThan(geometry.bounds.width);
  const narrowedBrowserWidth = await page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const boundsCalls = calls.filter((call) => call.command === "browser_set_bounds");
    const bounds = boundsCalls.at(-1)?.args.bounds as { width?: number } | undefined;
    return bounds?.width ?? 0;
  });
  const initialSecurityWidth = (await securityWorkspace.boundingBox())!.width;
  await securityResize.focus();
  await page.keyboard.press("ArrowRight");
  await expect.poll(async () => (await securityWorkspace.boundingBox())!.width).toBeLessThan(initialSecurityWidth);
  await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.security-browser-workspace.width"))).not.toBeNull();
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const boundsCalls = calls.filter((call) => call.command === "browser_set_bounds");
    const bounds = boundsCalls.at(-1)?.args.bounds as { width?: number } | undefined;
    return bounds?.width ?? 0;
  })).toBeGreaterThan(narrowedBrowserWidth);
  expect(await page.evaluate((start) => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    return calls.slice(start).some((call) => call.command === "browser_set_visible" && call.args.visible === false);
  }, callsBeforeResearch)).toBe(false);
  const nativeVisibility = () => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    return calls.filter((call) => call.command === "browser_set_visible").at(-1)?.args.visible;
  });
  const toggleAssistant = page.getByRole("button", { name: "Assistant", exact: true });
  await toggleAssistant.click();
  await expect.poll(() => page.locator(".workbench-browser").evaluate((element) => element.getBoundingClientRect().width)).toBeLessThan(1100);
  await expect(securityResize).toHaveCount(0);
  await expect(page.locator(".workbench-browser > .browser-surface")).toHaveCSS("visibility", "hidden");
  await expect.poll(nativeVisibility).toBe(false);
  const compactGeometry = await page.evaluate(() => {
    const root = document.querySelector(".workbench-browser")!.getBoundingClientRect();
    const panel = document.querySelector(".browser-research-panel")!.getBoundingClientRect();
    return { root: { left: root.left, right: root.right }, panel: { left: panel.left, right: panel.right } };
  });
  expect(compactGeometry.panel.left).toBeGreaterThanOrEqual(compactGeometry.root.left);
  expect(compactGeometry.panel.right).toBeLessThanOrEqual(compactGeometry.root.right + 1);
  await securityWorkspace.getByRole("button", { name: "Session", exact: true }).click();
  const sessionPanel = securityWorkspace.locator(".browser-session-workbench");
  await expect(securityWorkspace.locator(".security-browser-assessment-rail")).toHaveCount(0);
  await expect(sessionPanel.locator(".browser-session-status")).toContainText("Capture proxy: Off · Interception: Off");
  const proxyAction = sessionPanel.getByRole("button", { name: "I trust the CA · enable capture proxy" });
  await expect(proxyAction).toBeVisible();
  const upstream = sessionPanel.locator(".browser-upstream-disclosure");
  await expect(upstream.locator("summary")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("browser-session-top.png") });
  await upstream.locator("summary").click();
  await expect(upstream.getByRole("textbox", { name: "Proxy URL" })).toBeDisabled();
  const settingsGeometry = await sessionPanel.evaluate((panel) => {
    const action = panel.querySelector<HTMLElement>(".browser-proxy-controls > button")!.getBoundingClientRect();
    const upstream = panel.querySelector<HTMLElement>(".browser-upstream-disclosure")!.getBoundingClientRect();
    const inputs = Array.from(panel.querySelectorAll<HTMLElement>(".browser-upstream-controls input:not([type=checkbox])"))
      .map((input) => input.getBoundingClientRect());
    return { actionBottom: action.bottom, upstreamTop: upstream.top, panelRight: panel.getBoundingClientRect().right, inputs: inputs.map((rect) => ({ left: rect.left, right: rect.right })) };
  });
  expect(settingsGeometry.actionBottom).toBeLessThanOrEqual(settingsGeometry.upstreamTop);
  for (const input of settingsGeometry.inputs) {
    expect(input.left).toBeGreaterThanOrEqual(0);
    expect(input.right).toBeLessThanOrEqual(settingsGeometry.panelRight + 1);
  }
  await page.screenshot({ path: testInfo.outputPath("browser-session-compact.png") });
  await securityWorkspace.getByRole("button", { name: "Target", exact: true }).click();
  await expect(securityWorkspace.locator(".security-browser-assessment-rail")).toHaveCount(0);
  await securityWorkspace.getByRole("button", { name: "Session", exact: true }).click();
  await toggleAssistant.click();
  await expect(securityResize).toBeVisible();
  await expect.poll(nativeVisibility).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("browser-address-bar-2x.png") });

  await page.getByRole("button", { name: "Security research workbench" }).click();
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const boundsCalls = calls.filter((call) => call.command === "browser_set_bounds");
    const bounds = boundsCalls.at(-1)?.args.bounds as { width?: number } | undefined;
    return bounds?.width ?? 0;
  })).toBeGreaterThan(narrowedBrowserWidth);
  const showSidebar = page.getByRole("button", { name: "Show sidebar" });
  if (await showSidebar.isVisible()) {
    await showSidebar.click();
    await expect.poll(() => page.evaluate(() => {
      const surface = document.querySelector(".browser-surface")!.getBoundingClientRect();
      const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
      const native = calls.filter((call) => call.command === "browser_set_bounds").at(-1)?.args.bounds as { x: number; width: number } | undefined;
      return !!native && native.x >= surface.left && native.x + native.width <= surface.right + 1;
    })).toBe(true);
    await page.getByRole("button", { name: "Hide sidebar" }).click();
  }
  const nativeBoundsCount = () => page.evaluate(() => (
    (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string }> }).__NEBULA_BROWSER_CALLS__ ?? []
  ).filter((call) => call.command === "browser_set_bounds").length);
  const beforeZoom = await nativeBoundsCount();
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("nebula:ui-zoom", { detail: 1.25 })));
  await expect.poll(nativeBoundsCount).toBeGreaterThan(beforeZoom);
  await page.setViewportSize({ width: 1024, height: 768 });
  await expect.poll(() => page.evaluate(() => {
    const surface = document.querySelector(".browser-surface")!.getBoundingClientRect();
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    const native = calls.filter((call) => call.command === "browser_set_bounds").at(-1)?.args.bounds as { x: number; y: number; width: number; height: number } | undefined;
    return !!native && native.x >= surface.left && native.y >= surface.top
      && native.x + native.width <= surface.right + 1 && native.y + native.height <= surface.bottom + 1;
  })).toBe(true);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.getByRole("button", { name: "Ask Nebula about the live page" }).click();
  await expect(page).toHaveURL(/view=browser/);
  const popup = page.getByRole("dialog", { name: "Ask Nebula" });
  await expect(popup).toBeVisible();
  await expect(popup).toContainText("Browser · Mock target account");
  const nativeBounds = () => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    return calls.filter(call => call.command === "browser_set_bounds").at(-1)?.args.bounds as { x: number; y: number; width: number; height: number } | undefined;
  });
  const expectNativeClearOfPopup = async () => {
    let latest: { clear: boolean; native: Awaited<ReturnType<typeof nativeBounds>>; overlay: Awaited<ReturnType<typeof popup.boundingBox>> } | undefined;
    try {
      await expect.poll(async () => {
        const [native, overlay] = await Promise.all([nativeBounds(), popup.boundingBox()]);
        const clear = Boolean(native && overlay && (
          native.x + native.width <= overlay.x || overlay.x + overlay.width <= native.x
          || native.y + native.height <= overlay.y || overlay.y + overlay.height <= native.y
        ));
        latest = { clear, native, overlay };
        return clear;
      }).toBe(true);
    } catch (error) {
      throw new Error(`${error instanceof Error ? error.message : String(error)}\nLast geometry: ${JSON.stringify(latest)}`);
    }
  };
  const nativeVisible = () => page.evaluate(() => {
    const calls = (window as Window & { __NEBULA_BROWSER_CALLS__?: Array<{ command: string; args: Record<string, unknown> }> }).__NEBULA_BROWSER_CALLS__ ?? [];
    return calls.filter(call => call.command === "browser_set_visible").at(-1)?.args.visible;
  });
  await expect.poll(nativeVisible).toBe(true);
  await expectNativeClearOfPopup();
  const moveHandle = popup.getByRole("button", { name: "Move Ask Nebula" });
  const handleBox = await moveHandle.boundingBox();
  expect(handleBox).toBeTruthy();
  await page.mouse.move(handleBox!.x + handleBox!.width / 2, handleBox!.y + handleBox!.height / 2);
  await page.mouse.down();
  await page.mouse.move(420, 360, { steps: 4 });
  await page.mouse.up();
  await expectNativeClearOfPopup();
  await popup.getByRole("button", { name: "Hide Ask Nebula" }).click();
  await expect.poll(nativeVisible).toBe(true);
  const launcher = page.getByRole("button", { name: /Show Ask Nebula/ });
  await expect(launcher).toBeVisible();
  expect((await launcher.boundingBox())!.y + (await launcher.boundingBox())!.height).toBeLessThanOrEqual(geometry.surfaceTop);
  await launcher.click();
  await expect(popup).toBeVisible();
  await expect.poll(nativeVisible).toBe(true);
  // Text inside the popup offers the same selected-text actions as the page.
  await popup.locator("details summary").click();
  await popup.locator("details pre").evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = document.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    element.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
  });
  const selectionToolbar = page.getByRole("toolbar", { name: "Selected text actions" });
  await expect(selectionToolbar).toBeVisible();
  await expect(selectionToolbar.getByRole("button", { name: "Ask Nebula" })).toBeInViewport();
  await page.keyboard.press("Escape");
  await expect(selectionToolbar).toHaveCount(0);
  await popup.getByRole("button", { name: "Close Ask Nebula" }).click();
  await expect.poll(nativeVisible).toBe(true);
  await page.route("**/browser-sessions/*/traffic", async route => {
    const request = route.request().postDataJSON();
    await route.fulfill({json: {...entity, ...request, id: "scope-blocked", session_id: "browser-session-preview", identity_id: "browser-identity-preview", scope_state: "unconfigured", scope_policy_revision: 1, started_at: entity.created_at, truncated: false}});
  });
  await page.evaluate(() => {
    const win = window as Window & {__NEBULA_BROWSER_CALLS__: Array<{command: string; args: Record<string, unknown>}>; __NEBULA_BROWSER_EMIT__: (event: string, payload: unknown) => void};
    const tabId = win.__NEBULA_BROWSER_CALLS__.find(call => call.command === "browser_create_tab")!.args.tabId;
    win.__NEBULA_BROWSER_EMIT__("nebula-browser-traffic", {sessionId: "browser-session-preview", tabId, method: "GET", url: "https://example.com/", protocol: "http/1.1", requestHeaders: {}, responseHeaders: {}, blocked: true, error: "no compiled Project scope is active for this browser session"});
  });
  await expect(page.locator(".browser-scope-badge")).toHaveText("Browser scope unavailable");
  await expect(page.getByText(/Navigation blocked: browser scope unavailable/)).toBeVisible();
  await expect(page.getByText("Research state is unavailable")).toHaveCount(0);
  await page.screenshot({path: testInfo.outputPath("native-scope-unavailable.png")});
  await context.close();
});

test("stabilization terminal screenshot capture opens a full-height integrated editor", async ({ page }, testInfo) => {
  await openWorkspace(page, "/", "Workbench");
  const uploadRequest = page.waitForRequest((request) => request.url().endsWith("/evidence/upload") && request.method() === "POST");
  await page.getByRole("button", { name: "Screenshot" }).click();
  const upload = (await uploadRequest).postDataJSON() as {
    content_base64: string;
    media_type: string;
    metadata: { pixel_width: number; pixel_height: number };
  };
  expect(upload.media_type).toBe("image/png");
  expect(upload.content_base64.startsWith("iVBOR")).toBe(true);
  expect(upload.metadata.pixel_width).toBeGreaterThan(0);
  expect(upload.metadata.pixel_height).toBeGreaterThan(0);

  const dialog = page.getByRole("dialog", { name: "Edit terminal screenshot" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("img", { name: /Editable image/ })).toBeVisible();
  await expect(dialog).toContainText("Original preserved");

  const readDimensions = () => dialog.evaluate((element) => {
    const editor = element.querySelector<HTMLElement>('[aria-label="Image editor"]');
    const viewport = editor?.querySelector<HTMLElement>("div[class*='viewport']");
    const canvas = viewport?.querySelector<HTMLCanvasElement>("canvas");
    const viewportStyle = viewport ? getComputedStyle(viewport) : undefined;
    return {
      dialogHeight: element.getBoundingClientRect().height,
      editorHeight: editor?.getBoundingClientRect().height ?? 0,
      viewportHeight: viewport?.getBoundingClientRect().height ?? 0,
      viewportContentWidth: (viewport?.clientWidth ?? 0)
        - Number.parseFloat(viewportStyle?.paddingLeft ?? "0")
        - Number.parseFloat(viewportStyle?.paddingRight ?? "0"),
      viewportContentHeight: (viewport?.clientHeight ?? 0)
        - Number.parseFloat(viewportStyle?.paddingTop ?? "0")
        - Number.parseFloat(viewportStyle?.paddingBottom ?? "0"),
      canvasWidth: canvas?.getBoundingClientRect().width ?? 0,
      canvasHeight: canvas?.getBoundingClientRect().height ?? 0,
    };
  });
  await expect.poll(async () => {
    const dimensions = await readDimensions();
    return dimensions.canvasWidth <= dimensions.viewportContentWidth + 1
      && dimensions.canvasHeight <= dimensions.viewportContentHeight + 1;
  }, { timeout: 15_000 }).toBe(true);
  const dimensions = await readDimensions();
  const mobile = (page.viewportSize()?.width ?? 1_000) <= 760;
  const viewportHeight = page.viewportSize()?.height ?? 900;
  expect(dimensions.dialogHeight).toBeGreaterThan(Math.min(760, viewportHeight - 80));
  expect(dimensions.editorHeight).toBeGreaterThan(mobile
    ? Math.min(440, viewportHeight - 190)
    : Math.min(650, viewportHeight - 160));
  expect(dimensions.viewportHeight).toBeGreaterThan(mobile
    ? Math.min(320, viewportHeight - 310)
    : Math.min(440, viewportHeight - 290));
  expect(dimensions.canvasWidth).toBeLessThanOrEqual(dimensions.viewportContentWidth + 1);
  expect(dimensions.canvasHeight).toBeLessThanOrEqual(dimensions.viewportContentHeight + 1);
});

test("stabilization terminal VPN boundary stays visible in the live shell", async ({ page }) => {
  const vpnNetwork = {
    mode: "vpn",
    runtime_network: "private_namespace",
    vpn_profile_id: "vpn-preview",
    vpn_profile_revision: 3,
    vpn_profile_name: "Company VPN",
    published_ports: [],
  };
  await page.route("**/api/v1/container-terminal/preflight", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        allowed: true,
        detail: "All terminal egress is fail-closed through Company VPN.",
        runtime,
        network: vpnNetwork,
        security,
        limits,
        workspace: "/workspace",
        policy_rule: "human_terminal_vpn",
        preview_fingerprint: "d".repeat(64),
        preview_token: "preview.signed",
        expires_at: "2026-07-13T21:00:00Z",
        idle_timeout_seconds: 1800,
        fresh_container: true,
      }),
    });
  });

  await openWorkspace(page, "/", "Workbench");

  const liveTerminal = page.locator(".container-terminal-live");
  await expect(liveTerminal.getByText(/VPN enforced · Company VPN/)).toBeVisible();
  await expect(liveTerminal.getByText(/blocked until OpenVPN is ready/)).toBeVisible();
  await expect(liveTerminal.getByText(/Bridge networking is permitted/)).toHaveCount(0);
});

test("terminal pointer selection has a visible high-contrast highlight", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Canvas selection rendering needs one desktop visual run.");
  await openWorkspace(page, "/", "Workbench");
  await page.getByRole("tab", { name: "Terminal", exact: true }).click();
  const screen = page.locator(".xterm-screen").last();
  await expect(screen).toBeVisible();
  const rows = screen.locator(".xterm-rows");
  await expect(rows).toContainText("root@nebula:/workspace#");
  const promptRow = rows.locator(":scope > div").filter({ hasText: "root@nebula:/workspace#" }).first();
  await expect(promptRow).toBeVisible();
  const box = await promptRow.boundingBox();
  expect(box).toBeTruthy();
  const y = box!.y + box!.height / 2;
  await page.mouse.dblclick(box!.x + 12, y, { delay: 75 });
  await expect(screen.locator(".xterm-selection > div").first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("terminal-visible-selection.png") });
  const selectionRects = await screen.locator(".xterm-selection > div").evaluateAll((rectangles) =>
    rectangles.map((rectangle) => getComputedStyle(rectangle).backgroundColor),
  );
  expect(selectionRects.length).toBeGreaterThan(0);
  expect(selectionRects.some((background) => background !== "transparent"
    && background !== "rgba(0, 0, 0, 0)"
    && background !== "rgb(0, 0, 0)")).toBe(true);
});

test("assistant context pack stays exact, compact, and accessible", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop" && !testInfo.project.name.startsWith("mobile-"), "Covered by one desktop and the permanent mobile browser projects.");
  await openWorkspace(page, "/project", "Scratch Project");
  const heading = page.getByRole("heading", { name: "Scratch Project", exact: true });
  await heading.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    const bounds = element.getBoundingClientRect();
    element.dispatchEvent(new PointerEvent("pointerup", {
      bubbles: true,
      clientX: bounds.left + Math.min(24, bounds.width / 2),
      clientY: bounds.top + bounds.height / 2,
    }));
  });
  await page.getByRole("button", { name: "Add context to chat" }).click();

  const pack = page.getByRole("region", { name: "Selected context pack" });
  await expect(pack).toBeVisible();
  await expect(pack).toContainText("Project selection");
  await expect(pack).not.toContainText("Scratch Project", { useInnerText: true });
  await pack.getByRole("button", { name: "Expand Project selection" }).click();
  await expect(pack.getByText("Scratch Project", { exact: true })).toBeVisible();
  const geometry = await pack.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    return {
      left: bounds.left,
      right: bounds.right,
      viewportWidth: innerWidth,
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
    };
  });
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  const accessibility = await new AxeBuilder({ page }).include(".chat-context-pack").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("assistant context pack preserves the active conversation identity", async ({ page }) => {
  const sessionId = "chat-selection-preserved";
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: sessionId,
        engagement_id: "scratch-project",
        title: "Selection continuity",
        backend: "provider",
        provider_id: null,
        harness_profile_id: null,
        harness_session_id: null,
        model: null,
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "assistant-selection-preserved",
        engagement_id: "scratch-project",
        session_id: sessionId,
        sequence: 1,
        role: "assistant",
        content: "Keep this answer visible while adding it to context.",
        citations: [],
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    if (path.endsWith("/handoffs") && request.method() === "POST") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...entity,
        id: "handoff-selection-preserved",
        engagement_id: "scratch-project",
        source_refs: [{ project_id: "scratch-project", kind: "conversation", id: "assistant-selection-preserved" }],
        action_id: "ask_nebula",
        target_ref: null,
        origin_device_id: "browser-test",
        source_hashes: {},
        source_labels: { "conversation:assistant-selection-preserved": "Assistant response" },
        transient: true,
        status: "pending",
        expires_at: "2026-07-15T12:00:00Z",
        consumed_at: null,
        consumed_by_device_id: null,
      }) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, `/projects/scratch-project/workbench?view=chat&session=${sessionId}`, "Workbench");
  const answer = page.getByText("Keep this answer visible while adding it to context.", { exact: true });
  await expect(answer).toBeVisible();
  await answer.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const selection = getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    const bounds = element.getBoundingClientRect();
    element.dispatchEvent(new PointerEvent("pointerup", {
      bubbles: true,
      clientX: bounds.left + Math.min(24, bounds.width / 2),
      clientY: bounds.top + bounds.height / 2,
    }));
  });
  await page.getByRole("button", { name: "Add context to chat" }).click();

  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe(sessionId);
  await expect.poll(() => new URL(page.url()).searchParams.get("handoff")).toBe("handoff-selection-preserved");
  await expect(answer).toBeVisible();
  await expect(page.getByRole("region", { name: "Selected context pack" })).toBeVisible();
});

test("automation callback keeps its endpoint compact and accessible", async ({ page }, testInfo) => {
  const resultsUrl = `http://192.168.1.155:8000/api/v1/automation-processes/${"callback-id-".repeat(8)}/results`;
  const provider = {
    ...entity, id: "provider-callback", name: "Callback provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["callback-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "callback-model" },
  };
  await page.route(/\/api\/v1\/providers(?:\?|$)/, route => route.fulfill({ json: [provider] }));
  await page.route(`**/api/v1/providers/${provider.id}/health`, route => route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["callback-model"] } }));
  let callbackIssued = false;
  await page.route("**/api/v1/chat/completions", route => {
    callbackIssued = true;
    const body = [
      { type: "started", provider_id: provider.id, model: "callback-model", session_id: "session-1", turn_id: "callback-turn-1" },
      { type: "tool_started", turn_id: "callback-turn-1", tool_call_id: "tool-callback-1", capability: "automation.command", display_name: "Run automation", arguments: {} },
      { type: "callback_required", turn_id: "callback-turn-1", tool_call_id: "tool-callback-1", process_id: "callback-process-1", results_url: resultsUrl, summary: "Waiting for results" },
    ].map(event => `data: ${JSON.stringify(event)}\n\n`).join("");
    return route.fulfill({ status: 200, contentType: "text/event-stream", body });
  });
  // Waiting polls ask for `pending-turn?view=status`; answer both forms.
  await page.route("**/api/v1/chat/sessions/*/pending-turn*", route => route.fulfill({ json: callbackIssued ? {
    ...entity, id: "callback-turn-1", session_id: "session-1", status: "waiting_callback", revision: 1, content: "", reasoning: "",
    approval_id: null, harness_turn_id: null, tool_call_ids: ["tool-callback-1"], results_url: resultsUrl, process_id: "callback-process-1",
  } : null }));

  const followRequests: string[] = [];
  page.on("request", request => { if (/\/chat\/turns\/[^/]+\/events/.test(request.url())) followRequests.push(request.url()); });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByPlaceholder("Ask about this project…").fill("Run the asynchronous automation");
  await page.getByRole("button", { name: "Send message" }).click();

  const status = page.getByRole("status", { name: "Waiting for command results" });
  await expect(status).toBeVisible();
  await expect(status.getByText("Callback ready")).toBeVisible();
  // Parking for a callback is not a lost connection: the reply stays and no
  // reconnect is attempted against a turn Core has paused.
  await expect(page.locator(".chat-message.assistant").last()).toBeVisible();
  await expect(page.getByText("Connection lost. Reconnecting to the existing turn…")).toHaveCount(0);
  await expect(page.getByText(/no longer running|Could not reconnect/)).toHaveCount(0);
  expect(followRequests).toEqual([]);
  await expect(status.locator("details")).not.toHaveAttribute("open");
  const copy = status.getByRole("button", { name: "Copy results URL" });
  const geometry = await status.evaluate(element => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    viewportWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  const copyBox = await copy.boundingBox();
  expectTouchTarget(copyBox?.width, "copy results URL width");
  expectTouchTarget(copyBox?.height, "copy results URL height");
  await status.getByText("How this callback works").click();
  await expect(status).toContainText("NEBULA_RESULTS_KEY");
  expect((await new AxeBuilder({ page }).include(".callback-waiting-status").analyze()).violations).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath("automation-callback-waiting.png") });
});

const followProvider = {
  ...entity, id: "follow-provider", name: "Follow provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
  enabled: true, is_local: true, secret_ref: null, model_allowlist: ["follow-model"], capabilities: { streaming: true, tools: true },
  privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "follow-model" },
};
const followSse = (events: object[]) => events.map(event => `data: ${JSON.stringify(event)}\n\n`).join("");
function followState(sessionId: string, revision: number, turnId: string | null, execution: string, busy: boolean, pending: object[] = []) {
  return {
    schema: "nebula.session-state/v1", session_id: sessionId, revision, turn_id: turnId, harness_turn_id: null, execution, busy,
    detail: busy ? "Working." : "Response complete.", connection: "unknown", connection_scope: "harness_transport",
    actions: busy ? ["check_status", "stop"] : ["check_status"], pending, decisions: [],
  };
}
function followMessage(sessionId: string, id: string, sequence: number, role: "user" | "assistant", content: string, metadata: Record<string, unknown> = {}) {
  return { ...entity, id, engagement_id: "scratch-project", session_id: sessionId, sequence, role, content, citations: [], metadata };
}
/** One provider conversation whose Core behaviour each journey scripts in `handle`. */
async function installProviderFollowCore(page: Page, sessionId: string, title: string, handle: (path: string, route: Route) => Promise<boolean>) {
  await page.context().route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [followProvider] });
    if (path.endsWith(`/providers/${followProvider.id}/health`)) return route.fulfill({ json: { provider_id: followProvider.id, healthy: true, models: ["follow-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: [{
      ...entity, id: sessionId, engagement_id: "scratch-project", title, backend: "provider",
      provider_profile_id: followProvider.id, model: "follow-model", metadata: {},
    }] });
    if (await handle(path, route)) return;
    await route.fallback();
  });
}
async function expectNoStreamFailure(page: Page) {
  await expect(page.getByText(/no longer running|Could not reconnect|could not be completed/)).toHaveCount(0);
}

reloadTest("automation callback subagent wait keeps the assistant reply and follows the resumed turn", async ({ page }, testInfo) => {
  const sessionId = "follow-wait";
  const summary = "Waiting for 2 subagents to report.";
  let phase: "idle" | "waiting" | "resumed" | "done" = "idle";
  let pendingReads = 0;
  const followRequests: string[] = [];
  const prompt = followMessage(sessionId, "wait-prompt", 1, "user", "Delegate both checks.");
  const answer = followMessage(sessionId, "wait-answer", 2, "assistant", "I delegated two checks. Both reports agree.", { chat_turn_id: "wait-turn" });
  await installProviderFollowCore(page, sessionId, "Delegated checks", async (path, route) => {
    if (path.endsWith("/chat/completions")) {
      phase = "waiting";
      // Core parks the tool turn on the subagent wait and ends the stream.
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "wait-turn", sequence: 1, epoch: "runtime-a" },
        { type: "delta", turn_id: "wait-turn", delta: "I delegated two checks.", sequence: 2, epoch: "runtime-a" },
        { type: "tool_started", turn_id: "wait-turn", tool_call_id: "wait-call", capability: "wait_subagents", display_name: "Wait for subagents", arguments: {}, sequence: 3, epoch: "runtime-a" },
        { type: "callback_required", turn_id: "wait-turn", tool_call_id: "wait-call", wait_kind: "subagents", subagent_ids: ["child-a", "child-b"], summary, sequence: 4, epoch: "runtime-a" },
      ]) });
      return true;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      await route.fulfill({ json: phase === "idle" ? [] : phase === "done" ? [prompt, answer] : [prompt] });
      return true;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
      pendingReads += 1;
      const turn = { ...entity, id: "wait-turn", session_id: sessionId, started_at: entity.created_at, reasoning: "", tool_call_ids: ["wait-call"] };
      await route.fulfill({ json: phase === "waiting"
        ? { ...turn, status: "waiting_callback", revision: 2, content: "I delegated two checks.", wait_kind: "subagents", wait_summary: summary, subagent_ids: ["child-a", "child-b"] }
        : phase === "resumed" ? { ...turn, status: "routing", revision: 3, content: "" } : null });
      return true;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) {
      await route.fulfill({ json: phase === "idle" ? followState(sessionId, 1, null, "idle", false)
        : phase === "waiting" ? followState(sessionId, 2, "wait-turn", "waiting_callback", true)
          : phase === "resumed" ? followState(sessionId, 3, "wait-turn", "running", true)
            : followState(sessionId, 4, "wait-turn", "complete", false) });
      return true;
    }
    if (path.endsWith("/chat/turns/wait-turn/events")) {
      followRequests.push(phase);
      if (phase !== "resumed") {
        await route.fulfill({ status: 409, json: { detail: "This turn is no longer running. Reload the conversation to review its saved state." } });
        return true;
      }
      phase = "done";
      // The resumed turn runs in a new runtime that replays the saved text.
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "queued", turn_id: "wait-turn", sequence: 1, epoch: "runtime-b" },
        { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "wait-turn", sequence: 2, epoch: "runtime-b" },
        { type: "delta", turn_id: "wait-turn", delta: "I delegated two checks.", sequence: 3, epoch: "runtime-b" },
        { type: "delta", turn_id: "wait-turn", delta: " Both reports agree.", sequence: 4, epoch: "runtime-b" },
        { type: "done", turn_id: "wait-turn", session_id: sessionId, provider_id: followProvider.id, backend: "provider", model: "follow-model", message: { id: answer.id, role: "assistant", content: answer.content }, usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2 }, citations: [], sequence: 5, epoch: "runtime-b" },
      ]) });
      return true;
    }
    return false;
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await page.locator(".chat-composer textarea").fill("Delegate both checks.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();

  const status = page.getByRole("status", { name: "Waiting for subagents" });
  const work = page.locator(".chat-message.assistant").last().getByRole("region", { name: "Work summary" });
  // The parked turn names the wait it is parked on, not a generic action label.
  await expect(work.locator(".work-now")).toHaveText("Waiting for delegated work.");
  await expect(status).toHaveCount(0);
  await expect(page.getByText("Callback ready")).toHaveCount(0);
  const reply = page.locator(".chat-message.assistant").last();
  await expect(reply).toContainText("I delegated two checks.");
  // The wait is a pause, not a lost connection: no reconnect and no error.
  await expect.poll(() => pendingReads, { timeout: 10_000 }).toBeGreaterThan(1);
  expect(followRequests).toEqual([]);
  await expect(page.getByText("Connection lost. Reconnecting to the existing turn…")).toHaveCount(0);
  await expectNoStreamFailure(page);
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await work.locator(".work-header").click();
  await expect(work.locator(".work-header")).toHaveAttribute("aria-expanded", "true");
  await expect(work.getByRole("list", { name: "Work, oldest first" })).toContainText("Collect delegated reports");

  // After a reload the saved wait still reads as a subagent wait.
  await page.reload();
  await expect(work.locator(".work-now")).toHaveText("Waiting for delegated work.");
  await expect(status).toHaveCount(0);
  await expect(page.getByText("Callback ready")).toHaveCount(0);
  await expect(page.getByText("Waiting for command results")).toHaveCount(0);
  await expect(reply).toContainText("I delegated two checks.");

  // The children report; Core resumes the turn and the viewer follows it.
  phase = "resumed";
  await expect(reply).toHaveText(/I delegated two checks\. Both reports agree\./, { timeout: 15_000 });
  await expect(page.getByRole("status", { name: "Waiting for subagents" })).toHaveCount(0);
  expect(await reply.locator(".assistant-markdown").innerText()).toBe("I delegated two checks. Both reports agree.");
  expect(followRequests).toEqual(["resumed"]);
  await expectNoStreamFailure(page);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("subagent-wait-followed.png") });
});

reloadTest("assistant upgrade follows provider turns Core starts without this viewer", async ({ page }, testInfo) => {
  const sessionId = "follow-core";
  // 0: the viewer's turn settled; 1: Core runs the goal's next turn; 2: a
  // scheduled turn ran start to finish between polls; 3: Core's turn needs approval.
  let phase = 0;
  const followRequests: string[] = [];
  const messages = [
    followMessage(sessionId, "core-prompt", 1, "user", "Work toward the goal."),
    followMessage(sessionId, "answer-1", 2, "assistant", "Turn one finished.", { chat_turn_id: "turn-1" }),
  ];
  const approval = {
    ...entity, id: "approval-3", engagement_id: "scratch-project", run_id: "", origin: "chat", status: "pending", risk_class: "passive",
    requested_by: "provider", requested_at: entity.created_at, policy_rationale: "Review the command", chat_turn_id: "turn-3",
    exact_request: { tool_name: "run_command", arguments: { command: "id" } },
  };
  await installProviderFollowCore(page, sessionId, "Core-started work", async (path, route) => {
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) { await route.fulfill({ json: messages }); return true; }
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) {
      await route.fulfill({ json: [
        followState(sessionId, 1, "turn-1", "complete", false),
        followState(sessionId, 2, "turn-2", "running", true),
        followState(sessionId, 3, "turn-2b", "complete", false),
        followState(sessionId, 4, "turn-3", "waiting_approval", true, [{ id: approval.id, turn_id: "turn-3", kind: "approval", text: "Review the requested action" }]),
      ][phase] });
      return true;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
      const turn = { ...entity, session_id: sessionId, started_at: entity.created_at, reasoning: "", tool_call_ids: [] };
      await route.fulfill({ json: phase === 1 ? { ...turn, id: "turn-2", status: "routing", content: "" }
        : phase === 3 ? { ...turn, id: "turn-3", status: "waiting_approval", approval_id: approval.id, tool_call_ids: ["call-3"], content: "Turn three needs a command." }
          : null });
      return true;
    }
    if (path.endsWith(`/approvals/${approval.id}`)) { await route.fulfill({ json: approval }); return true; }
    if (path.endsWith("/chat/turns/turn-2/events")) {
      followRequests.push("turn-2");
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "turn-2", sequence: 1, epoch: "runtime-2" },
        { type: "delta", turn_id: "turn-2", delta: "Turn two streamed without a click.", sequence: 2, epoch: "runtime-2" },
        { type: "done", turn_id: "turn-2", session_id: sessionId, provider_id: followProvider.id, backend: "provider", model: "follow-model", message: { id: "answer-2", role: "assistant", content: "Turn two streamed without a click." }, usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2 }, citations: [], sequence: 3, epoch: "runtime-2" },
      ]) });
      messages.push(followMessage(sessionId, "answer-2", 3, "assistant", "Turn two streamed without a click.", { chat_turn_id: "turn-2" }));
      return true;
    }
    return false;
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await expect(page.getByText("Turn one finished.", { exact: true })).toBeVisible();

  // Core starts the goal's next turn on its own; the transcript follows it.
  phase = 1;
  await expect(page.getByText("Turn two streamed without a click.", { exact: true })).toBeVisible({ timeout: 15_000 });
  expect(followRequests).toEqual(["turn-2"]);

  // A scheduled turn finishes before any poll saw it run: its answer loads.
  messages.push(followMessage(sessionId, "answer-2b", 4, "assistant", "A scheduled turn answered while you watched.", { chat_turn_id: "turn-2b" }));
  phase = 2;
  await expect(page.getByText("A scheduled turn answered while you watched.", { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText("Turn two streamed without a click.", { exact: true })).toHaveCount(1);

  // Core's next turn asks for approval: the card appears without Review.
  phase = 3;
  const card = page.getByRole("region", { name: "Approval required", exact: true });
  await expect(card).toBeVisible({ timeout: 15_000 });
  await expect(card.getByText("run_command", { exact: true })).toBeVisible();
  expect(followRequests).toEqual(["turn-2"]);
  await expectNoStreamFailure(page);
  expect((await new AxeBuilder({ page }).include(".chat-approval-card").analyze()).violations).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("core-started-turns-followed.png") });
});

reloadTest("assistant upgrade replays a response Core resumed after a restart without doubling it", async ({ page }) => {
  const sessionId = "follow-restart";
  const followRequests: string[] = [];
  let release: (() => void) | undefined;
  const released = new Promise<void>(resolve => { release = resolve; });
  const final = "Saved draft. Finished after recovery.";
  let posted = false;
  let settled = false;
  await installProviderFollowCore(page, sessionId, "Restarted work", async (path, route) => {
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) { await route.fulfill({ json: [] }); return true; }
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) {
      await route.fulfill({ json: settled ? followState(sessionId, 3, "restart-turn", "complete", false)
        : posted ? followState(sessionId, 2, "restart-turn", "running", true) : followState(sessionId, 1, null, "idle", false) });
      return true;
    }
    if (path.endsWith("/chat/completions")) {
      posted = true;
      // The stream ends mid-turn when Core restarts.
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "restart-turn", sequence: 1, epoch: "runtime-a" },
        { type: "delta", turn_id: "restart-turn", delta: "Draft before the restart.", sequence: 2, epoch: "runtime-a" },
      ]) });
      return true;
    }
    if (path.endsWith("/chat/turns/restart-turn/events")) {
      const url = new URL(route.request().url());
      followRequests.push(url.search);
      if (followRequests.length === 1) {
        // The resumed runtime counts from 1 and replays the saved text.
        await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
          { type: "queued", turn_id: "restart-turn", sequence: 1, epoch: "runtime-b" },
          { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "restart-turn", sequence: 2, epoch: "runtime-b" },
          { type: "delta", turn_id: "restart-turn", delta: "Saved draft.", sequence: 3, epoch: "runtime-b" },
          { type: "delta", turn_id: "restart-turn", delta: " Finished after recovery.", sequence: 4, epoch: "runtime-b" },
        ]) });
        return true;
      }
      await released;
      settled = true;
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "done", turn_id: "restart-turn", session_id: sessionId, provider_id: followProvider.id, backend: "provider", model: "follow-model", message: { id: "restart-answer", role: "assistant", content: final }, usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2 }, citations: [], sequence: 5, epoch: "runtime-b" },
      ]) });
      return true;
    }
    return false;
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await page.locator(".chat-composer textarea").fill("Draft the report.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  const reply = page.locator(".chat-message.assistant").last();
  // The replay replaces what the earlier runtime streamed; nothing doubles.
  await expect(reply.locator(".assistant-markdown")).toHaveText(final, { timeout: 15_000 });
  await expect.poll(() => followRequests.slice(0, 2), { timeout: 15_000 }).toEqual(["?after=2&epoch=runtime-a", "?after=4&epoch=runtime-b"]);
  await expect(reply.locator(".assistant-markdown")).toHaveText(final);
  release?.();
  await expect(page.getByRole("button", { name: "Stop response", exact: true })).toHaveCount(0, { timeout: 10_000 });
  await expect(reply.locator(".assistant-markdown")).toHaveText(final);
  await expectNoStreamFailure(page);
});

reloadTest("assistant upgrade restores an approval whose frame arrived after the connection dropped", async ({ page }) => {
  const sessionId = "follow-approval";
  const approval = {
    id: "late-approval", status: "pending", origin: "chat", risk_class: "passive", policy_rationale: "Review the command",
    exact_request: { tool_name: "run_command", arguments: { command: "uname -a" } },
  };
  let posted = false;
  await installProviderFollowCore(page, sessionId, "Late approval", async (path, route) => {
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) { await route.fulfill({ json: [] }); return true; }
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) {
      await route.fulfill({ json: posted
        ? followState(sessionId, 2, "late-turn", "waiting_approval", true, [{ id: approval.id, turn_id: "late-turn", kind: "approval", text: "Review the requested action" }])
        : followState(sessionId, 1, null, "idle", false) });
      return true;
    }
    if (path.endsWith("/chat/completions")) {
      posted = true;
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "started", provider_id: followProvider.id, model: "follow-model", session_id: sessionId, turn_id: "late-turn", sequence: 1, epoch: "runtime-a" },
        { type: "tool_started", turn_id: "late-turn", tool_call_id: "late-call", capability: "run_command", arguments: {}, sequence: 2, epoch: "runtime-a" },
      ]) });
      return true;
    }
    if (path.endsWith("/chat/turns/late-turn/events")) {
      // Core kept the paused runtime's last frame for this late viewer.
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: followSse([
        { type: "approval_required", turn_id: "late-turn", tool_call_id: "late-call", approval, sequence: 3, epoch: "runtime-a" },
      ]) });
      return true;
    }
    return false;
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await page.locator(".chat-composer textarea").fill("Inspect the host.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  const card = page.getByRole("region", { name: "Approval required", exact: true });
  await expect(card).toBeVisible({ timeout: 15_000 });
  await expect(card.getByText("run_command", { exact: true })).toBeVisible();
  await expectNoStreamFailure(page);
});

for (const recoverable of [false, true]) {
  reloadTest(`assistant upgrade offers Stop for an interrupted response ${recoverable ? "Core is recovering" : "Core will not resume"}`, async ({ page }) => {
    const sessionId = recoverable ? "follow-recovering" : "follow-stuck";
    let stopped = false;
    let cancelRequests = 0;
    const prompt = followMessage(sessionId, "stuck-prompt", 1, "user", "Keep working on the goal.");
    const note = { ...followMessage(sessionId, "stuck-note", 2, "assistant", "Response stopped: the operator stopped it before it finished.", { kind: "turn_outcome", chat_turn_id: "stuck-turn" }), finish_reason: "turn_outcome" };
    await installProviderFollowCore(page, sessionId, "Interrupted work", async (path, route) => {
      if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) { await route.fulfill({ json: stopped ? [prompt, note] : [prompt] }); return true; }
      if (path.endsWith(`/chat/sessions/${sessionId}/state`)) {
        await route.fulfill({ json: stopped ? followState(sessionId, 2, "stuck-turn", "cancelled", false)
          : followState(sessionId, 1, "stuck-turn", recoverable ? "recovering" : "needs_stop", true) });
        return true;
      }
      if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
        await route.fulfill({ json: stopped ? null : {
          ...entity, id: "stuck-turn", session_id: sessionId, started_at: entity.created_at, status: "interrupted", revision: 2,
          content: "", reasoning: "", tool_call_ids: [], error: "Core restarted before this response completed.", recoverable,
        } });
        return true;
      }
      if (path.endsWith("/chat/turns/stuck-turn/hooks")) { await route.fulfill({ json: [] }); return true; }
      if (path.endsWith("/chat/turns/stuck-turn/cancel")) {
        cancelRequests += 1;
        stopped = true;
        await route.fulfill({ json: { ...entity, id: "stuck-turn", session_id: sessionId, status: "cancelled", tool_call_ids: [] } });
        return true;
      }
      return false;
    });

    await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
    await expect(page.getByText("Keep working on the goal.", { exact: true })).toBeVisible();
    await expect(page.getByText(recoverable
      ? "Core is recovering this response automatically. Recorded receipts will be adopted; uncertain effects will not be replayed."
      : "This interrupted response will not resume automatically. Stop it to continue the conversation.", { exact: true })).toBeVisible();
    const stop = page.getByRole("button", { name: "Stop response", exact: true });
    await expect(stop).toBeEnabled();
    await stop.click();
    await expect.poll(() => cancelRequests).toBe(1);
    await expect(page.getByText("Response stopped: the operator stopped it before it finished.", { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(stop).toHaveCount(0);
    await expect(page.getByText(/will not resume automatically|recovering this response automatically/)).toHaveCount(0);
    await page.locator(".chat-composer textarea").fill("Start again.");
    await expect(page.getByRole("button", { name: "Send message", exact: true })).toBeEnabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  });
}

test("editing a sent message replaces its turns inside the same conversation", async ({ page }, testInfo) => {
  const sessionId = "chat-edit-in-place";
  const provider = {
    ...entity,
    id: "provider-edit-in-place",
    name: "Edit test provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["edit-test-model"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "edit-test-model" },
  };
  const session = {
    ...entity,
    id: sessionId,
    engagement_id: "scratch-project",
    title: "Legacy VPN audit",
    backend: "provider",
    provider_profile_id: provider.id,
    harness_profile_id: null,
    harness_session_id: null,
    model: "edit-test-model",
    metadata: {},
  };
  const message = (id: string, sequence: number, role: "user" | "assistant", content: string) => ({
    ...entity, id, engagement_id: "scratch-project", session_id: sessionId, sequence, role, content, citations: [], metadata: {} as Record<string, unknown>,
  });
  let transcript = [
    message("edit-message-1", 1, "user", "Summarize the open findings."),
    message("edit-message-2", 2, "assistant", "Two findings remain open."),
    message("edit-message-3", 3, "user", "Any update on the certificate?"),
    message("edit-message-4", 4, "assistant", "The certificate expired on 12 August."),
  ];
  const sent: string[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([provider]) });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && request.method() === "POST") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ provider_id: provider.id, healthy: true, models: ["edit-test-model"] }) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([session]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/rewind`) && request.method() === "POST") {
      const boundary = transcript.find((item) => item.id === (request.postDataJSON() as {before_message_id: string}).before_message_id)!;
      const replaced = transcript
        .filter((item) => item.sequence >= boundary.sequence && !item.metadata.retracted_at)
        .map((item) => ({ ...item, metadata: { retracted_at: "2026-07-14T12:30:00Z", retraction_id: "edit-retraction-1", retracted_reason: "operator_edit" } }));
      transcript = transcript.map((item) => replaced.find((entry) => entry.id === item.id) ?? item);
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session,
        messages: transcript.filter((item) => !item.metadata.retracted_at),
        replaced,
      }) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      const visible = url.searchParams.get("include_replaced") === "true"
        ? transcript
        : transcript.filter((item) => !item.metadata.retracted_at);
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(visible) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    if (path.endsWith("/chat/completions") && request.method() === "POST") {
      const body = request.postDataJSON() as { session_id?: string; messages: Array<{content: string}> };
      sent.push(JSON.stringify(body));
      await route.fulfill({ status: 200, contentType: "text/event-stream", body: [
        'event: started\ndata: {"type":"started","provider_id":"provider-1","model":"model-1","session_id":"' + sessionId + '"}\n\n',
        'event: done\ndata: {"type":"done","turn_id":"edit-turn-1","session_id":"' + sessionId + '","provider_id":"provider-1","model":"model-1","message":{"role":"assistant","content":"IKEv1 aggressive mode is still enabled."},"usage":{"input_tokens":3,"output_tokens":2,"total_tokens":5},"finish_reason":"stop","provider_request_id":"edit-request-1","citations":[]}\n\n',
      ].join("") });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, `/projects/scratch-project/workbench?view=chat&session=${sessionId}`, "Workbench");
  const edited = page.locator(".chat-message.operator", { hasText: "Any update on the certificate?" });
  await expect(edited).toBeVisible();
  await edited.hover();
  await edited.getByRole("button", { name: "Edit message" }).click();

  const editor = page.getByRole("textbox", { name: "Edit message" });
  await expect(editor).toBeFocused();
  await expect(editor).toHaveValue("Any update on the certificate?");
  await expect(page.locator(".chat-message.assistant", { hasText: "The certificate expired on 12 August." })).toHaveCSS("opacity", "0.45");
  const editorGeometry = await editor.evaluate((element) => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    viewportWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(editorGeometry.left).toBeGreaterThanOrEqual(0);
  expect(editorGeometry.right).toBeLessThanOrEqual(editorGeometry.viewportWidth + 1);
  expect(editorGeometry.scrollWidth).toBeLessThanOrEqual(editorGeometry.clientWidth + 1);
  const editAccessibility = await new AxeBuilder({ page }).include(".chat-message.editing").analyze();
  expect(editAccessibility.violations).toEqual([]);
  if (testInfo.project.name.startsWith("mobile-")) {
    const resendBounds = await page.getByRole("button", { name: "Resend", exact: true }).boundingBox();
    expect(resendBounds?.height).toBeGreaterThanOrEqual(36);
  }

  await editor.press("Escape");
  await expect(page.getByRole("textbox", { name: "Edit message" })).toHaveCount(0);
  await expect(edited).toBeVisible();

  await edited.hover();
  await edited.getByRole("button", { name: "Edit message" }).click();
  await page.getByRole("textbox", { name: "Edit message" }).fill("Any update on the certificate and IKEv1?");
  await page.getByRole("button", { name: "Resend", exact: true }).click();

  await expect(page.locator(".chat-message.assistant", { hasText: "IKEv1 aggressive mode is still enabled." })).toBeVisible();
  await expect(page.locator(".chat-message.operator")).toHaveCount(2);
  await expect(page.locator(".chat-message.operator").last()).toContainText("Any update on the certificate and IKEv1?");
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe(sessionId);
  expect(sent.map((body) => JSON.parse(body))).toMatchObject([{
    session_id: sessionId,
    messages: [{ role: "user", content: "Any update on the certificate and IKEv1?" }],
  }]);
  const replacedGroup = page.locator(".chat-replaced-group");
  await expect(replacedGroup).toHaveCount(1);
  await expect(replacedGroup).not.toHaveAttribute("open", "");
  await expect(replacedGroup.locator("summary")).toContainText("2 replaced messages");
  await replacedGroup.locator("summary").click();
  await expect(replacedGroup).toHaveAttribute("open", "");
  await expect(replacedGroup).toContainText("Any update on the certificate?");
  await expect(replacedGroup).toContainText("They are not sent to the model.");
});

test("assistant context pack handoff recovery keeps unsent bytes on the originating device", async ({ page }) => {
  await openWorkspace(
    page,
    "/projects/scratch-project/workbench?view=chat&handoff=handoff-preview",
    "Workbench",
  );

  const recovery = page.getByRole("alert").filter({ hasText: "Resume on the originating device" });
  await expect(recovery).toBeVisible();
  await expect(recovery).toContainText("Unsent selected bytes remained only in memory on paired-mac");
  await expect(recovery).toContainText("open the durable source here and recapture");
  await expect(recovery.getByRole("button", { name: /Continue/ })).toHaveCount(0);
  const bounds = await recovery.boundingBox();
  const viewport = page.viewportSize();
  expect(bounds).not.toBeNull();
  expect(viewport).not.toBeNull();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport!.width + 1);
  const accessibility = await new AxeBuilder({ page }).include(".handoff-recovery").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("phone shell terminal fits on startup and resize without observer errors", async ({page}) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => { if (error.message.includes("ResizeObserver loop")) errors.push(error.message); });
  await page.addInitScript(() => localStorage.setItem("nebula.theme", "quiet-lens"));
  await page.goto("/?view=terminal");
  await expect(page.locator(".terminal-connection-status")).toHaveAttribute("title", "Connected");
  const latestWidth = () => page.evaluate(() => (globalThis as typeof globalThis & {
    __terminalFrames?: Array<{ columns?: number; type?: string }>;
  }).__terminalFrames?.filter(frame => frame.type === "resize").at(-1)?.columns ?? 0);
  await expect.poll(latestWidth).toBeGreaterThan(0);
  const columns = await latestWidth();
  const viewport = page.viewportSize()!;
  await page.setViewportSize({width: viewport.width + 44, height: viewport.height});
  await expect.poll(latestWidth).toBeGreaterThan(columns);
  await expect(page.locator(".xterm-rows")).toContainText("root@nebula");
  expect(errors).toEqual([]);
});

test("phone shell Butler thread keeps its heading and actions legible", async ({page}, info) => {
  const title = "Review the release handoff";
  await page.route("**/api/v1/butler/threads", route => route.fulfill({json: {items: [{
    session_id: "review-thread", title, project: {id: "scratch-project", name: "Scratch Project"},
    state: "idle", updated_at: entity.updated_at,
  }]}}));
  await page.route("**/api/v1/butler/board*", route => route.fulfill({json: {
    counts: {active: 0, idle: 0, completed: 0}, items: [], truncated: false,
  }}));
  await page.goto("/butler?project=scratch-project&tab=threads&thread=review-thread");
  const thread = page.getByRole("region", {name: `Thread: ${title}`});
  const heading = thread.getByRole("heading", {name: title});
  await expect(heading).toBeVisible();
  expect(await heading.evaluate(node => node.scrollWidth <= node.clientWidth + 1
    && node.scrollHeight <= node.clientHeight + 1)).toBe(true);
  for (const name of ["Archive", "Delete"]) {
    const bounds = (await thread.getByRole("button", {name, exact: true}).boundingBox())!;
    if (info.project.use.hasTouch) {
      expectTouchTarget(bounds.width, name);
      expectTouchTarget(bounds.height, name);
    }
  }
  if (info.project.use.hasTouch) {
    const back = (await thread.getByRole("button", {name: "Back to threads"}).boundingBox())!;
    expectTouchTarget(back.width, "Back to threads");
  }
  await activateControl(thread.getByRole("button", {name: "Delete", exact: true}));
  const confirm = thread.getByRole("group", {name: "Confirm delete"});
  await expect(confirm).toBeVisible();
  await activateControl(confirm.getByRole("button", {name: "Cancel"}));
  await expect(confirm).toBeHidden();
  await expect(heading).toBeVisible();
});

test("hidden terminal views stop emitting resize frames", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name === "narrow", "The persistent terminal is intentionally unavailable in the mobile companion.");
  await openWorkspace(page, "/", "Workbench");
  await expect.poll(() => page.evaluate(() => (
    (globalThis as typeof globalThis & { __terminalFrames?: Array<{ type?: string }> }).__terminalFrames
      ?.filter((frame) => frame.type === "resize").length ?? 0
  ))).toBeGreaterThan(0);

  await page.getByRole("tab", { name: "Workspace code editor", exact: true }).click();
  await expect(page.locator(".persistent-terminal")).toBeHidden();
  await page.waitForTimeout(50);
  const before = await page.evaluate(() => (
    (globalThis as typeof globalThis & { __terminalFrames?: Array<{ type?: string }> }).__terminalFrames
      ?.filter((frame) => frame.type === "resize") ?? []
  ));
  await page.setViewportSize({ width: 1320, height: 820 });
  await page.waitForTimeout(100);
  const after = await page.evaluate(() => (
    (globalThis as typeof globalThis & { __terminalFrames?: Array<{ columns?: number; rows?: number; type?: string }> }).__terminalFrames
      ?.filter((frame) => frame.type === "resize") ?? []
  ));

  expect(after).toHaveLength(before.length);
  expect(after.every((frame) => (
    Number.isInteger(frame.columns)
    && Number.isInteger(frame.rows)
    && frame.columns! >= 1
    && frame.columns! <= 1_000
    && frame.rows! >= 1
    && frame.rows! <= 1_000
  ))).toBe(true);
});

test(firstRunThemeTest, async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("#nebula-boot")).toHaveCount(0);
  await expect(page.locator("html")).toHaveAttribute("data-theme", "quiet-lens");
  await expect(page.locator('link[rel="icon"]')).toHaveAttribute("href", "/nebula-icon.svg");
  await expect(page.locator('link[rel="apple-touch-icon"]')).toHaveAttribute("href", "/nebula-icon-180.png");
  const favicon = await page.request.get("/nebula-icon.svg");
  expect(favicon.ok()).toBe(true);
  expect(await favicon.text()).toContain("M256 64C339 155");
  const manifest = await page.request.get("/manifest.webmanifest");
  expect(manifest.ok()).toBe(true);
  expect((await manifest.json()).icons.map((icon: { src: string }) => icon.src)).toEqual([
    "/nebula-icon.svg", "/nebula-icon-192.png", "/nebula-icon-512.png",
  ]);
  for (const size of [180, 192, 512]) {
    expect((await page.request.get(`/nebula-icon-${size}.png`)).ok()).toBe(true);
  }
  expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--canvas").trim())).toBe("#090d11");
  await expect(page.locator(".app-shell")).toHaveClass(/quiet-lens-shell/);
  await expect(page.getByRole("button", { name: "Open top menu" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Open navigation" })).toBeVisible();

  await expect(page.getByRole("region", { name: "Zero Layer context" })).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("nebula.theme"))).toBeNull();
});

reloadTest("stabilization Butler Voice pauses and resumes without losing project work", async ({ page }) => {
  test.setTimeout(60_000);
  await page.emulateMedia({ reducedMotion: "no-preference" });
  const provider = {
    ...entity, id: "provider-voice", name: "Voice work provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["voice-work-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "voice-work-model" },
  };
  await page.route(/\/api\/v1\/providers(?:\?|$)/, route => route.fulfill({ json: [provider] }));
  await page.route(`**/api/v1/providers/${provider.id}/health`, route => route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["voice-work-model"] } }));
  await page.addInitScript(() => {
    const state = window as Window & { __nebulaVoiceAudioActive?: boolean };
    state.__nebulaVoiceAudioActive = true;
    const track = { enabled: true, stop() {} };
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia: async () => ({ getAudioTracks: () => [track], getTracks: () => [track] }) } });
    class Meter {
      createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      createAnalyser() { return { fftSize: 512, connect() {}, disconnect() {}, getByteTimeDomainData(samples: Uint8Array) { samples.fill(state.__nebulaVoiceAudioActive ? 180 : 128); } }; }
      createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
      destination = {};
      async resume() {}
      async close() {}
    }
    Object.defineProperty(window, "AudioContext", { configurable: true, value: Meter });
    class Events extends EventTarget {
      readyState = "open";
      send(raw: string) {
        if (JSON.parse(raw).type === "session.close") queueMicrotask(() => this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "session.closed" }) })));
      }
      close() { this.readyState = "closed"; this.dispatchEvent(new Event("close")); }
    }
    class Peer extends EventTarget {
      channel = new Events();
      iceGatheringState = "complete";
      connectionState = "connected";
      localDescription = { sdp: "v=0\r\nmock-offer" };
      createDataChannel() { Object.assign(window, { __nebulaVoiceTestChannel: this.channel }); return this.channel; }
      addTrack() { return {}; }
      async createOffer() { return { type: "offer", sdp: "v=0\r\nmock-offer" }; }
      async setLocalDescription() {}
      async setRemoteDescription() { queueMicrotask(() => this.channel.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "session.started" }) }))); }
      close() {}
    }
    Object.defineProperty(window, "RTCPeerConnection", { configurable: true, value: Peer });
  });
  let rejectReconnect = false;
  let liveSessions = 0;
  await page.route("**/api/v1/voice/session", route => rejectReconnect
    ? route.fulfill({ status: 503, json: { detail: "GPT-Live needs a direct OpenAI API key." } })
    : route.fulfill({ status: 200, json: { session_id: `live-test-${++liveSessions}`, sdp: "answer", auto_pause_seconds: 10 } }));
  await page.route(/\/api\/v1\/voice\/work(?:\/.*)?\?/, route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chats/chat-voice")) return route.fulfill({ status: 200, json: { id: "chat-voice", title: "Surface review", url: "/chat", recent_messages: [{ role: "assistant", content: "Reviewing current scope" }] } });
    return route.fulfill({ status: 200, json: { project: { id: "scratch-project", name: "Scratch Project" }, chats: [
      { id: "chat-voice", title: "Surface review", backend: "harness", model: "fixture", state: "working", url: "/chat" },
      ...[2, 3, 4].map(index => ({ id: `chat-${index}`, title: `Research agent ${index}`, backend: "harness", model: "fixture", state: "ready", url: "/chat" })),
    ], missions: [{ id: "mission-voice", name: "Audit scope", status: "running", backend: "harness", updated_at: "now", url: "/mission" }], attention: [{ kind: "approval", action_id: "approval-voice", owner_kind: "chat", owner_id: "chat-voice", owner: "Code agent", summary: "write_file", url: "/chat" }], more_chats: false, more_missions: false } });
  });
  await openWorkspace(page, "/", "Workbench");
  await page.getByRole("button", { name: "Open Butler" }).click();
  await page.getByRole("button", { name: "Start Butler Voice" }).click();
  const voice = page.getByRole("dialog", { name: "Butler Voice" });
  await expect(voice).toBeVisible();
  await expect(voice.getByRole("status").filter({ hasText: "Listening" })).toBeVisible();
  await expect.poll(() => voice.getByTestId("voice-orb").evaluate(element => Number.parseFloat(getComputedStyle(element).scale))).toBeGreaterThan(1.02);
  await expect(voice.getByText("Audit scope")).toBeVisible();
  await expect(voice.getByText("1 needs attention")).toBeVisible();
  await voice.getByRole("button", { name: /Surface review/ }).click();
  await expect(voice.getByText("Reviewing current scope")).toBeVisible();
  await voice.getByRole("button", { name: "Speaker output" }).click();
  await expect(voice.getByRole("group", { name: "Speaker audio" })).toContainText("No speaker stream is connected");
  await expect(voice.getByRole("button", { name: "Pause to reconnect" })).toBeVisible();
  await voice.getByRole("button", { name: "Collapse speaker settings" }).click();
  const input = voice.getByRole("button", { name: "Microphone input" });
  await input.click();
  await expect(voice.getByRole("group", { name: "Microphone input" })).toBeVisible();
  await voice.getByRole("button", { name: "Collapse input settings" }).click();
  await expect(input).toHaveAttribute("aria-expanded", "false");
  await expect(input).toBeFocused();
  const shortRequest = "Can you check the progress of the active goal and tell me if the parent agent needs anything?";
  await page.evaluate((caption) => {
    const channel = (window as Window & { __nebulaVoiceTestChannel?: EventTarget }).__nebulaVoiceTestChannel;
    if (!channel) throw new Error("Voice test channel is unavailable");
    channel.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type: "session.input_transcript.delta", delta: caption }) }));
  }, shortRequest);
  const shortTranscript = voice.getByText(shortRequest);
  await expect(shortTranscript).toBeVisible();
  expect(await shortTranscript.evaluate(element => element.scrollHeight - element.clientHeight)).toBeLessThanOrEqual(1);
  await page.evaluate(() => {
    const channel = (window as Window & { __nebulaVoiceTestChannel?: EventTarget }).__nebulaVoiceTestChannel;
    if (!channel) throw new Error("Voice test channel is unavailable");
    const emit = (type: string, delta: string) => channel.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({ type, delta }) }));
    emit("session.input_transcript.delta", "An earlier request about project scope and active work. ".repeat(7) + "Please check the current goal now.");
    emit("session.output_transcript.delta", "An earlier explanation about Butler's available actions. ".repeat(7) + "I am checking the current goal.");
  });
  const youTranscript = voice.getByRole("button", { name: "Show full You transcript" });
  const nebulaTranscript = voice.getByRole("button", { name: "Show full Nebula transcript" });
  await expect(youTranscript).toBeVisible();
  await expect(nebulaTranscript).toBeVisible();
  await expect(voice.getByText(/Please check the current goal now/)).toBeVisible();
  await youTranscript.click();
  await expect(voice.getByText(/An earlier request about project scope/)).toBeVisible();
  await voice.getByRole("button", { name: "Collapse your transcript" }).click();
  const transcript = voice.locator('[aria-label="Voice transcript"]');
  expect(await transcript.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  const transcriptBounds = await transcript.boundingBox();
  const footerBounds = await voice.locator("footer").boundingBox();
  expect(footerBounds!.y).toBeGreaterThanOrEqual(transcriptBounds!.y + transcriptBounds!.height - 1);
  const workBounds = await voice.getByRole("complementary", { name: "Project work" }).boundingBox();
  expect(footerBounds!.y).toBeGreaterThanOrEqual(workBounds!.y + workBounds!.height - 1);
  if (test.info().project.name === "desktop") {
    await page.setViewportSize({ width: 1600, height: 1050 });
    const wideTranscript = await transcript.boundingBox();
    const wideFooter = await voice.locator("footer").boundingBox();
    expect(wideFooter!.y).toBeGreaterThanOrEqual(wideTranscript!.y + wideTranscript!.height - 1);
    const wideWork = await voice.getByRole("complementary", { name: "Project work" }).boundingBox();
    expect(wideFooter!.y).toBeGreaterThanOrEqual(wideWork!.y + wideWork!.height - 1);
  }
  await voice.evaluate(element => { element.scrollTop = 0; });
  const orb = await voice.getByTestId("voice-orb").boundingBox();
  expect(orb).toBeTruthy();
  expect(Math.abs(orb!.x + orb!.width / 2 - page.viewportSize()!.width / 2)).toBeLessThanOrEqual(12);
  if (page.viewportSize()!.width <= 760 || (page.viewportSize()!.height <= 500 && await page.evaluate(() => matchMedia("(pointer: coarse)").matches))) {
    const exit = await voice.getByRole("button", { name: "Exit voice mode" }).boundingBox();
    expect(orb!.y).toBeGreaterThanOrEqual(exit!.y + exit!.height);
  }
  await page.evaluate(() => { (window as Window & { __nebulaVoiceAudioActive?: boolean }).__nebulaVoiceAudioActive = false; });
  await expect(voice.getByRole("status").filter({ hasText: "Voice paused" })).toBeVisible({ timeout: 15_000 });
  await expect(voice.getByRole("button", { name: /Surface review/ })).toBeVisible();
  expect(liveSessions).toBe(1);
  if (page.viewportSize()!.width <= 760) rejectReconnect = true;
  await voice.getByRole("button", { name: "Resume Voice" }).click();
  if (rejectReconnect) {
    await expect(voice.getByRole("alert")).toContainText("direct OpenAI API key");
    await voice.evaluate(element => { element.scrollTop = 0; });
    const errorOrb = await voice.getByTestId("voice-orb").boundingBox();
    const errorExit = await voice.getByRole("button", { name: "Exit voice mode" }).boundingBox();
    expect(errorOrb!.y).toBeGreaterThanOrEqual(errorExit!.y + errorExit!.height);
  } else {
    await expect(voice.getByRole("status").filter({ hasText: "Listening" })).toBeVisible();
    expect(liveSessions).toBe(2);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const close = voice.getByRole("button", { name: "Exit voice mode" });
  const rect = await close.boundingBox();
  expectTouchTarget(rect?.width, "Voice exit width");
  expectTouchTarget(rect?.height, "Voice exit height");
  const scan = await new AxeBuilder({ page }).include('[role="dialog"][aria-label="Butler Voice"]').analyze();
  expect(scan.violations).toEqual([]);
  await close.click();
  await expect(voice).toHaveCount(0);
});

reloadTest("assistant popup Butler separates Chat, Work, and More without losing the draft", async ({ page }) => {
  await installTruthfulCore(page);
  await openWorkspace(page, "/settings", "Settings");
  await page.getByRole("button", { name: "Open Butler" }).click();
  const butler = page.getByRole("dialog", { name: "Butler" });
  const composer = butler.getByRole("textbox", { name: "Ask Butler a question" });
  await expect(butler.getByRole("button", { name: "Chat" })).toHaveAttribute("aria-current", "page");
  await expect(butler.getByRole("region", { name: "Chat" })).toBeVisible();
  await expect(butler.getByText("Ask Butler", { exact: true })).toBeVisible();
  const voice = butler.getByRole("button", { name: "Start Butler Voice" });
  const settings = butler.getByRole("button", { name: "Butler settings" });
  const hide = butler.getByRole("button", { name: "Hide Butler" });
  const close = butler.getByRole("button", { name: "Close Butler" });
  const voiceBox = await voice.boundingBox();
  const settingsBox = await settings.boundingBox();
  const hideBox = await hide.boundingBox();
  const closeBox = await close.boundingBox();
  expect(voiceBox && settingsBox && hideBox && closeBox && voiceBox.x < settingsBox.x && settingsBox.x < hideBox.x && hideBox.x < closeBox.x).toBe(true);
  expectTouchTarget(voiceBox?.width, "Start Butler Voice width");
  expectTouchTarget(voiceBox?.height, "Start Butler Voice height");
  await expect(voice).toHaveText("");
  await expect(voice.locator("svg")).toHaveCount(1);
  await expect(voice).toHaveAttribute("title", "Start Butler Voice");
  expectTouchTarget(hideBox?.width, "Hide Butler width");
  expectTouchTarget(hideBox?.height, "Hide Butler height");
  await expect(hide).toHaveText("");
  await expect(hide.locator("svg")).toHaveCount(1);
  await composer.fill("Draft stays with Butler");
  await butler.getByRole("button", { name: "Work" }).click();
  await expect(butler.getByRole("region", { name: "Butler oversight" })).toBeVisible();
  await expect(composer).toHaveValue("Draft stays with Butler");
  await butler.getByRole("button", { name: "More" }).click();
  await expect(voice).toBeVisible();
  await expect(butler.getByRole("region", { name: "More" }).getByRole("button", { name: "Start Butler Voice" })).toHaveCount(0);
  await expect(butler.getByRole("region", { name: "Butler memory" })).toBeVisible();
  await expect(butler.getByText("Settings I can help with")).toBeVisible();
  await butler.getByRole("button", { name: "Chat" }).click();
  await expect(composer).toHaveValue("Draft stays with Butler");
  await composer.focus();
  await expect(composer).toBeFocused();
  const panel = await butler.boundingBox();
  const input = await composer.boundingBox();
  expect(panel && input && input.y + input.height <= panel.y + panel.height).toBe(true);
  const visualBottom = await page.evaluate(() => (visualViewport?.offsetTop ?? 0) + (visualViewport?.height ?? innerHeight));
  expect(input && input.y + input.height <= visualBottom + 1).toBe(true);
  const portrait = page.viewportSize()!;
  if (portrait.width <= 430) {
    expect(panel!.x).toBeGreaterThanOrEqual(8);
    expect(panel!.x + panel!.width).toBeLessThanOrEqual(portrait.width - 8);
    expect(panel!.y).toBeGreaterThanOrEqual(40);
    expect(panel!.height).toBeLessThanOrEqual(portrait.height * 0.8);
    await expect(page.getByRole("button", { name: "Dismiss Butler panel" })).toBeVisible();
    await page.setViewportSize({ width: portrait.width, height: 430 });
    const keyboardPanel = await butler.boundingBox();
    const keyboardInput = await composer.boundingBox();
    expect(keyboardPanel!.y).toBeGreaterThanOrEqual(8);
    expect(keyboardInput!.y + keyboardInput!.height).toBeLessThanOrEqual(431);
    await page.setViewportSize(portrait);
    await page.evaluate(() => {
      const original = Object.getOwnPropertyDescriptor(window, "visualViewport");
      const simulated = Object.assign(new EventTarget(), {
        width: innerWidth, height: 320, offsetLeft: 0, offsetTop: 120, pageLeft: 0, pageTop: 120, scale: 1,
      });
      Object.defineProperty(window, "visualViewport", { configurable: true, value: simulated });
      (window as Window & { restoreButlerViewport?: () => void }).restoreButlerViewport = () => {
        if (original) Object.defineProperty(window, "visualViewport", original);
        else delete (window as Window & { visualViewport?: VisualViewport }).visualViewport;
        window.dispatchEvent(new Event("resize"));
      };
      window.dispatchEvent(new Event("resize"));
    });
    const shiftedPanel = await butler.boundingBox();
    const shiftedInput = await composer.boundingBox();
    expect(shiftedPanel!.y).toBeGreaterThanOrEqual(120);
    expect(shiftedPanel!.y + shiftedPanel!.height).toBeLessThanOrEqual(440);
    expect(shiftedInput!.y + shiftedInput!.height).toBeLessThanOrEqual(440);
    await page.evaluate(() => (window as Window & { restoreButlerViewport?: () => void }).restoreButlerViewport?.());
  }
  expect(await butler.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  for (const name of ["Chat", "Work", "More"]) {
    const button = await butler.getByRole("button", { name }).boundingBox();
    expectTouchTarget(button?.height, `${name} tab height`);
  }
  expect((await new AxeBuilder({ page }).include('[role="dialog"][aria-label="Butler"]').analyze()).violations).toEqual([]);
  if (portrait.width <= 430) {
    await page.setViewportSize({ width: 844, height: 390 });
    await expect.poll(async () => butler.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    const landscapePanel = await butler.boundingBox();
    const landscapeInput = await composer.boundingBox();
    expect(landscapePanel && landscapeInput && landscapeInput.y + landscapeInput.height <= landscapePanel.y + landscapePanel.height).toBe(true);
    await page.setViewportSize(portrait);
  }
  await hide.click();
  await expect(page.getByRole("button", { name: "Show Butler" })).toBeVisible();
  await page.getByRole("button", { name: "Show Butler" }).click();
  await expect(composer).toHaveValue("Draft stays with Butler");
  if (portrait.width <= 430) {
    await page.getByRole("button", { name: "Dismiss Butler panel" }).click({ position: { x: 8, y: 8 } });
    await expect(butler).toBeHidden();
    await page.getByRole("button", { name: "Show Butler" }).click();
    await expect(composer).toHaveValue("Draft stays with Butler");
  }
  await butler.getByRole("button", { name: "Close Butler" }).click();
  await page.getByRole("button", { name: "Open Butler" }).click();
  await expect(butler.getByRole("button", { name: "Chat" })).toHaveAttribute("aria-current", "page");
  await expect(composer).toHaveValue("Draft stays with Butler");
});

reloadTest("stabilization Butler opens from every screen and changes this device theme", async ({ page }) => {
  let policyMode: "docker" | "host" = "docker";
  let savedRequest: Record<string, unknown> | undefined;
  await page.route("**/api/v1/engagements/scratch-project/automation-policy", async (route) => {
    if (route.request().method() === "PUT") {
      savedRequest = route.request().postDataJSON() as Record<string, unknown>;
      policyMode = savedRequest.execution_mode === "host" ? "host" : "docker";
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      ...entity, revision: policyMode === "host" ? 2 : 1, id: "automation-policy-scratch",
      engagement_id: "scratch-project", execution_mode: policyMode,
      host_access_acknowledged: policyMode === "host", approval_policy: "always",
      network_enabled: false, runner_profile_id: "local", vpn_profile_id: null,
      max_timeout_ms: 300000,
    }) });
  });
  await openWorkspace(page, "/settings", "Settings");
  const open = page.getByRole("button", { name: "Open Butler" });
  await expect(open).toBeVisible();
  const target = await open.boundingBox();
  expectTouchTarget(target?.width, "Butler launcher width");
  expectTouchTarget(target?.height, "Butler launcher height");
  await open.click();
  const assistant = page.getByRole("dialog", { name: "Butler" });
  await expect(assistant).toBeVisible();
  await expect(assistant.getByRole("button", { name: "Chat" })).toHaveAttribute("aria-current", "page");
  await assistant.getByRole("button", { name: "Work" }).click();
  await expect(assistant.getByRole("button", { name: "Work" })).toHaveAttribute("aria-current", "page");
  await assistant.getByRole("button", { name: "More" }).click();
  const assistantA11y = await new AxeBuilder({ page }).include('[role="dialog"][aria-label="Butler"]').analyze();
  expect(assistantA11y.violations).toEqual([]);
  await assistant.getByText("Settings I can help with").click();
  await assistant.getByRole("button", { name: "Light", exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  for (const [label, theme] of [["Glacier", "glacier"], ["Amber", "amber"], ["Zero Classic", "zero-classic"], ["Light", "light"]] as const) {
    await assistant.getByRole("button", { name: label, exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
  }
  await assistant.getByRole("button", { name: "Hide Butler" }).click();
  await expect(page.getByRole("button", { name: "Show Butler" })).toBeVisible();
  await page.goto("/");
  await expect(page.getByRole("button", { name: "Open Butler" })).toBeVisible();
  await page.getByRole("button", { name: "Open Butler" }).click();
  const reopenedAssistant = page.getByRole("dialog", { name: "Butler" });
  await expect(reopenedAssistant).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).fill("change to zero theme");
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).press("Enter");
  const appearanceLens = page.getByRole("dialog", { name: "Appearance and theme" });
  await expect(appearanceLens).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
  await expect(appearanceLens).toHaveCount(0, { timeout: 4000 });
  await expect(reopenedAssistant).toContainText("Changed this device to Zero Dark");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
  await page.getByRole("button", { name: "Open Butler" }).click();
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).fill("change it to the light theme");
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).press("Enter");
  const lightLens = page.getByRole("dialog", { name: "Appearance and theme" });
  await expect(lightLens).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await expect(lightLens).toHaveCount(0, { timeout: 4000 });
  await expect(reopenedAssistant).toContainText("Changed this device to Light. The choice is saved in this browser.");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("button", { name: "Open Butler" }).click();
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).fill("open MCP servers");
  await reopenedAssistant.getByRole("textbox", { name: "Ask Butler a question" }).press("Enter");
  await expect(page.getByRole("dialog", { name: "MCP servers" })).toBeVisible();
  expect(new URL(page.url()).pathname).not.toBe("/settings");
  await page.getByRole("button", { name: "Close setting" }).click();
  await page.getByRole("button", { name: "Show Butler" }).click();
  await expect(page.getByRole("dialog", { name: "Butler" })).toContainText("Scratch Project");
  const modeComposer = page.getByRole("textbox", { name: "Ask Butler a question" });
  await modeComposer.fill("open project policy and change from dockermode to host mode");
  await modeComposer.press("Enter");
  const policyLens = page.getByRole("dialog", { name: "Project policy and network scope" });
  await expect(policyLens).toBeVisible();
  await expect(page.getByRole("heading", { name: "Switch Scratch Project to Host mode?" })).toBeVisible();
  expect(savedRequest).toBeUndefined();
  await page.getByRole("button", { name: "Switch to Host mode" }).click();
  await expect(policyLens.getByRole("combobox", { name: "Project execution mode" })).toHaveValue("host");
  await expect(policyLens.getByText("Scratch Project saved in Host mode for new sessions.")).toBeVisible();
  expect(savedRequest).toMatchObject({ execution_mode: "host", host_access_acknowledged: true, approval_policy: "always", expected_revision: 1 });
  await expect(policyLens).toHaveCount(0, { timeout: 5000 });
  await expect(page.getByRole("dialog", { name: "Butler" })).toContainText("Scratch Project is now in Host mode for new sessions");
});

reloadTest("assistant popup Butler live status follows saved work without losing the composer", async ({ page }) => {
  await installTruthfulCore(page);
  const sessionId = "butler-live-status";
  const provider = {
    ...entity, id: "butler-status-provider", name: "Butler status model", provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true,
    model_allowlist: ["status-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "status-model" },
  };
  const session = { ...entity, id: sessionId, engagement_id: "scratch-project", title: "Butler",
    backend: "provider", provider_profile_id: provider.id, model: "status-model", metadata: { control_assistant: true } };
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["status-model"] } });
    if (path.endsWith("/chat/control-assistant/session")) return route.fulfill({ json: session });
    if (path.endsWith(`/chat-sessions/${sessionId}/assistant-config`)) return route.fulfill({ json: {
      session_id: sessionId, revision: 1, settings: { backend: "provider", profile_id: provider.id, model: "status-model", tools_enabled: true },
    } });
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) return route.fulfill({ json: [] });
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) return route.fulfill({ json: null });
    return route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    const frame = (event: unknown) => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const browser = globalThis as typeof globalThis & { __butlerStatusEmit?: (event: unknown, done?: boolean) => void };
          browser.__butlerStatusEmit = (event, done = false) => { controller.enqueue(frame(event)); if (done) controller.close(); };
          controller.enqueue(frame({ type: "started", provider_id: "butler-status-provider", model: "status-model",
            session_id: "butler-live-status", turn_id: "butler-status-turn" }));
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });
  await openWorkspace(page, "/settings", "Settings");
  await page.getByRole("button", { name: "Open Butler" }).click();
  const butler = page.getByRole("dialog", { name: "Butler" });
  const composer = butler.getByRole("textbox", { name: "Ask Butler a question" });
  await composer.fill("Check the agents");
  await composer.press("Enter");
  const activity = butler.getByRole("region", { name: "Butler activity" });
  await expect(activity).toContainText("Butler is working");
  await expect(composer).toBeDisabled();
  await page.evaluate(() => (globalThis as typeof globalThis & { __butlerStatusEmit: (event: unknown) => void }).__butlerStatusEmit({
    type: "tool_started", turn_id: "butler-status-turn", tool_call_id: "report-call",
    capability: "nebula.work.overview", display_name: "Inspect current agent reports", arguments: {}, step: 1,
  }));
  await expect(activity).toContainText("Using Inspect current agent reports");
  await butler.getByRole("button", { name: "More" }).click();
  if (await butler.getByRole("button", { name: "Hide Butler" }).isVisible()) {
    await butler.getByRole("button", { name: "Hide Butler" }).click();
    await page.getByRole("button", { name: "Show Butler" }).click();
  } else {
    await butler.getByRole("button", { name: "Close Butler" }).click();
    await page.getByRole("button", { name: "Open Butler" }).click();
  }
  await expect(activity).toContainText("Using Inspect current agent reports");
  await page.evaluate(() => (globalThis as typeof globalThis & { __butlerStatusEmit: (event: unknown) => void }).__butlerStatusEmit({
    type: "tool_completed", turn_id: "butler-status-turn", tool_call_id: "report-call",
    capability: "nebula.work.overview", display_name: "Inspect current agent reports", status: "complete",
    summary: "Read reports", evidence_ids: [], artifacts: [], step: 1,
  }));
  await expect(activity).toContainText("Finished Inspect current agent reports");
  const work = butler.getByRole("region", { name: "Butler's work" });
  const workHeader = work.locator(".work-header");
  expectTouchTarget((await workHeader.boundingBox())?.height, "Butler work header height");
  await workHeader.click();
  await expect(work.getByRole("list", { name: "Work, oldest first" })).toContainText("Inspect current agent reports");
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  const geometry = await activity.evaluate(element => ({right: element.getBoundingClientRect().right, scroll: element.scrollWidth, client: element.clientWidth}));
  expect(geometry.right).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
  expect(geometry.scroll - geometry.client).toBeLessThanOrEqual(1);
  expect((await new AxeBuilder({ page }).include('[aria-label="Butler activity"]').analyze()).violations).toEqual([]);
  await page.evaluate(() => (globalThis as typeof globalThis & { __butlerStatusEmit: (event: unknown, done?: boolean) => void }).__butlerStatusEmit({
    type: "done", provider_id: "butler-status-provider", model: "status-model", session_id: "butler-live-status",
    turn_id: "butler-status-turn", message: { id: "answer", role: "assistant", content: "The agents are working." },
    usage: { input_tokens: 5, output_tokens: 5, total_tokens: 10 }, finish_reason: "stop", citations: [],
  }, true));
  await butler.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(butler.getByText("The agents are working.")).toBeVisible();
  await expect(activity).toHaveCount(0);
  await expect(composer).toBeEnabled();
});

reloadTest("stabilization Butler applies a model-selected device-theme tool receipt", async ({ page }) => {
  const provider = {
    ...entity, id: "provider-theme-action", name: "Theme action provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["theme-action-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "theme-action-model" },
  };
  await page.route(/\/api\/v1\/providers(?:\?|$)/, route => route.fulfill({ json: [provider] }));
  await page.route(`**/api/v1/providers/${provider.id}/health`, route => route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["theme-action-model"] } }));
  await installButlerSession(page, provider.id, "theme-action-model", "theme-action-session");
  let requested = false;
  await page.route("**/api/v1/chat/completions", route => {
    const request = route.request().postDataJSON() as { control_assistant?: boolean };
    requested = request.control_assistant === true;
    const events = [
      { type: "started", provider_id: provider.id, model: "theme-action-model", session_id: "theme-action-session", turn_id: "theme-action-turn" },
      { type: "tool_completed", harness_turn_id: "theme-action-turn", item_id: "theme-action-call",
        tool_name: "nebula_settings_set_device_theme_1234567890abcdef", server_id: "nebula",
        payload: { toolCallId: "theme-action-call", status: "completed", rawOutput: { output: { OkayOutput: JSON.stringify({ state: "pending_browser_apply",
          client_action: { kind: "device_theme", theme: "zero-dark" } }) } } } },
      { type: "done", provider_id: provider.id, model: "theme-action-model", session_id: "theme-action-session", turn_id: "theme-action-turn",
        message: { id: "theme-action-answer", role: "assistant", content: "Applying Zero Dark on this device. " + "Checking the requested display setting. ".repeat(40) },
        usage: { input_tokens: 4, output_tokens: 4, total_tokens: 8 }, finish_reason: "stop", citations: [] },
    ];
    return route.fulfill({ status: 200, contentType: "text/event-stream", body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join("") });
  });
  await openWorkspace(page, "/settings", "Settings");
  await page.evaluate(() => localStorage.setItem("nebula.theme", "light"));
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("button", { name: "Open Butler" }).click();
  const assistant = page.getByRole("dialog", { name: "Butler" });
  await assistant.getByRole("textbox", { name: "Ask Butler a question" }).fill("could you make the screen look like Nebula Zero?");
  await assistant.getByRole("textbox", { name: "Ask Butler a question" }).press("Enter");
  await expect.poll(() => requested).toBe(true);
  const appearance = page.getByRole("dialog", { name: "Appearance and theme" });
  await expect(appearance).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
  await expect(appearance.getByRole("button", { name: /Zero Dark/ })).toHaveAttribute("aria-pressed", "true");
  await expect(appearance).toHaveCount(0, { timeout: 4000 });
  await expect(assistant).toContainText("Changed this device to Zero Dark");
  await expect(assistant.getByText(/Changed this device to Zero Dark/)).toBeInViewport();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
});

reloadTest("stabilization Butler follows a model-selected Projects navigation receipt", async ({ page }) => {
  const provider = {
    ...entity, id: "provider-navigation-action", name: "Navigation action provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["navigation-action-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "navigation-action-model" },
  };
  await page.route(/\/api\/v1\/providers(?:\?|$)/, route => route.fulfill({ json: [provider] }));
  await page.route(`**/api/v1/providers/${provider.id}/health`, route => route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["navigation-action-model"] } }));
  await installButlerSession(page, provider.id, "navigation-action-model", "navigation-action-session");
  let requested = false;
  await page.route("**/api/v1/chat/completions", route => {
    requested = (route.request().postDataJSON() as { control_assistant?: boolean }).control_assistant === true;
    const events = [
      { type: "started", provider_id: provider.id, model: "navigation-action-model", session_id: "navigation-action-session", turn_id: "navigation-action-turn" },
      { type: "tool_completed", harness_turn_id: "navigation-action-turn", item_id: "navigation-action-call",
        tool_name: "nebula_navigate_open_1234567890abcdef", server_id: "nebula",
        payload: { toolCallId: "navigation-action-call", status: "completed", rawOutput: { output: { OkayOutput: JSON.stringify({ state: "pending_browser_apply",
          client_action: { kind: "navigate", destination_id: "projects" } }) } } } },
      { type: "done", provider_id: provider.id, model: "navigation-action-model", session_id: "navigation-action-session", turn_id: "navigation-action-turn",
        message: { id: "navigation-action-answer", role: "assistant", content: "Opening All projects." },
        usage: { input_tokens: 4, output_tokens: 4, total_tokens: 8 }, finish_reason: "stop", citations: [] },
    ];
    return route.fulfill({ status: 200, contentType: "text/event-stream", body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join("") });
  });
  await openWorkspace(page, "/settings", "Settings");
  await page.getByRole("button", { name: "Open Butler" }).click();
  const assistant = page.getByRole("dialog", { name: "Butler" });
  const composer = assistant.getByRole("textbox", { name: "Ask Butler a question" });
  await composer.fill("Locate the place with everything I've built");
  await composer.press("Enter");
  await expect.poll(() => requested).toBe(true);
  await expect(page).toHaveURL(/\/projects$/);
  await expect(page.getByRole("heading", { name: "All projects" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Show Butler" })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "All projects" })).toBeVisible();
});

reloadTest("stabilization Butler launcher stays in shared chrome without covering the Zero dock", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("nebula.theme", "zero-dark"));
  await openWorkspace(page, "/settings", "Settings");
  const topBar = page.locator(".top-bar");
  const launcher = topBar.getByRole("button", { name: "Open Butler" });
  await expect(launcher).toBeVisible();
  expectTouchTarget((await launcher.boundingBox())?.width, "Assistant launcher width");
  expectTouchTarget((await launcher.boundingBox())?.height, "Assistant launcher height");
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
  if ((page.viewportSize()?.width ?? 0) > 760) {
    const gear = await page.locator(".zero-anchor-dock .settings-nav-item").boundingBox();
    const assistant = await launcher.boundingBox();
    expect(assistant && gear && assistant.y + assistant.height < gear.y).toBe(true);
  }
  await launcher.click();
  const assistant = page.getByRole("dialog", { name: "Butler" });
  await expect(assistant).toBeVisible();
  await assistant.getByRole("button", { name: "More" }).click();
  await assistant.getByRole("button", { name: "Hide Butler" }).click();
  await expect(topBar.getByRole("button", { name: "Show Butler" })).toBeVisible();

  if ((page.viewportSize()?.width ?? 0) <= 760) {
    await openWorkspace(page, "/?view=chat", "Workbench");
    const mobileNav = page.getByRole("navigation", { name: "Mobile operator navigation" });
    await expect(mobileNav.getByRole("button")).toHaveCount(5);
    const mobileLauncher = mobileNav.getByRole("button", { name: "Show Butler" });
    await expect(mobileLauncher).toBeVisible();
    expectTouchTarget((await mobileLauncher.boundingBox())?.width, "Mobile assistant launcher width");
    await mobileLauncher.click();
    await expect(assistant).toBeVisible();
    await assistant.getByRole("button", { name: "Close Butler" }).click();
    await mobileNav.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
    await expect(page.locator(".sessions-page.full-screen .session-toolbar").getByRole("button", { name: "Open Butler" })).toBeVisible();
  }
});

test("theme picker previews and persists every color palette", async ({ page }, testInfo) => {
  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings" }).click();
  await page.getByText("Identity & Security", { exact: true }).click();
  const appearance = page.locator("#appearance-settings");
  const paletteTokens = [
    "--canvas", "--surface", "--surface-muted", "--surface-raised", "--surface-overlay", "--surface-hover",
    "--text", "--text-strong", "--muted", "--muted-strong", "--border", "--border-soft",
    "--blue", "--blue-bright", "--blue-muted", "--green", "--green-muted", "--violet",
    "--yellow", "--orange", "--red", "--red-muted", "--focus", "--action-primary",
    "--action-primary-hover", "--action-primary-pressed", "--action-primary-text", "--shadow",
  ];
  let darkPalette: Record<string, string> | undefined;
  let darkShellColors: { top: string; navigation: string } | undefined;

  for (const [label, theme, zeroShell] of [
    ["Light", "light", false],
    ["Dark", "dark", false],
    ["Glacier", "glacier", false],
    ["Amber", "amber", false],
    ["Zero Light", "zero-light", true],
    ["Zero Dark", "zero-dark", true],
    ["Zero Classic", "zero-classic", true],
    ["Studio Dark", "studio-dark", false],
    ["Quiet Lens", "quiet-lens", false],
  ] as const) {
    const option = appearance.getByRole("button", { name: label, exact: true });
    await expect(option.locator(".theme-preview")).toBeVisible();
    expect((await option.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await option.click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    await expect(option).toHaveAttribute("aria-pressed", "true");
    if (zeroShell) await expect(page.locator(".app-shell")).toHaveClass(/zero-layer-shell/);
    else await expect(page.locator(".app-shell")).not.toHaveClass(/zero-layer-shell/);
    expect(await page.evaluate(() => localStorage.getItem("nebula.theme"))).toBe(theme);
    if (theme === "dark" || theme === "zero-dark") {
      const palette = await page.evaluate((tokens) => Object.fromEntries(tokens.map((token) => [token, getComputedStyle(document.documentElement).getPropertyValue(token).trim()])), paletteTokens);
      const shellColors = await page.evaluate(() => ({
        top: getComputedStyle(document.querySelector(".top-bar")!).backgroundColor,
        navigation: getComputedStyle(document.querySelector(".side-nav")!).backgroundColor,
      }));
      if (theme === "dark") {
        darkPalette = palette;
        darkShellColors = shellColors;
      } else {
        expect(palette).toEqual(darkPalette);
        expect(shellColors).toEqual(darkShellColors);
      }
    }
    if (theme === "zero-classic" || theme === "glacier" || theme === "amber") {
      const expected = {
        "zero-classic": { canvas: "#191b1e", surface: "#24272b", accent: "#68a8ff" },
        glacier: { canvas: "#071923", surface: "#102834", accent: "#6cc9df" },
        amber: { canvas: "#1c1511", surface: "#291f19", accent: "#e7ad62" },
      }[theme];
      const palette = await page.evaluate(() => {
        const style = getComputedStyle(document.documentElement);
        return { canvas: style.getPropertyValue("--canvas").trim(), surface: style.getPropertyValue("--surface").trim(), accent: style.getPropertyValue("--blue").trim() };
      });
      expect(palette).toEqual(expected);
      if (testInfo.project.name === "desktop") await testInfo.attach(`${theme}-appearance.png`, { body: await appearance.screenshot(), contentType: "image/png" });
    }
  }

  await appearance.getByRole("button", { name: "Zero Dark", exact: true }).click();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
  await expect(page.locator(".app-shell")).toHaveClass(/zero-layer-shell/);
});

reloadTest("theme picker Quiet Lens reveals real navigation and keeps multiline chat visible", async ({ page }, testInfo) => {
  await page.clock.install();
  await page.route(/\/api\/v1\/harnesses(?:\?|$)/, route => route.fulfill({ json: [{
    ...entity, id: "quiet-lens-harness", name: "Review harness", kind: "codex_app_server",
    connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session",
    enabled: true, default_model: "review-model", privacy: { local_only: true, permits_sensitive_data: true },
    capabilities: { models: ["review-model"], checked_at: entity.updated_at, authentication_state: "verified" },
  }] }));
  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings" }).click();
  const identityGroup = page.locator("#identity-security-settings");
  const identitySummary = identityGroup.locator("summary");
  if (testInfo.project.name.startsWith("mobile-")) await identitySummary.tap();
  else await identitySummary.click();
  await expect(identityGroup).toHaveAttribute("open", "");
  await page.locator("#appearance-settings").getByRole("button", { name: "Quiet Lens" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "quiet-lens");
  await page.goto("/?view=chat");
  await expect(page.getByRole("button", { name: "Start new chat", exact: true })).toBeVisible({ timeout: 20_000 });
  const shell = page.locator(".quiet-lens-shell");
  const top = shell.locator(".top-bar");
  const side = shell.locator(".side-nav");
  const topHandle = top.getByRole("button", { name: "Open top menu" });
  const sideHandle = side.getByRole("button", { name: "Open navigation" });
  await expect(topHandle).toBeVisible();
  await expect(sideHandle).toBeVisible();
  expectTouchTarget((await topHandle.boundingBox())?.height, "Top lens target height");
  expectTouchTarget((await sideHandle.boundingBox())?.width, "Side lens target width");
  const topBounds = await topHandle.boundingBox();
  const sideBounds = await sideHandle.boundingBox();
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    expect(topBounds && sideBounds && sideBounds.x + sideBounds.width < topBounds.x).toBe(true);
  } else {
    expect(topBounds && sideBounds && topBounds.y + topBounds.height < sideBounds.y).toBe(true);
  }
  await expect(side.locator(".nav-list")).toBeHidden();

  if ((page.viewportSize()?.width ?? 1440) > 760) {
    await topHandle.hover();
    await expect(top).toHaveAttribute("data-lens-open", "true");
    const terminalTab = page.getByRole("tab", { name: "Terminal", exact: true });
    await expect(terminalTab).toBeVisible();
    await terminalTab.hover();
    await expect(top).toHaveAttribute("data-lens-open", "true");
    await expect(side.locator(".nav-list")).toBeHidden();
    await page.mouse.move(360, 310);
    await expect(top).toHaveAttribute("data-lens-open", "false");
    await topHandle.focus();
    await expect(top).toHaveAttribute("data-lens-open", "true");
    await topHandle.hover();
    await page.mouse.move(370, 320);
    await expect(top).toHaveAttribute("data-lens-open", "true");
    await expect(topHandle).toBeFocused();
    await topHandle.evaluate(element => (element as HTMLButtonElement).blur());
    await expect(top).toHaveAttribute("data-lens-open", "false");
    await sideHandle.hover();
  } else {
    await activateControl(topHandle);
    await expect(top).toHaveAttribute("data-lens-open", "true");
    await activateControl(sideHandle);
  }
  await expect(side.locator(".nav-list")).toBeVisible();
  await expect.poll(() => side.evaluate((element) => element.getBoundingClientRect().width)).toBeGreaterThanOrEqual(250);
  const brandMark = side.locator(".brand-mark img");
  await expect(brandMark).toBeVisible();
  await expect(brandMark).toHaveAttribute("src", "/nebula-logo.svg");
  expect(await brandMark.evaluate((image: HTMLImageElement) => image.complete && image.naturalWidth > 0)).toBe(true);
  await expect(side.getByRole("link", { name: "Findings" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("quiet-lens-navigation.png") });

  await page.keyboard.press("Escape");
  await expect(side.locator(".nav-list")).toBeHidden();
  await page.getByRole("button", { name: "Start new chat", exact: true }).click();
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    const conversations = page.getByRole("button", { name: "Open conversations", exact: true });
    const conversationsBounds = await conversations.boundingBox();
    const navigationBounds = await sideHandle.boundingBox();
    expect(conversationsBounds && navigationBounds && navigationBounds.y + navigationBounds.height < conversationsBounds.y).toBe(true);
    await activateControl(conversations);
    await expect(page.getByRole("complementary", { name: "Conversations" })).toBeVisible();
    await activateControl(page.getByRole("button", { name: "Close conversations" }));
  }
  const composerFrame = page.locator(".chat-studio > .chat-panel > .chat-composer");
  const composerInput = composerFrame.locator(".chat-composer-input");
  const composer = composerFrame.getByRole("textbox", { name: "Message the analyst assistant" });
  await expect(composer).toBeVisible();
  const hoverComposer = await page.evaluate(() => matchMedia("(hover: hover) and (pointer: fine)").matches);
  if (hoverComposer) {
    await page.mouse.move(360, 310);
    await expect(composerInput).toHaveCSS("opacity", "0");
    const composerLens = composerFrame.locator(".chat-composer-lens");
    await expect(composerLens).toHaveCSS("opacity", "0.72");
    if ((page.viewportSize()?.width ?? 1440) > 760) {
      const upperContour = await topHandle.locator("ellipse").boundingBox();
      const lowerContour = await composerLens.locator("ellipse").boundingBox();
      expect(upperContour && lowerContour).toBeTruthy();
      expect(lowerContour!.height).toBeCloseTo(upperContour!.height, 1);
      expect(lowerContour!.width).toBeGreaterThan(100);
      const upperStroke = await topHandle.locator("ellipse").evaluate(element => getComputedStyle(element).strokeWidth);
      const lowerStroke = await composerLens.locator("ellipse").evaluate(element => getComputedStyle(element).strokeWidth);
      expect(lowerStroke).toBe(upperStroke);
      await page.screenshot({ path: testInfo.outputPath("quiet-lens-composer-contour.png") });
    }
    await composerFrame.hover();
    await expect(composerInput).toHaveCSS("opacity", "1");
    await expect(composerLens).toHaveCSS("opacity", "0");
    await page.mouse.move(360, 310);
    await expect(composerInput).toHaveCSS("opacity", "0");
    await composer.focus();
    await expect(composerInput).toHaveCSS("opacity", "1");
  } else {
    await expect(composerInput).toHaveCSS("opacity", "1");
  }
  await composer.fill("First line\n\nThird line");
  await expect(composer).toHaveValue("First line\n\nThird line");
  await expect.poll(() => composer.evaluate((element) => element.scrollHeight - element.clientHeight)).toBeLessThanOrEqual(2);
  await composer.fill(Array.from({ length: 16 }, (_, index) => `Line ${index + 1}`).join("\n"));
  await expect.poll(() => composer.evaluate((element) => getComputedStyle(element).overflowY)).toBe("auto");
  const longDraft = await composer.evaluate((element) => ({ scrollHeight: element.scrollHeight, clientHeight: element.clientHeight, overflow: getComputedStyle(element).overflowY }));
  expect(longDraft.scrollHeight).toBeGreaterThan(longDraft.clientHeight);
  expect(longDraft.overflow).toBe("auto");
  await expect(page.locator(".chat-composer-submit")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("quiet-lens-multiline-chat.png") });
  if ((page.viewportSize()?.width ?? 1440) > 760) {
    await composer.evaluate(element => (element as HTMLTextAreaElement).blur());
    await expect(composerInput).toHaveCSS("opacity", "0");
    await composerFrame.hover();
    await expect(composerInput).toHaveCSS("opacity", "1");
    await expect(composer).toHaveValue(Array.from({ length: 16 }, (_, index) => `Line ${index + 1}`).join("\n"));

    await topHandle.hover();
    await page.getByRole("button", { name: "Enter focus mode" }).click();
    const focusToolbar = page.locator(".sessions-page.full-screen > .session-toolbar");
    const focusTabs = focusToolbar.locator(".session-tabs");
    await page.mouse.move(400, 400);
    await expect(focusTabs).toHaveCSS("opacity", "0");
    await expect(focusToolbar.locator(".toolbar-actions")).toHaveCSS("opacity", "0");
    await expect.poll(() => focusToolbar.evaluate(element => getComputedStyle(element, "::before").opacity)).toBe("0.72");
    expect(await focusToolbar.evaluate(element => Number.parseFloat(getComputedStyle(element, "::before").height))).toBeLessThanOrEqual(12);
    await page.keyboard.press("Shift+Tab");
    await expect(focusTabs).toHaveCSS("opacity", "1");
    await page.mouse.click(700, 700);
    await focusToolbar.hover();
    await expect(focusTabs).toHaveCSS("opacity", "1");
    await expect(focusToolbar.locator(".toolbar-actions")).toHaveCSS("opacity", "1");
    await page.keyboard.press("Escape");
    await expect(focusToolbar).toHaveCount(0);
    await expect(composer).toHaveValue(Array.from({ length: 16 }, (_, index) => `Line ${index + 1}`).join("\n"));
  }

  if (testInfo.project.name === "desktop") {
    const sessionId = "quiet-lens-rail-review";
    let pendingRailAction = false;
    await page.route(/\/api\/v1\/chat-sessions(?:\?|$)/, route => route.fulfill({ json: [{
      ...entity, id: sessionId, engagement_id: "scratch-project", title: "Quiet Lens rail review",
      backend: "harness", harness_profile_id: "quiet-lens-harness", harness_session_id: null,
      model: "review-model", metadata: {},
    }] }));
    await page.route(/\/api\/v1\/chat\/sessions\/quiet-lens-rail-review\/(messages|pending-turn|state)(?:\?|$)/, route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/messages")) return route.fulfill({ json: [] });
      if (path.endsWith("/pending-turn")) return route.fulfill({ json: null });
      return route.fulfill({ json: {
        schema: "nebula.session-state/v1", session_id: sessionId, revision: 1, turn_id: null,
        harness_turn_id: null, execution: pendingRailAction ? "waiting_approval" : "idle",
        busy: pendingRailAction, detail: pendingRailAction ? "Review the requested action." : "Ready for a message.",
        connection: "connected", actions: [], pending: pendingRailAction
          ? [{ id: "quiet-review-approval", turn_id: "quiet-review-turn", kind: "approval", text: "Review the requested action" }]
          : [], decisions: [],
      } });
    });
    await page.goto(`/projects/scratch-project/workbench?view=chat&session=${sessionId}`);
    const rail = page.locator(".chat-studio > .chat-studio-rail");
    await expect(rail).toBeVisible();
    await expect(shell).toHaveAttribute("data-quiet-rail", "idle");
    await page.mouse.move(360, 310);
    await expect(rail).toHaveCSS("opacity", "1");
    await expect(rail.getByRole("heading", { name: "Session" })).toHaveCSS("opacity", "0");
    const railLens = rail.locator(".chat-studio-rail-lens");
    await expect(railLens).toHaveCSS("opacity", "0.72");
    const leftContour = await sideHandle.locator("ellipse").boundingBox();
    const rightContour = await railLens.locator("ellipse").boundingBox();
    expect(leftContour && rightContour).toBeTruthy();
    expect(rightContour!.width).toBeCloseTo(leftContour!.width, 1);
    expect(rightContour!.height).toBeCloseTo(leftContour!.height, 1);
    const closedRailBounds = await rail.boundingBox();
    const railLensBounds = await railLens.boundingBox();
    expect(closedRailBounds && railLensBounds).toBeTruthy();
    expect(railLensBounds!.y).toBeGreaterThanOrEqual(closedRailBounds!.y);
    expect(railLensBounds!.y + railLensBounds!.height).toBeLessThanOrEqual(closedRailBounds!.y + closedRailBounds!.height);
    await page.screenshot({ path: testInfo.outputPath("quiet-lens-session-rail.png") });
    await page.clock.fastForward(59_000);
    await expect(shell).toHaveAttribute("data-quiet-rail", "active");
    await page.clock.fastForward(1_000);
    await expect(shell).toHaveAttribute("data-quiet-rail", "idle");
    await expect(rail).toHaveCSS("opacity", "0");
    await page.mouse.move(370, 320);
    await expect(rail).toHaveCSS("opacity", "1");
    const railBounds = await rail.boundingBox();
    expect(railBounds).not.toBeNull();
    await page.mouse.move(railBounds!.x + 8, railBounds!.y + railBounds!.height / 2);
    await expect(rail.getByRole("heading", { name: "Session" })).toHaveCSS("opacity", "0");
    await rail.hover();
    await expect(rail.getByRole("heading", { name: "Session" })).toHaveCSS("opacity", "1");
    await expect(railLens).toHaveCSS("opacity", "0");
    await page.clock.fastForward(60_000);
    await expect(shell).toHaveAttribute("data-quiet-rail", "idle");
    await expect(rail).toHaveCSS("opacity", "1");
    await page.mouse.move(370, 320);
    await expect(rail.getByRole("heading", { name: "Session" })).toHaveCSS("opacity", "0");
    await rail.getByRole("button", { name: /Session details/ }).focus();
    await page.clock.fastForward(60_000);
    await expect(shell).toHaveAttribute("data-quiet-rail", "idle");
    await expect(rail).toHaveCSS("opacity", "1");

    pendingRailAction = true;
    await page.goto(`/projects/scratch-project/workbench?view=chat&session=${sessionId}`);
    await expect(rail).toHaveAttribute("data-quiet-attention", "true");
    await expect(rail).toHaveCSS("opacity", "1");
    await expect(composerFrame).toHaveAttribute("data-quiet-attention", "true");
    await expect(composerInput).toHaveCSS("opacity", "1");
  }
});

test("theme picker keeps Zero Classic, Glacier, and Amber Workbench colors across viewports", async ({ page }, testInfo) => {
  for (const [label, theme, canvas, background, zeroShell] of [
    ["Zero Classic", "zero-classic", "#191b1e", "rgb(25, 27, 30)", true],
    ["Glacier", "glacier", "#071923", "rgb(7, 25, 35)", false],
    ["Amber", "amber", "#1c1511", "rgb(28, 21, 17)", false],
  ] as const) {
    await openWorkspace(page, "/settings#appearance-settings", "Settings");
    await page.locator("#appearance-settings").getByRole("button", { name: label, exact: true }).click();
    await openWorkspace(page, "/", "Workbench");
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    if (zeroShell) await expect(page.locator(".app-shell")).toHaveClass(/zero-layer-shell/);
    else await expect(page.locator(".app-shell")).not.toHaveClass(/zero-layer-shell/);
    expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--canvas").trim())).toBe(canvas);
    await expect(page.locator(".main-content")).toHaveCSS("background-color", background);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    if (testInfo.project.name === "desktop") await testInfo.attach(`${theme}-workbench.png`, { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  }
});

test("theme picker Studio Dark keeps the project and Workbench readable across viewports", async ({ page }, testInfo) => {
  await openWorkspace(page, "/project", "Scratch Project");
  await setTheme(page, "studio-dark");
  expect(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--blue").trim())).toBe("#b3c7d4");
  await expect(page.getByRole("region", { name: "Project orientation" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Project summary" }).locator(".metric-card")).toHaveCount(4);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    const metrics = page.getByRole("region", { name: "Project summary" }).locator(".metric-card");
    const first = await metrics.nth(0).boundingBox();
    const second = await metrics.nth(1).boundingBox();
    expect(first).not.toBeNull();
    expect(second).not.toBeNull();
    expect(Math.abs(first!.y - second!.y)).toBeLessThanOrEqual(1);
  }
  await page.screenshot({ path: testInfo.outputPath("studio-dark-project.png"), fullPage: true });

  await page.getByRole("link", { name: "Open workbench" }).click();
  await expect(page).toHaveURL(/\/workbench\?view=chat/);
  await page.getByRole("button", { name: "Start new chat" }).click();
  await expect(page.locator(".chat-studio")).toBeVisible();
  await expect(page.locator(".chat-composer")).toBeVisible();
  const composer = await page.locator(".chat-composer").boundingBox();
  expect(composer).not.toBeNull();
  expect(composer!.x).toBeGreaterThanOrEqual(0);
  expect(composer!.x + composer!.width).toBeLessThanOrEqual((page.viewportSize()?.width ?? 0) + 1);
  expect(composer!.y + composer!.height).toBeLessThanOrEqual((page.viewportSize()?.height ?? 0) + 1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("studio-dark-workbench.png") });

  if (testInfo.project.name === "desktop") await page.setViewportSize({ width: 2880, height: 1554 });
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
  } else await page.getByRole("button", { name: "Enter focus mode" }).click();
  await expect(page.locator(".sessions-page.chat-focus")).toBeVisible();
  const focusGeometry = await page.locator(".sessions-page.chat-focus").evaluate(element => {
    const root = element.getBoundingClientRect();
    const composer = element.querySelector<HTMLElement>(".chat-composer")!.getBoundingClientRect();
    const empty = element.querySelector<HTMLElement>(".chat-scroll .empty-state.compact")!.getBoundingClientRect();
    return {
      rightGap: innerWidth - root.right,
      composerOffset: composer.left + composer.width / 2 - innerWidth / 2,
      emptyOffset: empty.left + empty.width / 2 - innerWidth / 2,
      documentOverflow: document.documentElement.scrollWidth - innerWidth,
    };
  });
  expect(Math.abs(focusGeometry.rightGap)).toBeLessThanOrEqual(1);
  expect(Math.abs(focusGeometry.composerOffset)).toBeLessThanOrEqual(1);
  expect(Math.abs(focusGeometry.emptyOffset)).toBeLessThanOrEqual(1);
  expect(focusGeometry.documentOverflow).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("studio-dark-focus.png") });
});

test("Workbench omits the removed Human controlled badge in every theme", async ({ page }) => {
  await openWorkspace(page, "/", "Workbench");
  for (const theme of ["light", "dark", "zero-dark"] as const) {
    await setTheme(page, theme);
    await expect(page.getByText("Human controlled", { exact: true })).toHaveCount(0);
    await expect(page.locator('[title^="Human controlled"]')).toHaveCount(0);
  }
});

test("Light keeps the shared status and search cluster in the conventional shell", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) <= 760, "Phone widths use the mobile navigation instead of the desktop status cluster.");
  await openWorkspace(page, "/", "Workbench");
  await setTheme(page, "light");

  const ready = page.getByRole("button", { name: "Nebula Core ready" });
  const search = page.getByRole("button", { name: "Search pages, actions, and settings" });
  await expect(ready).toBeVisible();
  await expect(search).toBeVisible();
  await expect(page.locator(".app-shell")).not.toHaveClass(/zero-layer-shell/);
  await expect(page.locator(".top-bar")).not.toHaveClass(/zero-status-band/);
});

test("universal search opens a focused setting without leaving the active pane", async ({ page }) => {
  await openWorkspace(page, "/findings", "Findings");
  const search = page.getByRole("button", { name: "Search pages, actions, and settings" });
  await search.click();
  await page.getByRole("textbox", { name: "Search pages, actions, and settings" }).fill("network ports");
  await page.getByRole("option", { name: /Project policy and network scope/ }).click();

  const lens = page.getByRole("dialog", { name: "Project policy and network scope" });
  await expect(lens).toBeVisible();
  await expect(lens.getByRole("heading", { name: "Project execution policy" })).toBeVisible();
  await expect(lens.getByRole("heading", { name: "Network scope", exact: true })).toBeVisible();
  expect(new URL(page.url()).pathname).toMatch(/^\/projects\/[^/]+\/findings$/);

  const bounds = await lens.boundingBox();
  const viewport = page.viewportSize();
  expect(bounds).not.toBeNull();
  expect(viewport).not.toBeNull();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport!.width + 1);
  expect(bounds!.y).toBeGreaterThanOrEqual(0);
  expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(viewport!.height + 1);
  const groupBounds = await lens.locator("#project-policy-settings").boundingBox();
  expect(groupBounds).not.toBeNull();
  expect(groupBounds!.width).toBeGreaterThan(bounds!.width * 0.8);
  const accessibility = await new AxeBuilder({ page }).include(".settings-lens").analyze();
  expect(accessibility.violations).toEqual([]);

  await lens.getByRole("button", { name: "Done" }).click();
  await expect(lens).toBeHidden();
  await expect(search).toBeFocused();
});

test("universal search opens within the viewport and keeps the keyboard selection as results arrive", async ({ page }) => {
  let releaseSearch!: () => void;
  const searchReady = new Promise<void>((resolve) => { releaseSearch = resolve; });
  await page.route("**/api/v1/search?*", async (route) => {
    await searchReady;
    await route.fulfill({json: {
      items: [{
        ref: { project_id: "scratch-project", kind: "asset", id: "gateway", revision: 1 },
        project: "Scratch Project", label: "Network gateway", description: "Edge service",
        snippet: "", breadcrumb: "Assets", updated_at: entity.updated_at, score: 1, actions: [],
      }],
      partial_index: false,
    }});
  });
  await openWorkspace(page, "/findings", "Findings");
  const trigger = page.getByRole("button", {name: "Search pages, actions, and settings"});
  await activateControl(trigger);
  const palette = page.getByRole("dialog", {name: "Command palette"});
  const input = palette.getByRole("textbox");
  await expect(input).toBeFocused();
  const list = palette.getByRole("listbox");
  const fitsViewport = () => palette.evaluate(element => {
    const bounds = element.getBoundingClientRect();
    return bounds.top >= 0 && bounds.bottom <= (visualViewport?.height ?? innerHeight) + 1
      && bounds.left >= 0 && bounds.right <= innerWidth + 1;
  });
  expect(await fitsViewport()).toBe(true);
  expect((await new AxeBuilder({page}).include(".command-palette").analyze()).violations).toEqual([]);
  if (test.info().project.use.hasTouch) {
    const close = palette.getByRole("button", {name: "Close search"});
    const bounds = (await close.boundingBox())!;
    expectTouchTarget(bounds.width);
    expectTouchTarget(bounds.height);
    await close.tap();
    await expect(trigger).toBeFocused();
    await trigger.tap();
    await expect(input).toBeFocused();
  }

  await input.fill("go to reports");
  await input.press("ArrowDown");
  const action = list.getByRole("option", {name: /Go to Reports/});
  await expect(action).toHaveAttribute("aria-selected", "true");
  await expect(palette.getByRole("status")).toHaveText("Searching Nebula…");
  releaseSearch();
  await expect(list.getByRole("option", {name: /Network gateway/})).toBeVisible();
  await expect(action).toHaveAttribute("aria-selected", "true");
  await expect(input).toHaveAttribute("aria-activedescendant", (await action.getAttribute("id"))!);
  expect(await fitsViewport()).toBe(true);
  await input.press("Enter");
  await expect(palette).toBeHidden();
  await expect(page.getByRole("heading", {name: "Reports", exact: true})).toBeVisible();
  await expect(page).toHaveURL(/\/reports$/);
});

test("phone shell Settings descriptions wrap and clearing search returns focus", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) > 760, "Uses the phone Settings directory.");
  await openWorkspace(page, "/settings", "Settings");
  const search = page.getByRole("searchbox", {name: "Search settings"});
  await search.fill("host pressure");
  const row = page.getByRole("button", {name: /^Host pressure admission/});
  await expect(row).toBeVisible();
  const description = await row.locator("small").evaluate(element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const box = element.getBoundingClientRect();
    const lines = [...range.getClientRects()];
    return {
      wraps: lines.length > 1,
      fits: lines.every(line => line.right <= box.right + 1 && line.bottom <= box.bottom + 1),
    };
  });
  expect(description).toEqual({wraps: true, fits: true});
  await activateControl(page.getByRole("button", {name: "Clear settings search"}));
  await expect(search).toHaveValue("");
  await expect(search).toBeFocused();
  await expect(page.getByRole("button", {name: /^Model providers/})).toBeVisible();
});

test("universal search reaches shared skills and focuses that section", async ({ page }) => {
  // Findings keeps the top bar at every width; the phone Workbench replaces it with tabs.
  await openWorkspace(page, "/findings", "Findings");
  const search = page.getByRole("button", { name: "Search pages, actions, and settings" });
  await search.click();
  await page.getByRole("textbox", { name: "Search pages, actions, and settings" }).fill("skills");
  await page.getByRole("option", { name: /Shared skills/ }).click();

  const lens = page.getByRole("dialog", { name: "Shared skills" });
  const heading = lens.locator("#native-skill-settings").getByRole("heading", { name: "Shared skills" });
  await expect(heading).toBeVisible();
  await expect(heading).toBeFocused();

  await lens.getByRole("button", { name: "Done" }).click();
  await expect(lens).toBeHidden();
  await expect(search).toBeFocused();
});

test("stabilization Settings skill reads keep policy activation stable", async ({page}, testInfo) => {
  const heldReads = new Set<string>();
  let releaseReads!: () => void;
  const readGate = new Promise<void>(resolve => { releaseReads = resolve; });
  const skills = Array.from({length: 40}, (_, index) => ({name: `review-${index}`, path: `/workspace/${"long-project-folder/".repeat(8)}.agents/skills/review-${index}/SKILL.md`, source: "project"}));
  await page.route(/\/api\/v1\/skills(?:\/catalog)?(?:\?|$)/, async route => {
    const path = new URL(route.request().url()).pathname;
    heldReads.add(path);
    await readGate;
    await route.fulfill({json: path.endsWith("/catalog") ? {project_root: "/workspace/.agents/skills", managed_root: "/var/lib/nebula/.agents/skills"} : skills});
  });
  await page.route("**/api/v1/engagements/scratch-project/scope", route => route.fulfill({json: {
    ...entity, id: "scope-scratch", engagement_id: "scratch-project", revision: 3,
    allowed_cidrs: [], allowed_domains: [], allowed_urls: [], allowed_ports: [], allow_all_targets: true,
    bypass_permissions: false, not_before: null, not_after: null, prohibited_actions: [], local_only: true, max_concurrency: 1, grants: [],
  }}));
  let pointerDown = false;
  try {
    await openWorkspace(page, "/settings#models-settings", "Settings");
    await expect.poll(() => heldReads.size).toBe(2);
    const catalog = page.getByRole("region", {name: "Shared skill catalogs"});
    await expect(catalog).toHaveAttribute("aria-busy", "true");
    const policy = page.locator("#project-policy-settings");
    const summary = policy.locator(":scope > summary");
    await summary.scrollIntoViewIfNeeded();
    const flowTop = () => summary.evaluate(element => element.getBoundingClientRect().top - element.closest(".settings-detail")!.getBoundingClientRect().top);
    const beforeTop = await flowTop();
    const beforeHeight = await catalog.evaluate(element => element.getBoundingClientRect().height);
    const bounds = (await summary.boundingBox())!;
    await page.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    await page.mouse.down();
    pointerDown = true;
    releaseReads();
    await expect(catalog).toHaveAttribute("aria-busy", "false");
    await expect(catalog).toContainText("review-39");
    expect(Math.abs(await flowTop() - beforeTop)).toBeLessThanOrEqual(1);
    expect(await catalog.evaluate(element => element.getBoundingClientRect().height)).toBe(beforeHeight);
    await page.mouse.up();
    pointerDown = false;
    await expect(policy).toHaveAttribute("open");
    await expect.poll(() => new URL(page.url()).hash).toBe("#project-policy-settings");
    await expect(policy.getByRole("radio", {name: /All destinations/})).toBeChecked();

    await page.locator("#models-settings > summary").click();
    await catalog.scrollIntoViewIfNeeded();
    await catalog.focus();
    await expect(catalog).toBeFocused();
    await page.keyboard.press("End");
    await expect.poll(() => catalog.evaluate(element => element.scrollTop)).toBeGreaterThan(0);
    expect(await catalog.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    expect((await new AxeBuilder({page}).include("#native-skill-settings").analyze()).violations).toEqual([]);
    if (testInfo.project.use.hasTouch) expectTouchTarget((await summary.boundingBox())?.height);
    await activateControl(summary);
    await expect(policy).toHaveAttribute("open");
    await expect(policy.getByRole("radio", {name: /All destinations/})).toBeChecked();
  } finally {
    releaseReads();
    if (pointerDown) await page.mouse.up();
  }
});

test("stabilization Projects is the sole Work navigation destination", async ({ page }) => {
  await openWorkspace(page, "/", "Workbench");
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    const app = page.getByRole("dialog", { name: "More" }).getByRole("navigation", { name: "App" });
    await expect(app.getByRole("button", { name: "Projects" })).toBeVisible();
    await expect(app.getByRole("button", { name: "Work", exact: true })).toHaveCount(0);
    await app.getByRole("button", { name: "Projects" }).click();
    await expect.poll(() => new URL(page.url()).pathname).toBe("/projects/scratch-project");
  } else {
    const navigation = page.getByRole("complementary", { name: "Primary navigation" });
    for (const label of ["Workbench", "Findings", "Reports", "Projects", "Settings"]) {
      await expect(navigation.getByRole("link", { name: label, exact: true })).toBeVisible();
    }
    for (const stale of ["Sessions", "Missions", "Assets", "Evidence", "Knowledge", "Work"]) {
      await expect(navigation.getByRole("link", { name: stale, exact: true })).toHaveCount(0);
    }
  }
  await page.goto("/work");
  await expect.poll(() => new URL(page.url()).pathname).toBe("/projects");
  await expect(page.getByRole("heading", { name: "All projects", exact: true })).toBeVisible();
});

test("Missions explains missing runtime setup and provides a working next action", async ({ page }) => {
  await openWorkspace(page, "/?view=missions", "Workbench");

  const controls = page.getByRole("region", { name: "Mission controls" });
  await expect(controls.getByText("Missions need an enabled model provider or agent harness with a verified model.")).toBeVisible();
  await expect(controls.getByRole("link", { name: "Configure runtime" })).toHaveAttribute("href", "/settings#models-settings");
  await expect(controls.getByRole("button", { name: "Automate task" })).toBeDisabled();
  const widths = await page.locator(".session-layout.missions").evaluate((layout) => {
    const workspace = layout.querySelector<HTMLElement>(".session-workspace")!.getBoundingClientRect();
    const missions = layout.querySelector<HTMLElement>(".agents-page")!.getBoundingClientRect();
    return { layout: layout.getBoundingClientRect().width, workspace: workspace.width, missions: missions.width };
  });
  expect(widths.workspace).toBeGreaterThanOrEqual(widths.layout - 2);
  expect(widths.missions).toBeGreaterThanOrEqual(widths.workspace - 26);
});

test("mission workflow recovers after restart without operator actions", async ({ page }) => {
  const run = {
    ...entity,
    id: "mission-recovery",
    engagement_id: "scratch-project",
    objective: "Apply the reviewed change",
    status: "running",
    backend: "native",
    metadata: {
      name: "Interrupted change",
      restart_recovery: {
        required: false,
        automatic: true,
        state: "running",
        reason: "Core restarted while this API mission was active",
        unresolved_tool_call_ids: [],
        auto_continued_unknown_tool_call_ids: ["call-1"],
        effects: [{
          tool_call_id: "call-1",
          tool_name: "write_file",
          risk_class: "workspace_write",
          status_at_restart: "running",
        }],
      },
    },
  };
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/runs") && request.method() === "GET") {
      await route.fulfill({ status: 200, json: [run] });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=missions&mission=mission-recovery", "Workbench");
  const recovery = page.getByRole("status", { name: "Core is recovering this Mission" });
  await expect(recovery).toBeVisible();
  await expect(recovery).toContainText("uncertain effects are not replayed");
  await expect(page.getByRole("button", { name: "Confirm completed" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Mark failed" })).toHaveCount(0);
  await expect(page.getByLabel("Recovery note")).toHaveCount(0);
  const accessibility = await new AxeBuilder({ page }).include(".agents-page").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("mission workflow freezes harness options, stages, and URL identity", async ({ page }) => {
  const harness = {
    ...entity,
    id: "harness-mission",
    name: "Codex harness",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "codex",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "gpt-5.6-sol",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, skills: true, subagents: true },
    capabilities: {
      models: ["gpt-5.6-sol"],
      model_options: [{
        model: "gpt-5.6-sol",
        reasoning_efforts: [{ id: "high", label: "High", description: "Thorough review." }],
        default_reasoning_effort: "high",
        service_tiers: [{ id: "priority", label: "Priority", description: "Faster execution." }],
        default_service_tier: "priority",
      }],
      checked_at: entity.updated_at, authentication_state: "verified",
      harness_version: "0.149.0",
    },
  };
  let submitted: Record<string, unknown> | undefined;
  let runs: unknown[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([harness]) });
      return;
    }
    if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/runs") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(runs) });
      return;
    }
    if (path.endsWith("/missions") && request.method() === "POST") {
      submitted = request.postDataJSON() as Record<string, unknown>;
      const created = {
        ...entity,
        id: "mission-url-authority",
        engagement_id: "scratch-project",
        objective: "Review the bounded project",
        status: "queued",
        backend: "harness",
        supervisor_provider_id: null,
        supervisor_model: "gpt-5.6-sol",
        harness_profile_id: "harness-mission",
        harness_session_id: "mission-session",
        budget: {
          max_duration_seconds: null,
          max_tokens: null,
          max_cost_usd: null,
          max_tool_calls: null,
          max_artifact_queries: null,
          max_concurrency: 1,
          max_delegation_depth: 0,
          max_retries_per_task: 0,
        },
        runtime_snapshot: { runtime_options: { reasoning_effort: "high", service_tier: "priority" } },
        metadata: {
          name: "Staged security review",
          stages: [{ title: "Verify", objective: "Verify the strongest observation" }],
        },
        started_at: null,
        completed_at: null,
      };
      runs = [created];
      await route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify(created) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=missions", "Workbench");
  await page.getByRole("region", { name: "Mission controls" }).getByRole("button", { name: "Automate task" }).click();
  const dialog = page.getByRole("dialog", { name: "Automate task" });
  await dialog.getByLabel("Mission name").fill("Staged security review");
  await dialog.getByLabel("Objective", { exact: true }).first().fill("Review the bounded project");
  await dialog.getByText("Advanced", { exact: true }).click();
  await expect(dialog.getByRole("combobox", { name: "Mission runtime" })).toHaveValue("harness");
  await expect(dialog.getByRole("combobox", { name: "Mission harness effort" })).toHaveValue("high");
  await expect(dialog.getByRole("combobox", { name: "Mission harness speed" })).toHaveValue("priority");
  await expect(dialog.getByLabel("Duration (minutes)")).toHaveValue("");
  await expect(dialog.getByLabel("Token limit")).toHaveValue("");
  await expect(dialog.getByLabel("Cost limit (USD)")).toHaveValue("");
  await expect(dialog.getByLabel("Maximum execution calls")).toHaveValue("");
  await dialog.getByRole("button", { name: "Add stage" }).click();
  await dialog.getByRole("group", { name: "Stage 1" }).getByLabel("Name").fill("Verify");
  await dialog.getByRole("group", { name: "Stage 1" }).getByLabel("Objective").fill("Verify the strongest observation");
  await dialog.getByRole("button", { name: "Automate task" }).click();

  await expect.poll(() => submitted).toMatchObject({
    backend: "harness",
    harness_profile_id: "harness-mission",
    model: "gpt-5.6-sol",
    harness_reasoning_effort: "high",
    harness_service_tier: "priority",
    stages: [{ title: "Verify", objective: "Verify the strongest observation" }],
  });
  expect(submitted).not.toHaveProperty("max_duration_seconds");
  expect(submitted).not.toHaveProperty("max_tokens");
  expect(submitted).not.toHaveProperty("max_cost_usd");
  expect(submitted).not.toHaveProperty("max_tool_calls");
  await expect.poll(() => new URL(page.url()).searchParams.get("mission")).toBe("mission-url-authority");
  await expect(page.getByRole("navigation", { name: "Mission history" }).getByText("Staged security review")).toBeVisible();
  const missionLedger = page.getByRole("region", { name: "Mission activity" });
  await expect(missionLedger.getByRole("list", { name: "Work phases" }).getByText("Verify")).toBeVisible();
  await expect(missionLedger).not.toContainText("item upsert");
  const accessibility = await new AxeBuilder({ page }).include(".agents-page").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("mission result actions copy exactly and continue in assistant chat", async ({ page }) => {
  const runId = "mission-result-actions";
  const result = "**Verified result**\n\nThe bounded review is complete.";
  let discussed = false;
  await page.addInitScript(({ missionId, missionResult }) => {
    localStorage.setItem("nebula.mission", missionId);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (value: string) => {
          (globalThis as typeof globalThis & { __copiedMissionResult?: string }).__copiedMissionResult = value;
        },
      },
    });
    class MissionEventWebSocket extends EventTarget {
      static readonly CONNECTING = 0;
      static readonly OPEN = 1;
      static readonly CLOSING = 2;
      static readonly CLOSED = 3;
      readonly url: string;
      readonly protocol = "nebula.events.v1";
      readonly extensions = "";
      readonly bufferedAmount = 0;
      readonly binaryType = "blob";
      readyState = MissionEventWebSocket.CONNECTING;
      constructor(url: string | URL) {
        super();
        this.url = String(url);
        setTimeout(() => {
          this.readyState = MissionEventWebSocket.OPEN;
          this.dispatchEvent(new Event("open"));
          this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({
            kind: "event",
            event: {
              id: "mission-result-event",
              run_id: missionId,
              sequence: 7,
              event_type: "run.completed",
              actor_id: "Nebula Core",
              occurred_at: "2026-07-14T12:10:00Z",
              payload: { summary: missionResult },
            },
          }) }));
        }, 10);
      }
      send(): void {}
      close(code = 1000, reason = "closed"): void {
        this.readyState = MissionEventWebSocket.CLOSED;
        this.dispatchEvent(new CloseEvent("close", { code, reason, wasClean: true }));
      }
    }
    Object.defineProperty(globalThis, "WebSocket", { configurable: true, writable: true, value: MissionEventWebSocket });
  }, { missionId: runId, missionResult: result });
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/runs") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: runId,
        engagement_id: "scratch-project",
        objective: "Review the bounded project",
        status: "complete",
        backend: "native",
        supervisor_provider_id: "local-provider",
        supervisor_model: "security-model",
        harness_profile_id: null,
        harness_session_id: null,
        runtime_snapshot: {},
        budget: { max_duration_seconds: null, max_tokens: null, max_cost_usd: null, max_tool_calls: null, max_artifact_queries: null, max_concurrency: 1, max_delegation_depth: 0, max_retries_per_task: 0 },
        started_at: entity.created_at,
        completed_at: entity.updated_at,
        metadata: { name: "Bounded project review", total_tasks: 1, completed_tasks: 1, final_summary: result },
      }]) });
      return;
    }
    if (path.endsWith(`/runs/${runId}/discuss`) && request.method() === "POST") {
      discussed = true;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...entity,
        id: "chat-from-mission-result",
        engagement_id: "scratch-project",
        title: "Bounded project review",
        backend: "provider",
        provider_profile_id: "local-provider",
        harness_profile_id: null,
        harness_session_id: null,
        model: "security-model",
        metadata: { attached_run_ids: [runId] },
      }) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, `/?view=missions&mission=${runId}`, "Workbench");
  const resultRegion = page.getByRole("region", { name: "Mission result" });
  await expect(resultRegion).toBeVisible();
  await resultRegion.getByRole("button", { name: "Copy result" }).click();
  await expect(resultRegion.getByRole("button", { name: "Copied" })).toBeVisible();
  await expect.poll(() => page.evaluate(() => (globalThis as typeof globalThis & { __copiedMissionResult?: string }).__copiedMissionResult)).toBe(result);

  const geometry = await resultRegion.evaluate((element) => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    viewportWidth: innerWidth,
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  const accessibility = await new AxeBuilder({ page }).include(".mission-result").analyze();
  expect(accessibility.violations).toEqual([]);

  await resultRegion.getByRole("button", { name: "Continue in assistant chat" }).click();
  await expect.poll(() => discussed).toBe(true);
  await expect.poll(() => new URL(page.url()).searchParams.get("view")).toBe("chat");
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe("chat-from-mission-result");
});

test("Diagnostics explains and focuses a requested failure at every breakpoint", async ({ page }) => {
  await openWorkspace(page, "/settings?diagnostic=err_preview_123#diagnostics-settings", "Settings");
  await expect(page.getByRole("heading", { name: "Diagnostics", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Current status" })).toBeVisible();
  await expect(page.getByText("Core is responding")).toBeVisible();
  await expect(page.getByText("The configured model provider stopped the stream.")).toBeVisible();
  await expect(page.getByText("Review the technical evidence and correlation identifiers in this incident.")).toBeVisible();
  await expect(page.getByText("Showing requested failure")).toBeVisible();
  await expect(page.locator(".diagnostic-failure-card.targeted")).toBeFocused();
  await expect(page.locator(".diagnostic-technical-details dd", { hasText: "err_preview_123" })).toBeVisible();
  expect(await page.locator(".diagnostics-panel").evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include(".diagnostics-panel").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("paired-device settings explain host-only pairing and use a compact dialog", async ({ page }) => {
  await openWorkspace(page, "/settings#identity-security-settings", "Settings");
  await expect(page.getByText("Pair new devices from the Nebula host")).toBeVisible();
  await expect(page.getByRole("button", { name: "Pair device" })).toHaveCount(0);

  // Change the document URL, not only its fragment, so runtime resolution
  // consumes the host token in a fresh browser document.
  await page.goto("/settings?host-runtime=1#token=preview-host-token");
  await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible({ timeout: 15_000 });
  await openWorkspace(page, "/settings#identity-security-settings", "Settings");
  const opener = page.getByRole("button", { name: "Pair device" });
  await opener.click();
  const dialog = page.getByRole("dialog", { name: "Pair a device" });
  await expect(dialog).toBeVisible();
  await expect.poll(() => dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);
  const bounds = await dialog.boundingBox();
  expect(bounds).toBeTruthy();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.y).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual((page.viewportSize()?.width ?? 0) + 1);
  expect(bounds!.y + bounds!.height).toBeLessThanOrEqual((page.viewportSize()?.height ?? 0) + 1);
  const accessibility = await new AxeBuilder({ page }).include(".device-pairing-dialog").analyze();
  expect(accessibility.violations).toEqual([]);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(opener).toBeFocused();
});

test("critical workspaces remain visually stable", async ({ page }, testInfo) => {
  test.setTimeout(90_000);
  for (const [name, route, heading] of workspaces) {
    await openWorkspace(page, route, heading);
    if (name === "settings" && (page.viewportSize()?.width ?? 1440) > 760) {
      const budget = page.getByRole("region", { name: "CPU budget" });
      await expect(budget.getByText("Core host · Preview host", { exact: true })).toBeVisible();
      await expect(budget.getByText("4 CPUs available. Automatic uses 2.", { exact: true })).toBeVisible();
      await expect(budget.getByRole("combobox", { name: "CPU budget mode" })).toHaveValue("automatic");
      await expect(budget.getByRole("checkbox", { name: "Enable background PDF workers" })).not.toBeChecked();
      await expect(budget.getByRole("status")).toHaveText("Background PDF workers are disabled.");
      await expect(budget.getByRole("alert")).toHaveCount(0);
    }
    await expect(page).toHaveScreenshot(`${name}-${testInfo.project.name}.png`, {
      fullPage: true,
      mask: [page.locator(".top-bar-public-ip")],
      maskColor: "#11161c",
    });
  }
});

test("stabilization workspace bootstrap opens Workbench while evidence is still loading", async ({ page }) => {
  let releaseEvidence = () => undefined;
  const evidenceGate = new Promise<void>((resolve) => { releaseEvidence = resolve; });
  let requestedEvidence = 0;
  await page.route(/\/api\/v1\/evidence(?:\?|$)/, async (route) => {
    requestedEvidence += 1;
    await evidenceGate;
    try {
      await route.fulfill({status: 200, json: []});
    } catch {
      // A superseded bootstrap may cancel its own request before release.
    }
  });
  try {
    await page.goto("/");
    await expect.poll(() => requestedEvidence).toBeGreaterThan(0);
    await expect(page.locator(".app-shell")).toBeVisible();
    await expect(page.locator("#main-content")).toBeVisible();
    await expect(page.getByText("Preparing your workspace…")).toBeHidden();
    await expect(page.locator(".workspace-state-banner.failed")).toHaveCount(0);
  } finally {
    releaseEvidence();
  }
  await expect(page.getByText("Preparing your workspace…")).toBeHidden();
});

test("stabilization project sections remain reachable without horizontal clipping", async ({ page }) => {
  await openWorkspace(page, "/projects/scratch-project", "Scratch Project");
  const sections = page.getByRole("navigation", {name: "Project sections"});
  await expect(sections.getByRole("button")).toHaveCount(6);
  const geometry = await sections.evaluate(nav => {
    const bounds = nav.getBoundingClientRect();
    return {
      width: nav.clientWidth, contentWidth: nav.scrollWidth,
      buttons: [...nav.querySelectorAll("button")].map(button => {
        const box = button.getBoundingClientRect();
        return {left: box.left - bounds.left, right: box.right - bounds.right, height: box.height};
      }),
    };
  });
  expect(geometry.contentWidth).toBeLessThanOrEqual(geometry.width + 1);
  for (const button of geometry.buttons) {
    expect(button.left).toBeGreaterThanOrEqual(0);
    expect(button.right).toBeLessThanOrEqual(1);
    expectTouchTarget(button.height);
  }
  await sections.getByRole("button", {name: "Results", exact: true}).click();
  await expect(sections.getByRole("button", {name: "Results", exact: true})).toHaveAttribute("aria-current", "page");
  await expect(page).toHaveURL(/\/projects\/scratch-project\/results/);
  await sections.getByRole("button", {name: "Overview", exact: true}).click();
  await expect(sections.getByRole("button", {name: "Overview", exact: true})).toHaveAttribute("aria-current", "page");
  expect((await new AxeBuilder({page}).include(".project-sections").analyze()).violations).toEqual([]);
});

test("phone shell and critical workspace navigation mark the section that owns detail and tab routes", async ({ page }) => {
  test.setTimeout(120_000);
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const narrowPhone = (page.viewportSize()?.width ?? 1440) <= 360;
  const finding = {
    ...entity,
    id: "finding-current",
    engagement_id: "scratch-project",
    title: "Reflected script injection",
    description: "Untrusted search input is reflected into an executable response context.",
    severity: "high",
    severity_rationale: "An unauthenticated remote user can execute script in another user's session.",
    status: "validated",
    asset_ids: [],
    evidence_ids: [],
    cve_ids: [],
    cwe_ids: [],
    verifier_id: null,
    verified_at: null,
  };
  const report = {
    ...entity,
    id: "report-current",
    engagement_id: "scratch-project",
    title: "Current report",
    status: "draft",
    executive_summary: "",
    finding_ids: [],
    observation_ids: [],
    note_transforms: [],
    artifact_ids: [],
    executive_summary_provenance: null,
    signed_off_by: null,
    signed_off_at: null,
    metadata: {},
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "GET" && path.endsWith("/findings")) return route.fulfill({ json: [finding] });
    if (request.method() === "GET" && path.endsWith("/reports")) return route.fulfill({ json: [report] });
    return route.fallback();
  });

  const navigation = page.getByRole("complementary", { name: "Primary navigation" });
  // Phones reach the primary navigation through the sidebar drawer.
  const openNavigation = async () => {
    if (!mobile) return;
    await page.getByRole("button", { name: "Show sidebar" }).click();
    await expect(page.getByRole("button", { name: "Hide sidebar" })).toHaveAttribute("aria-expanded", "true");
  };
  const closeNavigation = async () => {
    if (!mobile) return;
    const scrim = page.getByRole("button", { name: "Close sidebar" });
    const bounds = await scrim.boundingBox();
    await scrim.click({ position: { x: bounds!.width - 8, y: bounds!.height / 2 } });
    await expect(page.getByRole("button", { name: "Show sidebar" })).toHaveAttribute("aria-expanded", "false");
  };
  const expectCurrentSection = async (pathname: string, label: string) => {
    await expect.poll(() => page.evaluate(() => location.pathname)).toBe(pathname);
    if (narrowPhone) {
      await expect(page.getByRole("button", { name: "Workbench", exact: true })).toBeVisible();
      return;
    }
    await openNavigation();
    const current = navigation.getByRole("link", { name: label, exact: true });
    await expect(current).toBeVisible();
    await expect(current).toHaveAttribute("aria-current", "page");
    await expect(current).toHaveClass(/(^|\s)active(\s|$)/);
    await expect(navigation.locator("[aria-current='page']")).toHaveCount(1);
    await expect(navigation.locator(".nav-item.active")).toHaveCount(1);
    await expect(page.locator(".top-bar-title strong")).toHaveText(label);
    await closeNavigation();
  };
  const followNavigation = async (label: string) => {
    if (narrowPhone) {
      await page.getByRole("button", { name: "Workbench", exact: true }).click();
      await page.getByRole("button", { name: "More workbench views" }).click();
      await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: label, exact: true }).click();
      return;
    }
    await openNavigation();
    await navigation.getByRole("link", { name: label, exact: true }).click();
    if (mobile) await expect(page.getByRole("button", { name: "Show sidebar" })).toHaveAttribute("aria-expanded", "false");
  };

  // The Zero dock (first-run default) and the standard side navigation share one authority.
  for (const theme of ["zero-dark", "dark"] as const) {
    await openWorkspace(page, "/findings", "Findings");
    if (theme === "dark") await setTheme(page, theme);
    await expect(page.locator(".zero-anchor-dock")).toHaveCount(theme === "dark" ? 0 : 1);
    await page.getByRole("button", { name: `Edit ${finding.title}` }).click();
    await expect(page.getByRole("complementary", { name: finding.title })).toBeVisible();
    // Phones read this through the drawer, which #361 keeps above the open inspector.
    await expectCurrentSection("/projects/scratch-project/findings/finding-current", "Findings");

    // Reports opens its first report, so the section link must own the detail route.
    await followNavigation("Reports");
    await expectCurrentSection("/projects/scratch-project/reports/report-current", "Reports");

    await followNavigation("Projects");
    await expectCurrentSection("/projects/scratch-project", "Projects");
    for (const [tab, surface] of [["Assets", "assets"], ["Evidence", "evidence"], ["Sources", "sources"]] as const) {
      await page.getByRole("navigation", { name: "Project sections" }).getByRole("button", { name: tab, exact: true }).click();
      await expectCurrentSection(`/projects/scratch-project/${surface}`, "Projects");
    }
  }
});

test("all task workspaces keep responsive content inside its owning surface", async ({ page }) => {
  test.setTimeout(60_000);
  for (const [name, route, heading] of workspaces) {
    await openWorkspace(page, route, heading);
    const unnamedIcons = await page.locator("button, a, summary, [role=button], [role=tab]").evaluateAll(nodes => nodes.filter(node => {
      const el = node as HTMLElement;
      return el.getBoundingClientRect().width > 0 && el.querySelector("svg") && !el.innerText.trim() &&
        !el.getAttribute("aria-label") && !el.getAttribute("title") && !el.getAttribute("aria-labelledby");
    }).map(node => node.outerHTML.slice(0, 240)));
    expect(unnamedIcons, `${name} has unexplained icon controls`).toEqual([]);
    const overflow = await page.locator("body").evaluate(() => {
      const selector = [
        ".page",
        ".metric-grid",
        ".metric-card",
        ".session-toolbar",
        ".session-workspace",
        ".project-tabs",
        ".settings-tabs",
        ".finding-summary-grid",
        ".summary-strip",
        ".data-toolbar",
        ".callout",
        ".overview-grid",
      ].join(", ");
      return [...document.querySelectorAll<HTMLElement>(selector)]
        .filter((element) => {
          const rect = element.getBoundingClientRect();
          const style = getComputedStyle(element);
          return rect.width > 0
            && rect.height > 0
            && style.display !== "none"
            && element.scrollWidth > element.clientWidth + 2;
        })
        .map((element) => `${element.tagName.toLowerCase()}.${element.className}: ${element.clientWidth}/${element.scrollWidth}`);
    });
    expect(overflow, `${route} contains horizontally clipped UI`).toEqual([]);
    expect(await findPathologicalText(page), `${route} renders prose in a pathologically narrow column`).toEqual([]);
  }
});

test("all assistant states remain fully visible inside mobile Workbench navigation and desktop viewports", async ({ page }, testInfo) => {
  if (testInfo.project.name === "desktop") await page.setViewportSize({ width: 2048, height: 868 });
  await setInitialZeroDark(page);
  await openWorkspace(page, "/?view=chat", "Workbench");

  if ((page.viewportSize()?.width ?? 1_000) <= 760) await page.getByRole("button", { name: "Open conversations" }).click();
  else await page.getByRole("button", { name: "Show conversations" }).click();
  const conversationRow = page.locator(".session-list .session-new-chat").first();
  await expect(conversationRow).toBeVisible();
  expect(await conversationRow.evaluate((element) => element.getBoundingClientRect().height)).toBeLessThanOrEqual(50);
  if ((page.viewportSize()?.width ?? 1_000) <= 760) await page.getByRole("button", { name: "Close conversations", exact: true }).click();

  const workspace = page.locator(".session-layout.chat .session-workspace");
  const emptyState = page.locator(".chat-empty-state");
  const startChat = emptyState.getByRole("button", { name: "Start new chat" });
  await expect(emptyState).toBeVisible();
  await expect(startChat).toBeVisible();

  const emptyBounds = await workspace.evaluate((element) => {
    const workspaceRect = element.getBoundingClientRect();
    const emptyRect = element.querySelector<HTMLElement>(".chat-empty-state")!.getBoundingClientRect();
    const buttonRect = element.querySelector<HTMLElement>(".chat-empty-state .button")!.getBoundingClientRect();
    return {
      workspaceBottom: workspaceRect.bottom,
      emptyBottom: emptyRect.bottom,
      buttonBottom: buttonRect.bottom,
      clientHeight: element.clientHeight,
      scrollHeight: element.scrollHeight,
    };
  });
  expect(emptyBounds.emptyBottom).toBeLessThanOrEqual(emptyBounds.workspaceBottom + 1);
  expect(emptyBounds.buttonBottom).toBeLessThanOrEqual(emptyBounds.workspaceBottom + 1);
  expect(emptyBounds.scrollHeight).toBeLessThanOrEqual(emptyBounds.clientHeight + 1);

  await startChat.click();
  const composer = page.locator(".chat-composer");
  await expect(composer).toBeVisible();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings" });
  await expect(settings).toBeVisible();
  const settingsGeometry = await page.evaluate(() => {
    const popover = document.querySelector<HTMLElement>("#assistant-settings-popover")!.getBoundingClientRect();
    return {
      viewportCenterDelta: Math.abs((popover.left + popover.right) / 2 - innerWidth / 2),
      top: popover.top,
      bottom: popover.bottom,
      left: popover.left,
      right: popover.right,
      viewportWidth: innerWidth,
      viewportHeight: innerHeight,
    };
  });
  expect(settingsGeometry.viewportCenterDelta).toBeLessThanOrEqual(1);
  expect(settingsGeometry.top).toBeGreaterThanOrEqual(5);
  expect(settingsGeometry.bottom).toBeLessThanOrEqual(settingsGeometry.viewportHeight - 5);
  expect(settingsGeometry.left).toBeGreaterThanOrEqual(5);
  expect(settingsGeometry.right).toBeLessThanOrEqual(settingsGeometry.viewportWidth - 5);
  await page.getByRole("button", { name: "Close assistant settings" }).click();
  const messageInput = page.locator("#analyst-message");
  const collapsedHeight = await messageInput.evaluate((element) => element.getBoundingClientRect().height);
  expect(collapsedHeight).toBeLessThanOrEqual(48);

  await messageInput.evaluate((element) => element.removeAttribute("disabled"));
  await messageInput.fill(Array.from({ length: 12 }, (_, index) => `Line ${index + 1}`).join("\n"));
  await expect.poll(() => messageInput.evaluate((element) => element.getBoundingClientRect().height)).toBeGreaterThan(collapsedHeight);
  const expandedInput = await messageInput.evaluate((element) => ({
    height: element.getBoundingClientRect().height,
    overflowY: getComputedStyle(element).overflowY,
  }));
  expect(expandedInput.height).toBeLessThanOrEqual(160);
  expect(expandedInput.overflowY).toBe("auto");

  await messageInput.evaluate((element) => element.removeAttribute("disabled"));
  await messageInput.fill("");
  await expect.poll(() => messageInput.evaluate((element) => element.getBoundingClientRect().height)).toBeLessThanOrEqual(collapsedHeight + 1);

  const composerBounds = await workspace.evaluate((element) => {
    const workspaceRect = element.getBoundingClientRect();
    const panel = element.querySelector<HTMLElement>(".chat-panel")!;
    const scroll = element.querySelector<HTMLElement>(".chat-scroll")!;
    const composer = element.querySelector<HTMLElement>(".chat-composer")!;
    const panelRect = panel.getBoundingClientRect();
    const scrollRect = scroll.getBoundingClientRect();
    const composerRect = composer.getBoundingClientRect();
    return {
      workspaceTop: workspaceRect.top,
      workspaceBottom: workspaceRect.bottom,
      panelTop: panelRect.top,
      panelBottom: panelRect.bottom,
      panelClientHeight: panel.clientHeight,
      panelScrollHeight: panel.scrollHeight,
      scrollHeight: scrollRect.height,
      composerTop: composerRect.top,
      composerBottom: composerRect.bottom,
      viewportHeight: window.innerHeight,
      clientHeight: element.clientHeight,
      workspaceScrollHeight: element.scrollHeight,
    };
  });
  const geometry = JSON.stringify(composerBounds);
  expect(composerBounds.composerTop, geometry).toBeGreaterThanOrEqual(composerBounds.workspaceTop - 1);
  expect(composerBounds.composerBottom, geometry).toBeLessThanOrEqual(composerBounds.workspaceBottom + 1);
  expect(composerBounds.composerBottom).toBeLessThanOrEqual(composerBounds.viewportHeight + 1);
  expect(composerBounds.workspaceScrollHeight).toBeLessThanOrEqual(composerBounds.clientHeight + 1);
});

test("stabilization conversations sidebar icon reveals the left pane", async ({ page }, testInfo) => {
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat/session-activity")) {
      await route.fulfill({ json: [
        { session_id: "conversation-working", state: "working", turn_id: "turn-working" },
        { session_id: "conversation-waiting", state: "waiting", turn_id: "turn-waiting" },
        { session_id: "conversation-idle", state: "idle", turn_id: null },
      ] });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [
        { ...entity, id: "conversation-working", engagement_id: "scratch-project", title: "Active analysis", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} },
        { ...entity, id: "conversation-waiting", engagement_id: "scratch-project", title: "Approval needed", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} },
        { ...entity, id: "conversation-idle", engagement_id: "scratch-project", title: "Saved notes", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} },
      ] });
      return;
    }
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const toggle = page.getByRole("button", {name: mobile ? "Open conversations" : "Show conversations", exact: true});
  await expect(toggle).toBeVisible();
  await expect(toggle.locator("svg.lucide-panel-left")).toBeVisible();
  const box = await toggle.boundingBox();
  expectTouchTarget(box!.width);
  expectTouchTarget(box!.height);
  if (!mobile) expect(await toggle.evaluate(element => element.parentElement?.firstElementChild === element)).toBe(true);
  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("complementary", {name: "Conversations"})).toBeVisible();
  const working = page.getByRole("img", { name: "Working" });
  await expect(working).toHaveClass(/working/);
  await expect(working).toHaveCSS("animation-name", "conversation-working-pulse");
  await expect(page.getByRole("img", { name: "Waiting for you" })).toHaveClass(/waiting/);
  await expect(page.getByRole("img", { name: "Idle" })).toHaveClass(/idle/);
  await expect(page.getByRole("button", {name: "Hide conversations", exact: true})).toHaveAttribute("aria-expanded", "true");
  await page.getByRole("button", {name: "Hide conversations", exact: true}).last().click();
  await expect(page.getByRole("complementary", {name: "Conversations"})).not.toBeVisible();
  await expect(toggle).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({path: testInfo.outputPath("conversations-sidebar.png")});
});

reloadTest("conversation switching loads recent history before older conversations and leaves Terminal idle", async ({ page }) => {
  test.setTimeout(60_000);
  const rows = Array.from({ length: 105 }, (_, index) => ({
    ...entity, id: `history-${index}`, engagement_id: "scratch-project", title: `History ${index}`,
    backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {},
    created_at: new Date(Date.parse(entity.created_at) - index * 60_000).toISOString(),
    updated_at: new Date(Date.parse(entity.updated_at) - index * 60_000).toISOString(),
  }));
  const recentOffsets: number[] = [];
  let fullReads = 0;
  let terminalBootstrapReads = 0;
  let olderPageFailed = false;
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname.endsWith("/chat-sessions") && request.method() === "GET") {
      if (url.searchParams.get("recent_first") === "true") {
        const offset = Number(url.searchParams.get("offset") ?? 0);
        recentOffsets.push(offset);
        if (offset === 100 && !olderPageFailed) {
          olderPageFailed = true;
          await route.fulfill({ status: 503, json: { detail: "Older conversations are temporarily unavailable." } });
          return;
        }
        await route.fulfill({ json: rows.slice(offset, offset + 100) });
      } else {
        fullReads += 1;
        await route.fulfill({ json: rows });
      }
      return;
    }
    if (/\/container-terminal\/(capabilities|recover)$|\/container-terminals\/recover$/.test(url.pathname)) terminalBootstrapReads += 1;
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  // React's development StrictMode may mount the route twice; both reads must
  // stay bounded to the first page.
  expect(recentOffsets.length).toBeGreaterThanOrEqual(1);
  expect(recentOffsets.length).toBeLessThanOrEqual(2);
  expect(recentOffsets.every(offset => offset === 0)).toBe(true);
  expect(fullReads).toBe(0);
  expect(terminalBootstrapReads).toBe(0);

  const show = (page.viewportSize()?.width ?? 1440) <= 760 ? "Open conversations" : "Show conversations";
  await page.getByRole("button", { name: show, exact: true }).click();
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const loadMore = sidebar.getByRole("button", { name: "Load older conversations" });
  await expect(loadMore).toBeVisible();
  await expect(loadMore).toHaveCSS("display", "flex");
  await expect(loadMore).toHaveCSS("white-space", "nowrap");
  const loadMoreBox = await loadMore.boundingBox();
  expectTouchTarget(loadMoreBox?.height);
  const labelBox = await loadMore.locator("span").boundingBox();
  expect(labelBox?.height).toBeLessThan(24);
  expect(Math.abs((loadMoreBox?.x ?? 0) + (loadMoreBox?.width ?? 0) / 2 - ((labelBox?.x ?? 0) + (labelBox?.width ?? 0) / 2))).toBeLessThan(18);
  const oldest = sidebar.locator('.session-select[data-session-id="history-104"]');
  await expect(oldest).toHaveCount(0);
  await sidebar.getByRole("searchbox", { name: "Search conversations" }).fill("History 104");
  await expect(oldest).toBeVisible();
  expect(fullReads).toBe(1);

  await page.reload();
  await expect.poll(async () => await sidebar.isVisible() || await page.getByRole("button", { name: show, exact: true }).isVisible()).toBe(true);
  if (!await sidebar.isVisible()) await page.getByRole("button", { name: show, exact: true }).click();
  await sidebar.getByRole("button", { name: "Load older conversations" }).click();
  await expect(sidebar.getByRole("button", { name: "Load older conversations" })).toBeEnabled();
  await expect(oldest).toHaveCount(0);
  await sidebar.getByRole("button", { name: "Load older conversations" }).click();
  await expect(oldest).toBeAttached();
  expect(recentOffsets.filter(offset => offset === 100)).toHaveLength(2);
  expect(terminalBootstrapReads).toBe(0);
});

reloadTest("assistant upgrade nests subagents beneath a collapsed main conversation", async ({ page }, testInfo) => {
  const parent = { ...entity, id: "sidebar-parent", engagement_id: "scratch-project", title: "Main investigation", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const childA = { ...entity, id: "sidebar-child-a", engagement_id: "scratch-project", title: "Subagent · API mapping", backend: "provider", provider_profile_id: "provider-a", parent_session_id: parent.id, model: "deepseek/deepseek-flash-latest-with-a-deliberately-long-provider-model-identifier", metadata: { subagent_id: "sub-a" } };
  const childB = { ...entity, id: "sidebar-child-b", engagement_id: "scratch-project", title: "Subagent · Edge review", backend: "provider", provider_profile_id: "provider-a", parent_session_id: parent.id, model: "model-a", metadata: { subagent_id: "sub-b" } };
  const longCodeLine = "0x100002580: bl 0x100009a84  ".repeat(20);
  const task = [
    "Resolve `activate` at `0x100002580`.",
    "",
    "Required work:",
    "1. Resolve the binding.",
    "2. Check every `memcpy` call.",
    "",
    "```",
    longCodeLine,
    "```",
    "",
    "```json",
    '{"binding": "cross-image"}',
    "```",
    "",
    "Deliverable: `projects/research/artifacts/evidence/" + "long_path_segment_".repeat(12) + "result.json`.",
  ].join("\n");
  const taskMessage = { ...entity, id: "sidebar-task", engagement_id: "scratch-project", session_id: childB.id, sequence: 1, role: "user", content: task, citations: [], metadata: {} };
  const branch = { ...entity, id: "sidebar-branch", engagement_id: "scratch-project", title: "Ordinary branch", backend: "provider", provider_profile_id: "provider-a", parent_session_id: parent.id, model: "model-a", metadata: {} };
  const items = [childA, branch, childB, parent];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/chat/session-activity")) return route.fulfill({ json: [{ session_id: childB.id, state: "waiting", turn_id: "waiting-turn" }] });
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && route.request().method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/sidebar-[^/]+\/messages$/.test(path)) return route.fulfill({ json: path.endsWith(`/${childB.id}/messages`) ? [taskMessage] : [] });
    if (/\/chat\/sessions\/sidebar-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const openSidebar = async () => {
    const sidebar = page.getByRole("complementary", { name: "Conversations" });
    const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
    await expect(sidebar.or(show).first()).toBeVisible();
    if (await show.isVisible()) await show.click();
    await expect(sidebar).toBeVisible();
    return sidebar;
  };
  let sidebar = await openSidebar();
  const parentRow = sidebar.locator(".session-list-item").filter({ has: page.locator('[data-session-id="sidebar-parent"]') });
  await expect(parentRow).toContainText("2 subagents · 1 with supervisor");
  await expect(sidebar.locator('[data-session-id="sidebar-child-a"]')).toHaveCount(0);
  await expect(sidebar.locator('[data-session-id="sidebar-child-b"]')).toHaveCount(0);
  await expect(sidebar.locator('[data-session-id="sidebar-branch"]')).toBeVisible();
  await expect(parentRow.locator(".conversation-activity-marker")).toHaveAttribute("aria-label", "Working");
  const toggle = sidebar.getByRole("button", { name: "Expand 2 subagents for Main investigation" });
  if (mobile) {
    const bounds = await toggle.boundingBox();
    expectTouchTarget(bounds?.width, "subagent disclosure width");
    expectTouchTarget(bounds?.height, "subagent disclosure height");
  }
  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(sidebar.locator('[data-session-id="sidebar-child-a"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="sidebar-child-b"]')).toBeVisible();
  await expect(sidebar.locator(".nested-subagent")).toHaveCount(2);
  const longModelRow = sidebar.locator('[data-session-id="sidebar-child-a"]').locator("..");
  const longModelLabel = longModelRow.locator("small");
  await expect(longModelLabel).toHaveCSS("text-overflow", "ellipsis");
  expect(await longModelLabel.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
  expect(await longModelRow.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await expect(sidebar.locator('[data-session-id="sidebar-child-b"]')).toContainText("Waiting on supervisor");
  await sidebar.locator('[data-session-id="sidebar-child-b"]').click();
  await expect(page).toHaveURL(/session=sidebar-child-b/);
  await expect(page.getByText("Subagent conversation · files remain shared.")).toBeVisible();
  const renderedTask = page.locator(".chat-message.operator .assistant-markdown");
  await expect(renderedTask.locator("code")).toContainText(["activate", "0x100002580", "memcpy"]);
  await expect(renderedTask.locator("ol > li")).toHaveCount(2);
  await expect(renderedTask.locator("ol > li").first()).toContainText("Resolve the binding.");
  const codeBlocks = renderedTask.locator(".assistant-code-block");
  await expect(codeBlocks).toHaveCount(2);
  await expect(codeBlocks.first().locator("code")).toHaveText(longCodeLine + "\n");
  await expect(codeBlocks.nth(1).locator("code")).toHaveText('{"binding": "cross-image"}\n');
  await expect(codeBlocks.first().locator("header > span")).toHaveText("code");
  await expect(codeBlocks.nth(1).locator("header > span")).toHaveText("json");
  await expect(codeBlocks.first().locator("header")).toHaveCSS("position", "static");
  await expect(codeBlocks.first().locator("header")).toHaveCSS("opacity", "1");
  const copyCode = codeBlocks.first().getByRole("button", { name: "Copy exact code" });
  await expect(copyCode).toBeVisible();
  if (mobile) {
    const bounds = await copyCode.boundingBox();
    expectTouchTarget(bounds?.width, "copy code width");
    expectTouchTarget(bounds?.height, "copy code height");
  }
  expect(await codeBlocks.first().locator("pre").evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
  expect(await page.locator(".chat-message.operator").first().evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  const betweenBlocks = await codeBlocks.evaluateAll(([first, second]) => second.getBoundingClientRect().top - first.getBoundingClientRect().bottom);
  expect(betweenBlocks).toBeLessThan(40);
  await expect(page.locator(".chat-message.operator").getByRole("button", { name: /Run/ })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await codeBlocks.first().scrollIntoViewIfNeeded();
  await page.screenshot({path: testInfo.outputPath("subagent-task-code.png")});

  await page.reload();
  await expect(page.locator(".chat-message.operator .assistant-markdown ol > li")).toHaveCount(2);
  await expect(page.locator(".chat-message.operator .assistant-code-block")).toHaveCount(2);
  sidebar = await openSidebar();
  await expect(sidebar.locator('[data-session-id="sidebar-child-b"]')).toBeVisible();
  await expect(sidebar.getByRole("button", { name: "Collapse 2 subagents for Main investigation" })).toHaveAttribute("aria-expanded", "true");
  await sidebar.getByRole("searchbox", { name: "Search conversations" }).fill("API mapping");
  await expect(sidebar.locator('[data-session-id="sidebar-parent"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="sidebar-child-a"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="sidebar-child-b"]')).toHaveCount(0);
  await expect(sidebar.getByRole("button", { name: "Collapse 2 subagents for Main investigation" })).toBeDisabled();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include(".session-list").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("assistant upgrade conversation menu holds a chat and marks it high priority", async ({ page }) => {
  test.setTimeout(180_000);
  const main = { ...entity, id: "hold-main", engagement_id: "scratch-project", title: "Operator research", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const other = { ...entity, id: "hold-other", engagement_id: "scratch-project", title: "New direction", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const items = [main, other];
  let chatHolds: Array<Record<string, unknown>> = [];
  const holdView = () => ({ project_id: "scratch-project", held: false, hold: null, chat_holds: chatHolds, active_turns: 0, running_goals: 0 });
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/engagements/scratch-project/hold") && request.method() === "GET") return route.fulfill({ json: holdView() });
    if (path.endsWith("/engagements/scratch-project/holds") && request.method() === "POST") {
      const body = request.postDataJSON() as { session_ids: string[] };
      const placed = body.session_ids.map(id => ({ id: `hold-${id}`, status: "held", reason: "Priorities changed", grace_seconds: 180, created_at: "2026-11-22T10:00:00Z", paused_goals: [], session_id: id, batch_id: "batch-1" }));
      chatHolds = [...chatHolds, ...placed];
      return route.fulfill({ json: { ...holdView(), batch_id: "batch-1", holds: placed } });
    }
    if (path.endsWith("/engagements/scratch-project/holds/release") && request.method() === "POST") {
      const body = request.postDataJSON() as { session_ids?: string[] };
      chatHolds = chatHolds.filter(hold => !(body.session_ids ?? []).includes(String(hold.session_id)));
      return route.fulfill({ json: holdView() });
    }
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && request.method() === "PATCH") {
      const change = request.postDataJSON() as { priority?: "high" | "normal"; expected_revision?: number };
      if (change.expected_revision !== undefined && change.expected_revision !== selected.revision) return route.fulfill({ status: 409, json: { detail: "Conversation changed" } });
      const metadata: Record<string, unknown> = { ...selected.metadata };
      if (change.priority === "high") metadata.priority = "high";
      if (change.priority === "normal") delete metadata.priority;
      Object.assign(selected, { revision: selected.revision + 1, metadata });
      return route.fulfill({ json: selected });
    }
    if (selected && request.method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/hold-[^/]+\/messages$/.test(path)) return route.fulfill({ json: [] });
    if (/\/chat\/sessions\/hold-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=hold-main", "Workbench");
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  const row = sidebar.locator(".session-list-item").filter({ has: page.locator('[data-session-id="hold-main"]') });
  const openActions = async () => {
    await row.hover();
    await sidebar.getByRole("button", { name: "More actions for Operator research" }).click();
    return page.getByRole("menu", { name: "Actions for Operator research" });
  };

  // High priority is a checkable menu item; the list marks the chat with blue chevrons.
  let menu = await openActions();
  const priority = menu.getByRole("menuitemcheckbox", { name: "High priority" });
  await expect(priority).toHaveAttribute("aria-checked", "false");
  await priority.click();
  await expect(row.getByRole("img", { name: "High priority" })).toBeVisible();
  menu = await openActions();
  await expect(menu.getByRole("menuitemcheckbox", { name: "High priority" })).toHaveAttribute("aria-checked", "true");
  if (mobile) {
    const bounds = await menu.getByRole("menuitem", { name: "Hold chat" }).boundingBox();
    expectTouchTarget(bounds?.height, "Hold chat height");
  }

  // Hold acts at once: no dialog. The row is marked, and the open chat says so.
  await menu.getByRole("menuitem", { name: "Hold chat" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(row).toHaveClass(/\bheld\b/);
  await expect(row.getByRole("img", { name: "On hold" })).toBeVisible();
  if (mobile && await sidebar.isVisible()) await sidebar.locator('[data-session-id="hold-main"]').click();
  const notice = page.getByRole("status").filter({ hasText: "This chat is on hold" });
  await expect(notice).toContainText("Priorities changed");
  await expect(page.getByRole("button", { name: "Release and send" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Send message" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  // Release from the notice: Send returns.
  await notice.getByRole("button", { name: "Release" }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Send message" })).toBeVisible();
  const accessibility = await new AxeBuilder({ page }).include(".chat-composer, .chat-hold-notice").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("assistant upgrade Clone goal starts a copy of a finished goal in a new chat", async ({ page }) => {
  test.setTimeout(180_000);
  const source = { ...entity, id: "clone-source", engagement_id: "scratch-project", title: "Upload parser audit", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const copy = { ...entity, id: "clone-copy", engagement_id: "scratch-project", title: "Download parser audit", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const goalOf = (sessionId: string, objective: string, status: string) => ({
    ...entity, id: `goal-${sessionId}`, engagement_id: "scratch-project", session_id: sessionId, objective,
    completion_criteria: ["Every length field is checked"], plan: ["Map entry points"], current_step: status === "completed" ? 9 : 0, status,
    step_budget: 40, usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 }, elapsed_seconds: 0, children_started: 0,
    linked_turn_ids: [], completion_evidence: [], skill_snapshots: [],
  });
  const sourceGoal = goalOf(source.id, "Audit the upload parser", "completed");
  let copyGoal: ReturnType<typeof goalOf> | undefined;
  const items = [source];
  const created: Array<Record<string, unknown>> = [];
  const actions: Array<Record<string, unknown>> = [];
  const sourceWrites: string[] = [];
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/chat/goal-conversations") && request.method() === "POST") {
      const body = request.postDataJSON() as Record<string, unknown>;
      created.push(body);
      copyGoal = goalOf(copy.id, String(body.objective), "draft");
      items.unshift(copy);
      return route.fulfill({ status: 201, json: { session: copy, goal: copyGoal } });
    }
    if (path.endsWith(`/chat/sessions/${copy.id}/goal/actions`) && request.method() === "POST") {
      actions.push(request.postDataJSON() as Record<string, unknown>);
      copyGoal = { ...copyGoal!, status: "running", revision: copyGoal!.revision + 1 };
      return route.fulfill({ json: copyGoal });
    }
    if (path.includes(`/chat/sessions/${source.id}/goal`) && request.method() !== "GET") sourceWrites.push(path);
    if (path.endsWith(`/chat/sessions/${source.id}/goal`)) return route.fulfill({ json: sourceGoal });
    if (path.endsWith(`/chat/sessions/${copy.id}/goal`)) return copyGoal ? route.fulfill({ json: copyGoal }) : route.fulfill({ status: 404, json: { detail: "No goal" } });
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && request.method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/clone-[^/]+\/messages$/.test(path)) return route.fulfill({ json: [] });
    if (/\/chat\/sessions\/clone-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${source.id}`, "Workbench");
  const panel = await openConversationGoal(page);
  await expect(panel).toContainText("completed");
  await activateControl(panel.getByRole("button", { name: "Clone goal" }));
  const form = panel.getByRole("group", { name: "New chat with this goal" });
  await expect(form.getByLabel("Objective")).toHaveValue("Audit the upload parser");
  await form.getByLabel("Objective").fill("Audit the download parser");
  await activateControl(form.getByRole("button", { name: "Start in new chat" }));

  // The copy opens as its own chat with its goal running; the source is untouched.
  await expect(page).toHaveURL(/session=clone-copy/);
  const copyPanel = await openConversationGoal(page);
  await expect(copyPanel).toContainText("Audit the download parser");
  await expect(copyPanel).toContainText("running");
  expect(created).toHaveLength(1);
  expect(created[0]).toMatchObject({ engagement_id: "scratch-project", provider_id: "provider-a", model: "model-a", objective: "Audit the download parser", completion_criteria: ["Every length field is checked"], plan: ["Map entry points"], step_budget: 40 });
  expect(actions).toHaveLength(1);
  expect(actions[0]).toMatchObject({ expected_revision: 1, action: "start" });
  expect(sourceWrites).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

reloadTest("assistant upgrade a working chat can be renamed and flagged from the conversation menu", async ({ page }) => {
  test.setTimeout(180_000);
  const working = { ...entity, id: "busy-main", engagement_id: "scratch-project", title: "Upload parser audit", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const items = [working];
  const patches: Array<Record<string, unknown>> = [];
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/chat/session-activity")) return route.fulfill({ json: [{ session_id: working.id, state: "working", turn_id: "busy-turn" }] });
    if (path.endsWith(`/chat-sessions/${working.id}`) && request.method() === "PATCH") {
      const change = request.postDataJSON() as { title?: string; flag_color?: string | null; expected_revision?: number };
      patches.push(change);
      if (change.expected_revision !== undefined && change.expected_revision !== working.revision) return route.fulfill({ status: 409, json: { detail: "Conversation changed" } });
      const metadata: Record<string, unknown> = { ...working.metadata };
      if (change.flag_color) metadata.flag_color = change.flag_color;
      Object.assign(working, { revision: working.revision + 1, metadata, ...(change.title ? { title: change.title } : {}) });
      return route.fulfill({ json: working });
    }
    if (path.endsWith(`/chat-sessions/${working.id}`) && request.method() === "GET") return route.fulfill({ json: working });
    if (path.endsWith(`/chat/sessions/${working.id}/messages`)) return route.fulfill({ json: [] });
    if (path.endsWith(`/chat/sessions/${working.id}/pending-turn`)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${working.id}`, "Workbench");
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  const row = sidebar.locator(".session-list-item").filter({ has: page.locator(`[data-session-id="${working.id}"]`) });
  await expect(row.getByRole("img", { name: "Working" })).toBeVisible();
  // The running turn advanced the conversation after the list was read.
  working.revision += 1;
  const openActions = async (title: string) => {
    await row.hover();
    const trigger = sidebar.getByRole("button", { name: `More actions for ${title}` });
    await expect(trigger).toBeEnabled();
    await trigger.click();
    return page.getByRole("menu", { name: `Actions for ${title}` });
  };

  let menu = await openActions("Upload parser audit");
  // Archive and delete still wait for the response; naming does not.
  await expect(menu.getByRole("menuitem", { name: "Archive" })).toBeDisabled();
  await expect(menu.getByRole("menuitem", { name: "Delete" })).toBeDisabled();
  await menu.getByRole("menuitem", { name: "Rename" }).click();
  const input = page.getByRole("textbox", { name: "Rename conversation Upload parser audit" });
  await input.fill("Parser overflow audit");
  await page.getByRole("button", { name: "Save conversation name" }).click();
  await expect(row.locator('[data-session-id="busy-main"]')).toContainText("Parser overflow audit");

  menu = await openActions("Parser overflow audit");
  await menu.getByRole("menuitem", { name: "Set red flag for Parser overflow audit" }).click();
  await expect(row.getByRole("img", { name: "red flag" })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  // The stale rename was retried once against the conversation's current revision.
  expect(patches.filter(change => change.title).map(change => change.expected_revision)).toEqual([1, 2]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

reloadTest("assistant upgrade Butler initiated chats stay grouped and reachable in the conversation pane", async ({ page }) => {
  test.setTimeout(270_000);
  const butler = { ...entity, id: "group-butler", engagement_id: "scratch-project", title: "Butler", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: { control_assistant: true } };
  const recovery = { ...entity, id: "group-recovery", engagement_id: "scratch-project", title: "Recover paused Apple Music goal", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: { butler_initiated: true } };
  const other = { ...entity, id: "group-other", engagement_id: "scratch-project", title: "Recover blocked Siri AI goal", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: { butler_initiated: true } };
  const subagent = { ...entity, id: "group-subagent", engagement_id: "scratch-project", title: "Subagent · Inspect stream path", backend: "provider", provider_profile_id: "provider-a", parent_session_id: recovery.id, model: "model-a", metadata: { subagent_id: "group-sub" } };
  const ordinary = { ...entity, id: "group-ordinary", engagement_id: "scratch-project", title: "Operator research", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  // Butler falls beyond the bounded first page. Its dedicated GET supplies
  // the parent without changing the list's pagination offset.
  const filler = Array.from({ length: 96 }, (_, index) => ({ ...ordinary, id: `group-filler-${index}`, title: `Saved ${index}` }));
  const firstPage = [recovery, other, subagent, ordinary, ...filler];
  const items = [butler, ...firstPage];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") {
      const params = new URL(route.request().url()).searchParams;
      const offset = Number(params.get("offset") ?? 0);
      const limit = Number(params.get("limit") ?? 100);
      return route.fulfill({ json: limit >= 1000 ? items : offset >= 100 ? [butler] : firstPage });
    }
    if (path.endsWith("/chat/control-assistant/session") && route.request().method() === "GET") return route.fulfill({ json: butler });
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && route.request().method() === "PATCH") {
      const change = route.request().postDataJSON() as { archived?: boolean; pinned?: boolean; flag_color?: string | null; expected_revision: number };
      if (change.expected_revision !== selected.revision) return route.fulfill({ status: 409, json: { detail: "Conversation changed" } });
      const metadata: Record<string, unknown> = { ...selected.metadata };
      if (change.archived === true) metadata.archived_at = "2026-09-22T12:00:00Z";
      if (change.archived === false) delete metadata.archived_at;
      if (change.pinned === true) metadata.pinned = true;
      if (change.pinned === false) delete metadata.pinned;
      if (change.flag_color) metadata.flag_color = change.flag_color;
      if (change.flag_color === null) delete metadata.flag_color;
      Object.assign(selected, { revision: selected.revision + 1, metadata });
      return route.fulfill({ json: selected });
    }
    if (selected && route.request().method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/group-[^/]+\/messages$/.test(path)) return route.fulfill({ json: [] });
    if (/\/chat\/sessions\/group-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=group-ordinary", "Workbench");
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const openActions = async (title: string) => {
    const trigger = sidebar.getByRole("button", { name: `More actions for ${title}` });
    await sidebar.locator(".session-list-item").filter({ hasText: title }).hover();
    await trigger.click();
  };
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  await expect(sidebar.locator('[data-session-id="group-butler"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="group-recovery"]')).toHaveCount(0);
  await expect(sidebar.locator('[data-session-id="group-ordinary"]')).toBeVisible();
  const butlerToggle = sidebar.getByRole("button", { name: "Expand 2 chats for Butler" });
  if (mobile) {
    const bounds = await butlerToggle.boundingBox();
    expectTouchTarget(bounds?.width, "Butler disclosure width");
    expectTouchTarget(bounds?.height, "Butler disclosure height");
  }
  await butlerToggle.focus();
  await page.keyboard.press("Enter");
  await expect(sidebar.locator('[data-session-id="group-recovery"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="group-other"]')).toBeVisible();
  await sidebar.getByRole("button", { name: "Expand 1 subagent for Recover paused Apple Music goal" }).click();
  await expect(sidebar.locator('[data-session-id="group-subagent"]')).toBeVisible();
  await expect(sidebar.locator('[data-session-id="group-subagent"]').locator("..")).toHaveClass(/nested-subagent-deep/);
  await openActions("Recover paused Apple Music goal");
  await expect(page.getByRole("menu", { name: "Actions for Recover paused Apple Music goal" }).getByRole("menuitem", { name: "Copy link" })).toBeVisible();
  await page.keyboard.press("Escape");
  await openActions("Recover paused Apple Music goal");
  const archiveAction = page.getByRole("menu", { name: "Actions for Recover paused Apple Music goal" }).getByRole("menuitem", { name: "Archive", exact: true });
  await expect(archiveAction).toBeVisible();
  await sidebar.locator("nav").evaluate(element => { element.scrollTop += 24; });
  await archiveAction.click();
  await expect(sidebar.locator('[data-session-id="group-recovery"]')).toHaveCount(0);
  await expect(sidebar.getByRole("button", { name: "Show 1 archived Butler chats" })).toBeVisible();
  await sidebar.getByRole("button", { name: "Show 1 archived Butler chats" }).click();
  await expect(sidebar.locator('[data-session-id="group-recovery"]')).toBeVisible();
  await openActions("Recover paused Apple Music goal");
  await page.getByRole("menu", { name: "Actions for Recover paused Apple Music goal" }).getByRole("menuitem", { name: "Unarchive" }).click();
  await expect(sidebar.getByRole("button", { name: /archived Butler chats/ })).toHaveCount(0);
  await openActions("Operator research");
  await page.getByRole("menu", { name: "Actions for Operator research" }).getByRole("menuitem", { name: "Pin to top" }).click();
  await expect(sidebar.locator(".session-list-group").first()).toContainText("Pinned");
  await openActions("Operator research");
  await page.getByRole("menu", { name: "Actions for Operator research" }).getByRole("menuitem", { name: "Set red flag for Operator research" }).click();
  await expect(sidebar.locator('[data-session-id="group-ordinary"] .conversation-flag-marker')).toHaveAttribute("data-color", "red");
  await sidebar.locator('[data-session-id="group-recovery"]').click();
  await expect(page).toHaveURL(/session=group-recovery/);
  await page.reload();
  const reopened = page.getByRole("complementary", { name: "Conversations" });
  const reopen = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  await expect(reopened.or(reopen).first()).toBeVisible({ timeout: 30_000 });
  if (await reopen.isVisible()) await reopen.click();
  await expect(reopened).toBeVisible();
  await expect(reopened.locator(".session-list-group").first()).toContainText("Pinned");
  await expect(reopened.locator('[data-session-id="group-ordinary"] .conversation-flag-marker')).toHaveAttribute("data-color", "red");
  await expect(reopened.locator('[data-session-id="group-recovery"]')).toBeVisible();
  await reopened.getByRole("searchbox", { name: "Search conversations" }).fill("Inspect stream path");
  await expect(reopened.locator('[data-session-id="group-butler"]')).toBeVisible();
  await expect(reopened.locator('[data-session-id="group-recovery"]')).toBeVisible();
  await expect(reopened.locator('[data-session-id="group-subagent"]')).toBeVisible();
  await expect(reopened.locator('[data-session-id="group-other"]')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include(".session-list").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("assistant upgrade Butler case chats show their stage in the list and header", async ({ page }) => {
  test.setTimeout(180_000);
  const base = { ...entity, engagement_id: "scratch-project", backend: "provider", provider_profile_id: "provider-a", model: "model-a" };
  const butler = { ...base, id: "stage-butler", title: "Butler", metadata: { control_assistant: true } };
  const caseChat = (id: string, title: string, status: string) => ({ ...base, id, title: `Butler check · ${title}`, parent_session_id: butler.id,
    metadata: { control_assistant: true, butler_initiated: true, butler_recovery_case_id: `case-${id}`, butler_case_status: status } });
  const blocked = caseChat("stage-blocked", "goal \"Fuzz the sample parser\" blocked with a long reason that must truncate", "needs_attention");
  const stalled = caseChat("stage-stalled", "host command stalled 40 min", "investigating");
  const unsure = caseChat("stage-unsure", "subagent failed twice", "uncertain");
  const fixed = caseChat("stage-fixed", "provider 503 on turn", "resolved");
  const thread = { ...base, id: "stage-thread", title: "Which goals stalled overnight?", metadata: { control_assistant: true, butler_thread: true } };
  const ordinary = { ...base, id: "stage-ordinary", title: "Operator research", metadata: {} };
  // Newer case chats must not displace the Butler chat as their parent.
  const items = [stalled, blocked, unsure, fixed, thread, ordinary, butler];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/chat/control-assistant/session")) return route.fulfill({ json: butler });
    if (path.endsWith("/chat/session-activity")) return route.fulfill({ json: [{ session_id: stalled.id, state: "working", turn_id: "stalled-turn" }] });
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && route.request().method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/stage-[^/]+\/messages$/.test(path)) return route.fulfill({ json: [] });
    if (/\/chat\/sessions\/stage-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${blocked.id}`, "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;

  // The open case chat names its stage beside the title, in text.
  const header = mobile ? page.locator(".mobile-conversation-header") : page.locator(".conversation-heading");
  const headerStage = header.locator(".butler-stage");
  await expect(headerStage).toHaveText("Butler · Needs you");
  await expect(headerStage).toHaveAttribute("title", /operator request that needs you/);
  const headerBox = await header.boundingBox();
  const stageBox = await headerStage.boundingBox();
  expect(stageBox && headerBox && stageBox.x + stageBox.width <= headerBox.x + headerBox.width + 1).toBe(true);

  const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const row = (id: string) => sidebar.locator(`[data-session-id="${id}"]`);
  // The selected case chat opens its Butler chat; every case chat nests there.
  await expect(row(blocked.id)).toBeVisible();
  await expect(row(blocked.id).locator("..")).toHaveClass(/nested-subagent/);
  await expect(sidebar.getByRole("button", { name: "Collapse 4 chats for Butler" })).toBeVisible();
  await expect(sidebar.getByRole("heading", { name: "Working" })).toBeVisible();
  const expected: Array<[string, string]> = [[butler.id, "Active"], [blocked.id, "Needs you"], [stalled.id, "Investigating"], [unsure.id, "Uncertain"], [fixed.id, "Resolved"], [thread.id, "Idle"]];
  for (const [id, label] of expected) {
    await expect(row(id).locator(".butler-stage"), id).toHaveText(`Butler · ${label}`);
    const rowBox = await row(id).boundingBox();
    const labelBox = await row(id).locator(".butler-stage").boundingBox();
    expect(rowBox && labelBox && labelBox.x + labelBox.width <= rowBox.x + rowBox.width + 1, `${id} label inside its row`).toBe(true);
    // Mark and word sit on one line.
    const markBox = await row(id).locator(".butler-stage-mark").boundingBox();
    const textBox = await row(id).locator(".butler-stage-text").boundingBox();
    expect(markBox && textBox && markBox.x + markBox.width <= textBox.x && labelBox && labelBox.height < 24, `${id} label on one line`).toBe(true);
  }
  // Nested rows drop the repeated prefix; the stage travels with the row's accessible name.
  await expect(row(blocked.id).locator(".conversation-title-text")).toHaveText(/^goal "Fuzz the sample parser"/);
  await expect(row(blocked.id)).toHaveAccessibleName(/Needs you/);
  await expect(row(ordinary.id).locator(".butler-stage")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include("#workbench-conversations").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("assistant upgrade goal chats show their project Work stage in the list and header", async ({ page }) => {
  test.setTimeout(180_000);
  const base = { ...entity, engagement_id: "scratch-project", backend: "provider", provider_profile_id: "provider-a", model: "model-a" };
  const workStage = (key: string, label: string, status: string) => ({ key, label, item_id: `item-${key}`, item_title: `Sample ${label} item with a long title`, item_status: status });
  const simulation = { ...base, id: "work-simulation", title: "Fuzz the sample parser", metadata: { work_stage: workStage("simulation", "Simulation", "in_progress") } };
  const validation = { ...base, id: "work-validation", title: "Validate the sample candidate crash with a long title that truncates", metadata: { work_stage: workStage("validation", "Validation and second-pass review", "blocked") } };
  const recon = { ...base, id: "work-recon", title: "Sweep the sample service", metadata: { work_stage: workStage("recon", "Recon", "ready") } };
  const plain = { ...base, id: "work-plain", title: "Operator research", metadata: {} };
  const caseChat = { ...base, id: "work-case", title: "Butler check · host command stalled", parent_session_id: "work-butler",
    metadata: { control_assistant: true, butler_initiated: true, butler_recovery_case_id: "case-1", butler_case_status: "investigating" } };
  const butler = { ...base, id: "work-butler", title: "Butler", metadata: { control_assistant: true } };
  const items = [simulation, validation, recon, plain, caseChat, butler];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") return route.fulfill({ json: items });
    if (path.endsWith("/chat/control-assistant/session")) return route.fulfill({ json: butler });
    if (path.endsWith("/chat/session-activity")) return route.fulfill({ json: [] });
    const selected = items.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && route.request().method() === "GET") return route.fulfill({ json: selected });
    if (/\/chat\/sessions\/work-[^/]+\/messages$/.test(path)) return route.fulfill({ json: [] });
    if (/\/chat\/sessions\/work-[^/]+\/pending-turn$/.test(path)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${validation.id}`, "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;

  // The open chat names its project stage beside the title; no Butler line on a goal chat.
  const header = mobile ? page.locator(".mobile-conversation-header") : page.locator(".conversation-heading");
  const headerStage = header.locator(".chat-work-stage");
  await expect(headerStage).toHaveAttribute("data-state", "blocked");
  await expect(headerStage.locator(".chat-work-stage-text")).toHaveText("Validation and second-pass review");
  await expect(headerStage).toHaveAttribute("title", "Work stage Validation and second-pass review: Sample Validation and second-pass review item with a long title, blocked");
  await expect(header.locator(".butler-stage")).toHaveCount(0);
  const headerBox = await header.boundingBox();
  const stageBox = await headerStage.boundingBox();
  expect(stageBox && headerBox && stageBox.x + stageBox.width <= headerBox.x + headerBox.width + 1).toBe(true);

  const show = page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const row = (id: string) => sidebar.locator(`[data-session-id="${id}"]`);
  await expect(row(validation.id)).toBeVisible();
  // Dots use the Projects page tile states: blue in progress, red blocked, green not started.
  for (const [chat, state, label] of [[simulation, "active", "Simulation"], [validation, "blocked", "Validation and second-pass review"], [recon, "normal", "Recon"]] as const) {
    const label_ = row(chat.id).locator(".chat-work-stage");
    await expect(label_, chat.id).toHaveAttribute("data-state", state);
    await expect(label_.locator(".chat-work-stage-text")).toHaveText(label);
    const rowBox = await row(chat.id).boundingBox();
    const labelBox = await label_.boundingBox();
    expect(rowBox && labelBox && labelBox.x + labelBox.width <= rowBox.x + rowBox.width + 1 && labelBox.height < 24, `${chat.id} stage on one line inside its row`).toBe(true);
  }
  await expect(row(validation.id)).toHaveAccessibleName(/Work stage Validation and second-pass review, blocked/);
  await expect(row(plain.id).locator(".chat-work-stage")).toHaveCount(0);
  // Butler's case status stays a quieter "Butler · …" line, never in the stage slot.
  await sidebar.getByRole("button", { name: /^Expand 1 chat for Butler/ }).click();
  await expect(row(caseChat.id).locator(".butler-stage")).toHaveText("Butler · Investigating");
  await expect(row(caseChat.id).locator(".chat-work-stage")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include("#workbench-conversations").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("assistant upgrade sidebar follows subagents created during an active turn", async ({ page }) => {
  const parent = { ...entity, id: "live-sidebar-parent", engagement_id: "scratch-project", title: "Active investigation", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const child = { ...entity, id: "live-sidebar-child", engagement_id: "scratch-project", title: "Subagent · New research", backend: "provider", provider_profile_id: "provider-a", parent_session_id: parent.id, model: "model-a", metadata: { subagent_id: "live-subagent" } };
  let childSaved = false;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") {
      return route.fulfill({ json: childSaved ? [child, parent] : [parent] });
    }
    if (path.endsWith("/chat/session-activity")) {
      return route.fulfill({ json: [{ session_id: parent.id, state: "working", turn_id: "active-turn" }] });
    }
    await route.fallback();
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const show = page.getByRole("button", { name: (page.viewportSize()?.width ?? 1440) <= 760 ? "Open conversations" : "Show conversations" });
  if (await show.isVisible()) await show.click();
  await expect(sidebar.locator('[data-session-id="live-sidebar-parent"]')).toBeVisible();
  await expect(sidebar.getByRole("button", { name: "Expand 1 subagent for Active investigation" })).toHaveCount(0);

  childSaved = true;
  await expect(sidebar.getByRole("button", { name: "Expand 1 subagent for Active investigation" })).toBeVisible({ timeout: 15_000 });
  await sidebar.getByRole("button", { name: "Expand 1 subagent for Active investigation" }).click();
  await expect(sidebar.locator('[data-session-id="live-sidebar-child"]')).toBeVisible();
});

test("stabilization conversation bulk delete reconciles stale rows and preserves the blocking diagnostic", async ({ page }, testInfo) => {
  let deleteStarted = false;
  const active = { ...entity, id: "conversation-active", engagement_id: "scratch-project", title: "Active investigation", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const stale = { ...entity, id: "conversation-stale", engagement_id: "scratch-project", title: "Already removed", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat/session-activity")) {
      await route.fulfill({ json: [{ session_id: active.id, state: "idle", turn_id: null }] });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: deleteStarted ? [active] : [active, stale] });
      return;
    }
    if (path.endsWith(`/chat-sessions/${active.id}`) && request.method() === "DELETE") {
      deleteStarted = true;
      await route.fulfill({
        status: 409,
        contentType: "application/json",
        body: JSON.stringify({
          detail: "conversation cannot be deleted while a harness turn is active",
          error_id: "err_active_harness_turn",
          retryable: true,
          reason_code: "state_conflict",
          operator_detail: "A harness turn is still running for this conversation.",
          impact: "The conversation was preserved.",
          recovery_action: "Stop the response and retry",
          recovery_destination: `/?view=chat&session=${active.id}`,
        }),
      });
      return;
    }
    if (path.endsWith(`/chat-sessions/${stale.id}`) && request.method() === "DELETE") {
      deleteStarted = true;
      await route.fulfill({ status: 404, json: { detail: "chat_sessions entity not found", error_id: "err_already_deleted", retryable: false } });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  await page.getByRole("button", { name: mobile ? "Open conversations" : "Show conversations", exact: true }).click();
  const conversations = page.getByRole("complementary", { name: "Conversations" });
  await expect(conversations.getByText("Active investigation", { exact: true })).toBeVisible();
  await expect(conversations.getByText("Already removed", { exact: true })).toBeVisible();
  await conversations.getByRole("button", { name: "More conversation actions" }).click();
  await page.getByRole("menuitem", { name: "Delete all conversations" }).click();
  await page.getByRole("dialog", { name: "Delete all conversations?" }).getByRole("button", { name: "Delete all conversations" }).click();

  await expect(conversations.getByText("Already removed", { exact: true })).toHaveCount(0);
  await expect(conversations.getByText("Active investigation", { exact: true })).toBeVisible();
  const notice = page.getByRole("alert").filter({ hasText: "1 of 2 conversations could not be deleted" });
  await expect(notice).toContainText("conversation cannot be deleted while a harness turn is active");
  await expect(notice).toContainText("Reference: err_active_harness_turn · state conflict");
  await expect(notice.getByRole("link", { name: "Stop the response and retry" })).toHaveAttribute("href", `/?view=chat&session=${active.id}`);
  await expect(notice.getByText("Reference: pending local diagnostic")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await testInfo.attach("conversation-delete-reconciliation", {
    body: JSON.stringify({ viewport: page.viewportSize(), staleRemoved: true, activePreserved: true, reference: "err_active_harness_turn" }),
    contentType: "application/json",
  });
});

test("conversation pane defaults closed and restores its device preference without changing URL identity", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) <= 760, "Desktop conversation-pane contract");
  await openWorkspace(page, "/?view=chat", "Workbench");

  await expect(page.getByRole("complementary", { name: "Conversations" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Show conversations" })).toHaveAttribute("aria-expanded", "false");
  expect(await page.evaluate(() => localStorage.getItem("nebula.conversations.open"))).toBeNull();

  await page.getByRole("button", { name: "Show conversations" }).click();
  const conversations = page.getByRole("complementary", { name: "Conversations" });
  await expect(conversations).toBeVisible();
  expect(await conversations.evaluate((element) => Math.round(element.getBoundingClientRect().width))).toBe(280);
  expect(await page.evaluate(() => localStorage.getItem("nebula.conversations.open"))).toBe("true");
  await expect(page).toHaveURL(/\?view=chat$/);

  await page.reload();
  await expect(conversations).toBeVisible();
  await expect(page.getByRole("button", { name: "Hide conversations" }).first()).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByText("0 tokens", { exact: true })).toHaveCount(0);

  await page.getByRole("button", { name: "Hide conversations" }).last().click();
  await expect(conversations).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("nebula.conversations.open"))).toBe("false");
  await expect(page).toHaveURL(/\?view=chat$/);
});

test("conversation actions menu stays open while the transcript scrolls and the list never shifts sideways", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) <= 1100, "Desktop conversation-pane contract");
  const sessionId = "menu-scroll-chat";
  const session = { ...entity, id: sessionId, engagement_id: "scratch-project", title: "Menu scroll review", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} };
  const messages = Array.from({ length: 24 }, (_, index) => ({
    ...entity, id: `menu-scroll-${index}`, engagement_id: "scratch-project", session_id: sessionId, sequence: index + 1,
    role: index % 2 ? "assistant" : "user", content: `Line ${index + 1}\n\n${"A long paragraph that makes the transcript scroll. ".repeat(6)}`, citations: [], metadata: {},
  }));
  await installReasoningProvider(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) await route.fulfill({ json: [session, ...Array.from({ length: 24 }, (_, index) => ({
      ...session, id: `menu-scroll-other-${index}`, title: `Saved conversation ${index}`,
    }))] });
    else if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) await route.fulfill({ json: messages });
    else if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) await route.fulfill({ json: null });
    else await route.fallback();
  });
  await page.goto(`/?view=chat&session=${sessionId}`);
  await page.getByRole("button", { name: "Show conversations" }).click();
  const conversations = page.getByRole("complementary", { name: "Conversations" });
  await expect(conversations).toBeVisible();
  // The resize handle straddles the list's edge; the list must not become a
  // sideways scroller that focus or script can shift.
  expect(await conversations.evaluate((element) => { element.scrollLeft = 40; return element.scrollLeft; })).toBe(0);

  // Pointer users reveal the row's actions by hovering it.
  await conversations.locator(".session-list-item", { hasText: "Menu scroll review" }).hover();
  await conversations.getByRole("button", { name: "More actions for Menu scroll review" }).click();
  const menu = page.getByRole("menu", { name: "Actions for Menu scroll review" });
  await expect(menu).toBeVisible();
  expect(await conversations.evaluate((element) => element.scrollLeft)).toBe(0);
  // A transcript that scrolls (a streaming reply follows the bottom) does not move the trigger.
  const transcript = page.locator(".chat-scroll");
  await transcript.evaluate((element) => { element.scrollTop = 0; element.dispatchEvent(new Event("scroll")); });
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await expect(menu).toBeVisible();
  await expect(menu.getByRole("menuitem", { name: "Export transcript" })).toBeVisible();
  // A queued scroll event leaves a visible trigger and its anchored menu usable.
  await conversations.locator("nav").evaluate((element) => element.dispatchEvent(new Event("scroll")));
  await expect(menu).toBeVisible();
  // Moving the trigger out of the list viewport closes its menu.
  await conversations.locator("nav").evaluate((element) => {
    element.scrollTop = element.scrollHeight;
    element.dispatchEvent(new Event("scroll"));
  });
  await expect(menu).toHaveCount(0);
});

test("conversation More actions remain usable on mobile Workbench navigation", async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "conversation-actions-test",
        engagement_id: "scratch-project",
        title: "Conversation action review",
        backend: "provider",
        provider_profile_id: null,
        harness_profile_id: null,
        harness_session_id: null,
        model: null,
        metadata: {},
      }]) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "Open conversations", exact: true }).click();
  } else await page.getByRole("button", { name: "Show conversations" }).click();
  const row = page.locator(".session-list-item").filter({ hasText: "Conversation action review" });
  const trigger = row.getByRole("button", { name: "More actions for Conversation action review" });
  await row.hover();
  await expect(trigger).toHaveCSS("opacity", "1");

  await trigger.click();
  const menu = page.getByRole("menu", { name: "Actions for Conversation action review" });
  await expect(menu).toBeVisible();
  const menuBounds = (await menu.boundingBox())!;
  expect(menuBounds.y).toBeGreaterThanOrEqual(0);
  expect(menuBounds.y + menuBounds.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  await expect(menu.getByRole("menuitem", { name: "Copy link" })).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(menu.getByRole("menuitem", { name: "Export transcript" })).toBeFocused();
  await page.keyboard.press("End");
  await expect(menu.getByRole("menuitem", { name: "Delete" })).toBeFocused();
  await page.keyboard.press("ArrowUp");
  await expect(menu.getByRole("menuitem", { name: "Archive" })).toBeFocused();
  await page.keyboard.press("ArrowUp");
  await expect(menu.getByRole("menuitem", { name: "Set purple flag for Conversation action review" })).toBeFocused();
  await page.keyboard.press("Home");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await expect(menu.getByRole("menuitem", { name: "Rename" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(menu).toHaveCount(0);
  await expect(trigger).toBeFocused();

  await trigger.click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  await expect(page.getByRole("textbox", { name: "Rename conversation Conversation action review" })).toBeVisible();
  await page.keyboard.press("Escape");

  await trigger.click();
  await page.getByRole("menuitem", { name: "Delete" }).click();
  const confirmation = page.getByRole("dialog", { name: "Delete Conversation action review?" });
  await expect(confirmation).toBeVisible();
  await confirmation.getByRole("button", { name: "Cancel" }).click();

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    const triggerBox = await trigger.boundingBox();
    expectTouchTarget(triggerBox?.width);
    expectTouchTarget(triggerBox?.height);
  }
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

test("the 320px mobile companion keeps controls visible and the composer above navigation", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "One browser run covers the explicit 320px boundary.");
  await page.setViewportSize({ width: 320, height: 700 });
  await setInitialZeroDark(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "Start new chat", exact: true }).click();

  const geometry = await page.locator(".sessions-page").evaluate((element) => {
    const toolbar = document.querySelector<HTMLElement>(".session-toolbar")!.getBoundingClientRect();
    const composer = element.querySelector<HTMLElement>(".chat-composer")!.getBoundingClientRect();
    const navigation = element.querySelector<HTMLElement>(".mobile-companion-nav")!.getBoundingClientRect();
    const composerInput = element.querySelector<HTMLTextAreaElement>(".chat-composer textarea")!;
    const duplicateDock = document.querySelector<HTMLElement>(".side-nav.zero-anchor-dock");
    const navigationIcons = [...element.querySelectorAll<SVGElement>(".mobile-companion-nav svg")]
      .map((icon) => icon.getBoundingClientRect())
      .map(({ width, height }) => ({ width, height }));
    return {
      composerBottom: composer.bottom,
      navigationTop: navigation.top,
      toolbarHeight: toolbar.height,
      pageWidth: element.scrollWidth,
      viewportWidth: window.innerWidth,
      duplicateDockDisplay: duplicateDock ? getComputedStyle(duplicateDock).display : "missing",
      composerFontSize: Number.parseFloat(getComputedStyle(composerInput).fontSize),
      navigationIcons,
    };
  });
  expect(geometry.composerBottom).toBeLessThanOrEqual(geometry.navigationTop - 1);
  expect(geometry.toolbarHeight).toBeLessThanOrEqual(58);
  expect(geometry.pageWidth).toBeLessThanOrEqual(geometry.viewportWidth);
  expect(geometry.duplicateDockDisplay).toBe("none");
  expect(geometry.composerFontSize).toBeGreaterThanOrEqual(16);
  expect(geometry.navigationIcons).toHaveLength(4);
  expect(geometry.navigationIcons.every(({ width, height }) => width >= 18 && height >= 18)).toBe(true);

  await page.getByRole("button", { name: "More workbench views" }).click();
  const focusAction = page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" });
  await expect(focusAction).toBeVisible();
  await focusAction.click();
  const fullScreenGeometry = await page.locator(".sessions-page.full-screen").evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    return {
      top: bounds.top,
      right: bounds.right,
      bottom: bounds.bottom,
      left: bounds.left,
      navigationDisplay: getComputedStyle(element.querySelector<HTMLElement>(".mobile-companion-nav")!).display,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    };
  });
  expect(fullScreenGeometry).toEqual({
    top: 0,
    right: 320,
    bottom: 700,
    left: 0,
    navigationDisplay: "none",
    viewportWidth: 320,
    viewportHeight: 700,
  });
  await page.getByRole("button", { name: "Exit focus mode" }).click();

  await page.getByRole("button", { name: "More workbench views" }).click();
  const more = page.getByRole("dialog", { name: "More" });
  await expect(more).toBeVisible();
  for (const label of ["Files", "Notes", "Missions", "Code", "Browser"]) {
    await expect(more.getByRole("button", { name: label, exact: true })).toBeVisible();
  }
  const accessibility = await new AxeBuilder({ page }).include(".mobile-more-panel").analyze();
  expect(accessibility.violations).toEqual([]);
  await more.getByRole("button", { name: /^Files/ }).click();
  await expect(page.getByRole("button", { name: "More workbench views" })).toBeVisible();
});

test("host folder picker remains usable as a bounded project workflow", async ({ page }, testInfo) => {
  test.skip(!["desktop", "compact"].includes(testInfo.project.name) && !testInfo.project.name.startsWith("mobile-"), "Covered by the permanent desktop and mobile browser projects.");
  await setInitialZeroDark(page);
  const mobile = testInfo.project.name.startsWith("mobile-");
  await openWorkspace(page, mobile ? "/?view=chat" : "/settings", mobile ? "Workbench" : "Settings");
  if (mobile) await page.getByRole("button", { name: "More workbench views" }).click();
  await page.getByRole("button", { name: "Switch project" }).click();
  const switcher = page.getByRole("dialog", { name: "Project switcher" });
  await switcher.getByRole("button", { name: "New project" }).click();
  await switcher.getByLabel("Name", { exact: true }).fill("Folder picker acceptance");
  await switcher.getByRole("button", { name: "Browse folders" }).click();

  const dialog = page.getByRole("dialog", { name: "Choose project folder" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText("Nebula host")).toBeVisible();
  await expect(dialog.getByText("/home/agent", { exact: true })).toBeVisible();
  const geometry = await dialog.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    const footerButtons = [...element.querySelectorAll<HTMLElement>("footer button")].map((button) => button.getBoundingClientRect());
    return {
      left: bounds.left,
      right: bounds.right,
      top: bounds.top,
      bottom: bounds.bottom,
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
      footerButtons: footerButtons.map(({ height, left, right }) => ({ height, left, right })),
    };
  });
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.top).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.bottom).toBeLessThanOrEqual(geometry.viewportHeight + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  const minimumActionHeight = testInfo.project.name.startsWith("mobile-") ? 44 : 32;
  expect(
    geometry.footerButtons.every(({ height, left, right }) => height >= minimumActionHeight && left >= 0 && right <= geometry.viewportWidth + 1),
    JSON.stringify(geometry),
  ).toBe(true);

  await dialog.getByRole("button", { name: "New folder" }).click();
  await dialog.getByRole("textbox", { name: "New folder name" }).fill("fresh-assessment");
  await dialog.getByRole("button", { name: "Create folder" }).click();
  await expect(dialog.getByText("/home/agent/fresh-assessment", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Select folder" })).toBeFocused();
  await dialog.getByRole("button", { name: "Up one level" }).click();

  const filter = dialog.getByRole("searchbox", { name: "Filter folders" });
  await expect(filter).toBeEnabled();
  await filter.fill("Z-FOLDER");
  await expect(dialog.getByRole("button", { name: "z-folder-loaded-from-the-next-page" })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "a-very-long-project-folder-name-that-must-not-expand-the-dialog" })).toHaveCount(0);
  await dialog.getByRole("button", { name: "Clear folder filter" }).click();
  await expect(filter).toHaveValue("");

  const loadMore = dialog.getByRole("button", { name: "Load more folders" });
  await expect(loadMore).toBeVisible();
  await loadMore.click();
  await expect(dialog.getByRole("button", { name: "z-folder-loaded-from-the-next-page" })).toBeVisible();
  await expect(loadMore).toHaveCount(0);

  await dialog.getByRole("button", { name: "a-very-long-project-folder-name-that-must-not-expand-the-dialog" }).click();
  await expect(dialog.getByText("/home/agent/a-very-long-project-folder-name-that-must-not-expand-the-dialog", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Select folder" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(switcher.getByLabel("Project folder", { exact: true })).toHaveValue("/home/agent/a-very-long-project-folder-name-that-must-not-expand-the-dialog");
  await expect(switcher.getByRole("button", { name: "Browse folders" })).toBeFocused();

  await switcher.getByRole("button", { name: "Browse folders" }).click();
  await expect(page.getByRole("dialog", { name: "Choose project folder" }).getByText("/home/agent/a-very-long-project-folder-name-that-must-not-expand-the-dialog", { exact: true })).toBeVisible();
  if (testInfo.project.name.startsWith("mobile-")) {
    await page.getByRole("button", { name: "Close folder browser" }).click();
  } else {
    await page.keyboard.press("Escape");
  }
  await expect(page.getByRole("dialog", { name: "Choose project folder" })).toHaveCount(0);

  const accessibility = await new AxeBuilder({ page }).include(".engagement-menu").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("phone shell project switcher search finds active and archived projects", async ({ page }) => {
  await page.route(/\/api\/v1\/engagements(?:\?|$)/, route => route.fulfill({ json: [
    { ...entity, id: "scratch-project", name: "Scratch Project", status: "active", tags: [], metadata: {} },
    { ...entity, id: "alpha-project", name: "Alpha Project", client_name: "Example Org", status: "active", tags: [], metadata: {} },
    { ...entity, id: "past-project", name: "Past Review", client_name: "Orion", status: "archived", tags: [], metadata: {} },
  ] }));
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  await openWorkspace(page, mobile ? "/?view=chat" : "/settings", mobile ? "Workbench" : "Settings");
  if (mobile) await page.getByRole("button", { name: "More workbench views" }).click();
  await page.getByRole("button", { name: "Switch project" }).click();
  const switcher = page.getByRole("dialog", { name: "Project switcher" });
  const search = switcher.getByRole("textbox", { name: "Search projects" });
  await expect(search).toBeFocused();
  await search.fill("aLpHa");
  await expect(switcher.getByText("Alpha Project")).toBeVisible();
  await expect(switcher.getByText("Scratch Project")).toHaveCount(0);
  const searchStyle = await search.evaluate(element => {
    const styles = getComputedStyle(element.closest(".engagement-search")!);
    return { outline: styles.outlineStyle, border: styles.borderColor };
  });
  expect(searchStyle.outline).toBe("none");
  expect(searchStyle.border).not.toBe("rgb(81, 88, 98)");
  const alphaRow = switcher.locator(".project-switcher-row > button:first-child").filter({ hasText: "Alpha Project" });
  const alphaRowBox = await alphaRow.boundingBox();
  expect(alphaRowBox).not.toBeNull();
  expect(alphaRowBox!.height).toBeGreaterThanOrEqual(60);
  const archiveAction = switcher.getByRole("button", { name: "Remove project Alpha Project", exact: true });
  const archiveActionBox = await archiveAction.boundingBox();
  expect(archiveActionBox).not.toBeNull();
  expect(archiveActionBox!.width).toBeGreaterThanOrEqual(44);
  expect(archiveActionBox!.height).toBeGreaterThanOrEqual(44);
  const createActionBox = await switcher.getByRole("button", { name: "New project", exact: true }).boundingBox();
  expect(createActionBox).not.toBeNull();
  expect(createActionBox!.height).toBeGreaterThanOrEqual(44);
  await search.fill("orion");
  await expect(switcher.getByText("No matching projects.")).toBeVisible();
  await switcher.getByRole("button", { name: "Archived projects (1)" }).click();
  await expect(switcher.getByText("Past Review")).toBeVisible();
  await switcher.getByRole("button", { name: "Clear project search" }).click();
  await expect(search).toHaveValue("");
  await expect(search).toBeFocused();
  const [menuBox, searchBox] = await Promise.all([switcher.boundingBox(), search.boundingBox()]);
  expect(menuBox).not.toBeNull();
  expect(searchBox).not.toBeNull();
  expect(menuBox!.x).toBeGreaterThanOrEqual(0);
  expect(menuBox!.x + menuBox!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  expect(searchBox!.height).toBeGreaterThanOrEqual(44);
  const accessibility = await new AxeBuilder({ page }).include(".engagement-menu").withTags(["wcag2a", "wcag2aa"]).analyze();
  expect(accessibility.violations).toEqual([]);
  await page.keyboard.press("Escape");
  if (mobile && !(await page.getByRole("button", { name: "Switch project" }).isVisible())) {
    await page.getByRole("button", { name: "More workbench views" }).click();
  }
  await page.getByRole("button", { name: "Switch project" }).click();
  await expect(switcher.getByRole("textbox", { name: "Search projects" })).toHaveValue("");
});

reloadTest("stabilization empty project offers the existing project picker after reload", async ({ page }, testInfo) => {
  await page.route(/\/api\/v1\/engagements(?:\?|$)/, route => route.fulfill({json: []}));
  await page.goto("/?view=chat");
  await expect(page.getByRole("heading", {name: "Choose a project"})).toBeVisible();
  await expect(page.getByText("Opening project…", {exact: true})).toHaveCount(0);
  await page.reload();
  const choose = page.getByRole("button", {name: "Choose project", exact: true});
  await expect(choose).toBeVisible();
  await choose.focus();
  await page.keyboard.press("Enter");
  const picker = page.getByRole("dialog", {name: "Project switcher"});
  await expect(picker).toBeVisible();
  await picker.getByRole("button", {name: "New project"}).click();
  await expect(picker.getByLabel("Name", {exact: true})).toBeFocused();
  await picker.getByLabel("Name", {exact: true}).fill("Disposable workspace");
  const create = picker.getByRole("button", {name: "Create in Host mode", exact: true});
  await create.scrollIntoViewIfNeeded();
  await expect(create).toBeInViewport();
  const bounds = (await picker.boundingBox())!;
  expect(bounds.y).toBeGreaterThanOrEqual(0);
  expect(bounds.y + bounds.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", await page.locator("body").evaluate(el => el.clientWidth));
  await testInfo.attach("empty-project-recovery", {body: await page.screenshot(), contentType: "image/png"});
});

test("stabilization workspace notices leave the composer reachable", async ({page}, testInfo) => {
  test.setTimeout(75_000);
  let healthReads = 0;
  await page.route(/\/api\/v1\/health(?:\?|$)/, route => {
    healthReads += 1;
    return route.fulfill({json: {status: "ok", version: "3.0.0", mode: "local", runner: "ready", human_pty: "unavailable", container_terminal: "configured", diagnostics: {writable: true, degraded: false, browser_event_ingress: "disabled"}}});
  });
  await page.route(/\/api\/v1\/harnesses(?:\?|$)/, route => route.fulfill({json: [{
    ...entity, id: "notice-fixture", name: "Configured fixture", kind: "grok_acp",
    connection_mode: "spawn", transport: "stdio", executable: "/bin/true", auth_mode: "existing_session",
    enabled: true, default_model: "fixture", privacy: {local_only: true, permits_sensitive_data: true},
    capabilities: {models: ["fixture"], checked_at: entity.updated_at, authentication_state: "verified"},
  }]}));
  await setInitialZeroDark(page);
  await page.goto("/?view=chat");
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  const composer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
  await expect(composer).toBeVisible();
  const goalEntry = page.getByRole("button", {name: "Add goal", exact: true});
  await expect(goalEntry).toBeVisible();
  for (const landscape of [false, true]) {
    if (landscape) await page.setViewportSize({width: 844, height: 390});
    for (const detail of ["Browser event capture is disabled for this binding.", "Local diagnostic storage is temporarily unavailable. ".repeat(8)]) {
      await page.evaluate(reason => window.dispatchEvent(new CustomEvent("nebula-diagnostics-health", {detail: {available: false, reason}})), detail);
      await expect(page.locator(".diagnostics-unavailable")).toBeVisible();
      await composer.fill("Keep my draft and primary actions visible.");
      const send = page.getByRole("button", {name: "Send message", exact: true});
      await expect(send).toBeEnabled();
      const geometry = await send.evaluate(button => {
        const rect = button.getBoundingClientRect();
        const panel = button.closest('.chat-panel')!;
        const box = button.closest('.chat-composer')!.getBoundingClientRect();
        // Transcript search is an on-demand panel behind one toggle; the toggle must stay reachable.
        // Phones reach it from the chat header's Conversation actions menu.
        const searchToggle = document.querySelector<HTMLElement>('.transcript-search-toggle, .mobile-conversation-header [aria-label="Conversation actions"]')!.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return {
          bottom: rect.bottom, height: rect.height, width: rect.width, hit: button.contains(hit),
          boundary: document.querySelector("main")!.getBoundingClientRect().bottom,
          composerBottom: box.bottom, panelBottom: panel.getBoundingClientRect().bottom,
          searchToggleTop: searchToggle.top, searchToggleBottom: searchToggle.bottom,
          summaryHeight: searchToggle.height,
        };
      });
      await testInfo.attach(`workspace-notices-${landscape ? "landscape" : "portrait"}`, {body: await page.screenshot(), contentType: "image/png"});
      expect(geometry.bottom, JSON.stringify(geometry)).toBeLessThanOrEqual(geometry.boundary);
      expect(geometry.composerBottom, JSON.stringify(geometry)).toBeLessThanOrEqual(geometry.panelBottom);
      expect(geometry.searchToggleTop, JSON.stringify(geometry)).toBeGreaterThanOrEqual(0);
      expect(geometry.searchToggleBottom, JSON.stringify(geometry)).toBeLessThanOrEqual(geometry.boundary);
      expectTouchTarget(geometry.height);
      expectTouchTarget(geometry.width);
      expectTouchTarget(geometry.summaryHeight);
      expect(geometry.hit, JSON.stringify(geometry)).toBe(true);
      await expect(composer).toBeInViewport({ratio: 1});
      await expect(goalEntry).toBeInViewport({ratio: 1});
      if (testInfo.project.use.hasTouch) expectTouchTarget((await goalEntry.boundingBox())?.height);
      await send.focus();
      await expect(send).toBeFocused();
      await expect(composer).toHaveValue("Keep my draft and primary actions visible.");
      expect((await new AxeBuilder({page}).include("main").analyze()).violations).toEqual([]);
      const details = page.getByRole("button", {name: "Diagnostics notice details", exact: true});
      const noticeBounds = await details.evaluate(button => {
        const row = button.closest('.workspace-notices')!.getBoundingClientRect();
        const controls = [...button.closest('.diagnostics-unavailable')!.querySelectorAll('button, strong')];
        return controls.map(control => {
          const r = control.getBoundingClientRect();
          return {label: control.textContent || control.getAttribute('aria-label'), top: r.top, bottom: r.bottom, rowTop: row.top, rowBottom: row.bottom, transform: getComputedStyle(control).transform, fits: r.top >= row.top && r.bottom <= row.bottom && r.left >= row.left && r.right <= row.right};
        });
      });
      expect(noticeBounds.every(control => control.fits), JSON.stringify(noticeBounds)).toBe(true);
      await details.click();
      const dialog = page.getByRole("dialog", {name: /(?:Local diagnostics|Browser event capture) (?:are|is) unavailable/});
      await expect(dialog).toBeVisible();
      if (!landscape && detail.startsWith("Browser event capture")) {
        const beforePoll = healthReads;
        await expect.poll(() => healthReads, {timeout: 8_000}).toBeGreaterThan(beforePoll);
        await expect(dialog, "An unchanged health sample must not close diagnostics being read").toBeVisible();
      }
      await expect(dialog.getByRole("button", {name: "Close", exact: true})).toBeInViewport();
      expect((await new AxeBuilder({page}).include(".diagnostics-notice-dialog").analyze()).violations).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
      await expect(details).toBeFocused();
      await expect(composer).toHaveValue("Keep my draft and primary actions visible.");
    }
  }
  await testInfo.attach("workspace-notices", {body: await page.screenshot(), contentType: "image/png"});
  await page.getByRole("button", {name: "Dismiss diagnostics notice", exact: true}).click();
  await expect(page.locator(".diagnostics-unavailable")).toHaveCount(0);
});

// Simulates Core outages at the network boundary. The monitor proves
// reachability from any answered request and probes only when idle, so an
// outage must fail every Core request, not just the health read.
async function routeCoreOutage(page: Page) {
  const outage = {probes: 0, down: false, missOneProbe: false};
  await page.route(/\/api\/v1\//, async route => {
    const path = new URL(route.request().url()).pathname;
    const probe = /\/api\/v1\/health(?:\/live)?$/.test(path);
    if (probe) outage.probes += 1;
    if (outage.missOneProbe) {
      // A transient miss: Core stops answering until one probe has failed.
      if (probe) outage.missOneProbe = false;
      await route.abort("connectionfailed");
      return;
    }
    if (outage.down) {
      await route.abort("connectionfailed");
      return;
    }
    if (path.endsWith("/health/live")) {
      await route.fulfill({json: {status: "alive"}});
      return;
    }
    if (path.endsWith("/health")) {
      await route.fulfill({json: {
        status: "ok",
        version: "3.0.0",
        mode: "local",
        runner: "ready",
        human_pty: "unavailable",
        container_terminal: "configured",
        diagnostics: {writable: true, degraded: false, browser_event_ingress: "enabled"},
      }});
      return;
    }
    await route.fallback();
  });
  return outage;
}

test("stabilization LAN connection keeps the workspace through a transient miss and recovers after confirmed loss", async ({page}) => {
  test.setTimeout(60_000);
  const outage = await routeCoreOutage(page);
  await page.route(/\/api\/v1\/harnesses(?:\?|$)/, route => route.fulfill({json: [{
    ...entity,
    id: "connection-resilience-fixture",
    name: "Connection resilience fixture",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "/bin/true",
    auth_mode: "existing_session",
    enabled: true,
    default_model: "fixture",
    privacy: {local_only: true, permits_sensitive_data: true},
    capabilities: {models: ["fixture"], checked_at: entity.updated_at, authentication_state: "verified"},
  }]}));

  await page.goto("/?view=chat");
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  const composer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
  await composer.fill("Keep this unsent draft through reconnect.");

  const beforeTransientMiss = outage.probes;
  outage.missOneProbe = true;
  await expect.poll(() => outage.probes, {timeout: 15_000}).toBeGreaterThanOrEqual(beforeTransientMiss + 2);
  await expect(page.getByText("Nebula Core is unavailable.", {exact: true})).toHaveCount(0);
  await expect(composer).toHaveValue("Keep this unsent draft through reconnect.");

  const beforeConfirmedLoss = outage.probes;
  outage.down = true;
  await expect.poll(() => outage.probes, {timeout: 15_000}).toBeGreaterThanOrEqual(beforeConfirmedLoss + 3);
  await expect(page.getByText("Nebula Core is unavailable.", {exact: true})).toBeVisible();
  await expect(composer).toHaveValue("Keep this unsent draft through reconnect.");
  outage.down = false;

  const connection = page.locator(".connection-chip");
  await expect(connection).toHaveAccessibleName(/Nebula Core failed\. Retry connection/);
  expect(await connection.evaluate((button) => {
    const bounds = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2));
  })).toBe(true);
  await connection.click();

  await expect(page.getByText("Nebula Core is unavailable.", {exact: true})).toHaveCount(0, {timeout: 8_000});
  await expect(composer).toHaveValue("Keep this unsent draft through reconnect.");
});

test("stabilization composer keeps text typed through a window resize and a Core reconnect", async ({page}) => {
  test.setTimeout(60_000);
  const outage = await routeCoreOutage(page);
  await page.route(/\/api\/v1\/harnesses(?:\?|$)/, route => route.fulfill({json: [{
    ...entity,
    id: "draft-continuity-fixture",
    name: "Draft continuity fixture",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "/bin/true",
    auth_mode: "existing_session",
    enabled: true,
    default_model: "fixture",
    privacy: {local_only: true, permits_sensitive_data: true},
    capabilities: {models: ["fixture"], checked_at: entity.updated_at, authentication_state: "verified"},
  }]}));
  // A Core without a storage identity: each client keeps drafts in its own window scope.
  await page.route(/\/api\/v1\/runtime\/identity(?:\?|$)/, route => route.fulfill({status: 404, json: {detail: "Not found"}}));
  await page.goto("/?view=chat");
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  const composer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
  await composer.click();
  await page.keyboard.type("Typed before");
  // On a phone the software keyboard resizes the window mid-sentence; WebKit
  // drops later keystrokes if the caret's selection is cleared.
  const size = page.viewportSize()!;
  await page.setViewportSize({width: size.width, height: size.height - 160});
  await page.keyboard.type(" and after a resize.");
  await expect(composer).toHaveValue("Typed before and after a resize.");
  await page.setViewportSize(size);

  // A confirmed loss and a reconnect give the page a new client and scope.
  const beforeLoss = outage.probes;
  outage.down = true;
  await expect.poll(() => outage.probes, {timeout: 15_000}).toBeGreaterThanOrEqual(beforeLoss + 3);
  await expect(page.getByText("Nebula Core is unavailable.", {exact: true})).toBeVisible();
  outage.down = false;
  await page.locator(".connection-chip").click();
  await expect(page.getByText("Nebula Core is unavailable.", {exact: true})).toHaveCount(0, {timeout: 10_000});
  await expect(composer).toHaveValue("Typed before and after a resize.");
  await expect(composer).toBeEnabled();
  await composer.press("End");
  await page.keyboard.type(" Still here.");
  await expect(composer).toHaveValue("Typed before and after a resize. Still here.");
  await expect(page.locator(".chat-composer").getByRole("button", {name: "Send message", exact: true})).toBeEnabled();
});

test("project scope normalizes root URLs and confirms distinct authorization modes", async ({ page }) => {
  let durableScope = {
    ...entity,
    id: "scope-scratch",
    engagement_id: "scratch-project",
    allowed_cidrs: [] as string[],
    allowed_domains: ["example.com"],
    allowed_urls: [] as string[],
    allowed_ports: [443],
    allow_all_targets: false,
    bypass_permissions: false,
    not_before: null,
    not_after: null,
    prohibited_actions: [] as string[],
    local_only: true,
    max_concurrency: 1,
    grants: [] as unknown[],
    revision: 3,
  };
  await page.context().route("**/api/v1/engagements/scratch-project/scope", async (route) => {
    if (route.request().method() === "PUT") {
      const request = route.request().postDataJSON() as typeof durableScope & { expected_revision: number };
      expect(request.expected_revision).toBe(durableScope.revision);
      durableScope = {
        ...durableScope,
        ...request,
        allowed_domains: request.allowed_domains.map((value) => new URL(value.includes("://") ? value : `https://${value}`).hostname.toLowerCase()),
        revision: durableScope.revision + 1,
      };
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(durableScope) });
  });

  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings", exact: true }).click();
  await page.locator("details.settings-group > summary", { hasText: "Project Policy" }).click();
  const domains = page.getByLabel("Allowed domains");
  await domains.fill("https://www.Google.com/");
  const allTargets = page.getByRole("radio", {name: /All destinations/});
  await allTargets.check();
  await expect(page.getByText("Saved destination and port entries return when Bounded mode is selected.")).toBeVisible();
  await expect(domains).toBeDisabled();
  const policyGeometry = await page.locator("#engagement-policy-settings").evaluate((section) => {
    const sectionBounds = section.getBoundingClientRect();
    const panels = [...section.querySelectorAll<HTMLElement>(".policy-form")];
    const offenders = panels.flatMap((panel, panelIndex) => {
      const panelBounds = panel.getBoundingClientRect();
      const visibleSettings = panel.querySelectorAll<HTMLElement>(
        "input, select, textarea, .provider-consent, .provider-consent span, .inline-validation-notice, .inline-validation-notice span, .resource-form-grid, footer",
      );
      return [...visibleSettings].flatMap((setting) => {
        const bounds = setting.getBoundingClientRect();
        return bounds.left < panelBounds.left - 1 || bounds.right > panelBounds.right + 1
          ? [`panel ${panelIndex}: ${setting.tagName.toLowerCase()}.${setting.className}`]
          : [];
      });
    });
    return {
      offenders,
      panelTops: panels.map((panel) => panel.getBoundingClientRect().top),
      panelWidths: panels.map((panel) => panel.getBoundingClientRect().width),
      sectionClientWidth: section.clientWidth,
      sectionScrollWidth: section.scrollWidth,
      sectionLeft: sectionBounds.left,
      sectionRight: sectionBounds.right,
      viewportWidth: window.innerWidth,
    };
  });
  expect(policyGeometry.offenders).toEqual([]);
  expect(policyGeometry.panelTops[1]).toBeGreaterThan(policyGeometry.panelTops[0]);
  expect(Math.abs(policyGeometry.panelWidths[0] - policyGeometry.panelWidths[1])).toBeLessThanOrEqual(1);
  expect(policyGeometry.sectionScrollWidth).toBeLessThanOrEqual(policyGeometry.sectionClientWidth + 1);
  expect(policyGeometry.sectionLeft).toBeGreaterThanOrEqual(-1);
  expect(policyGeometry.sectionRight).toBeLessThanOrEqual(policyGeometry.viewportWidth + 1);
  await page.getByRole("button", { name: "Save scope" }).click();
  const confirmation = page.getByRole("dialog", { name: "Allow every network target and port?" });
  await expect(confirmation).toBeVisible();
  const accessibility = await new AxeBuilder({ page }).include(".dialog-backdrop").analyze();
  expect(accessibility.violations).toEqual([]);
  await confirmation.getByRole("button", { name: "Allow all targets" }).click();
  await expect(page.getByRole("status")).toContainText("Network scope updated");
  expect(durableScope.allowed_domains).toEqual(["www.google.com"]);
  expect(durableScope.allow_all_targets).toBe(true);
  expect(durableScope.bypass_permissions).toBe(false);

  await openWorkspace(page, "/", "Workbench");
  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings", exact: true }).click();
  await page.locator("details.settings-group > summary", { hasText: "Project Policy" }).click();
  await expect(page.getByRole("radio", {name: /All destinations/})).toBeChecked();
  await expect(page.getByLabel("Allowed domains")).toHaveValue("www.google.com");
  await expect(page.getByLabel("Allowed domains")).toBeDisabled();

  // Tap the visible option text, as an operator does on a phone. WebKit can
  // hit the small radio's native control while the settings panel scrolls.
  await page.getByRole("radio", {name: /Allow all/}).locator("..").getByText("Allow all", {exact: true}).click();
  await expect(page.getByRole("radio", {name: /Allow all/})).toBeChecked();
  await page.getByRole("checkbox", {name: /^Local only Do not send/}).locator("..").getByText("Local only", {exact: true}).click();
  await expect(page.getByRole("checkbox", {name: /^Local only Do not send/})).not.toBeChecked();
  await page.getByRole("button", {name: "Save scope"}).click();
  const bypassConfirmation = page.getByRole("dialog", {name: "Bypass Nebula permissions for this Project?"});
  await expect(bypassConfirmation).toBeVisible();
  await bypassConfirmation.getByRole("button", {name: "Allow all"}).click();
  await expect.poll(() => durableScope.bypass_permissions).toBe(true);
  expect(durableScope.allow_all_targets).toBe(true);
});

test("VPN settings keep upload and project routing calm at every width", async ({ page }) => {
  let selectedVpnProfile: string | null = null;
  let savedPersistence: string | null = null;
  const savedProfiles = [{
      ...entity,
      id: "vpn-preview",
      name: "Company VPN",
      filename: "company.ovpn",
      remote_host: "vpn.example.test",
      remote_port: 1194,
      protocol: "udp",
      fingerprint: "a".repeat(64),
      requires_credentials: true,
      available: true,
  }];
  await page.route("**/api/v1/vpn-profiles", async (route) => {
    if (route.request().method() === "POST") {
      const request = route.request().postDataJSON();
      savedPersistence = String(request.persistence);
      const uploaded = {
        ...entity,
        id: "vpn-uploaded",
        name: request.name,
        filename: request.filename,
        remote_host: "uk.example.test",
        remote_port: 1194,
        protocol: "udp",
        fingerprint: "b".repeat(64),
        requires_credentials: true,
        available: true,
      };
      savedProfiles.unshift(uploaded);
      await route.fulfill({ status: 201, contentType: "application/json", body: JSON.stringify(uploaded) });
      return;
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(savedProfiles) });
  });
  await page.route("**/api/v1/engagements/*/automation-policy", async (route) => {
    if (route.request().method() === "PUT") {
      selectedVpnProfile = String(route.request().postDataJSON().vpn_profile_id);
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ...entity,
        id: "runtime-policy-preview",
        engagement_id: "engagement-1",
        approval_policy: "on_boundary",
        network_enabled: selectedVpnProfile !== null,
        runner_profile_id: "local",
        vpn_profile_id: selectedVpnProfile,
        max_timeout_ms: 300000,
      }),
    });
  });
  await openWorkspace(page, "/settings#setup-settings", "Settings");
  const advanced = page.getByRole("link", { name: "Advanced settings", exact: true });
  await advanced.click();
  await expect(advanced).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".settings-detail")).toHaveAttribute("data-section", "advanced-settings");
  const automation = page.locator("details#automation-settings");
  const automationSummary = automation.locator(":scope > summary");
  await automationSummary.evaluate(summary => summary.scrollIntoView({ block: "center" }));
  if ((page.viewportSize()?.width ?? 1_000) <= 760) await activateControl(automationSummary);
  else await automationSummary.click();
  await expect(automation).toHaveJSProperty("open", true);
  const section = page.locator("#automation-runtime-settings");
  await expect(section.getByRole("heading", { name: "VPN egress" })).toBeVisible();
  await expect(section.getByText("Choose an OpenVPN profile")).toBeVisible();
  await expect(section.getByText("Credentials and storage")).toBeVisible();
  await expect(section.getByLabel("Username")).not.toBeVisible();
  await expect(section.getByText("Saved only — not connected to this project.")).toBeVisible();
  const useForProject = section.getByRole("button", { name: "Use for this project" });
  // Scroll like a phone operator and prove the sticky Settings tabs do not cover the tap point.
  await useForProject.evaluate(button => button.scrollIntoView({ block: "center" }));
  await expect.poll(() => useForProject.evaluate(button => {
    const box = button.getBoundingClientRect();
    const target = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return target === button || button.contains(target);
  })).toBe(true);
  if ((page.viewportSize()?.width ?? 1_000) <= 760) await activateControl(useForProject);
  else await useForProject.click();
  await expect.poll(() => selectedVpnProfile).toBe("vpn-preview");
  await expect(section.getByText("In use", { exact: true })).toBeVisible();
  await expect(section.getByText(/Selected for .* New terminals wait for the tunnel/)).toBeVisible();
  expect(selectedVpnProfile).toBe("vpn-preview");
  await section.locator('input[type="file"]').setInputFiles({
    name: "project.ovpn",
    mimeType: "application/x-openvpn-profile",
    buffer: Buffer.from("client\ndev tun\nremote uk.example.test 1194\nremote-cert-tls server\n"),
  });
  await section.getByText("Credentials and storage").click();
  await section.getByLabel("Username").fill("project-user");
  await section.getByLabel("Password").fill("project-password");
  await section.getByRole("button", { name: "Save for project" }).click();
  await expect(section.getByText("project", { exact: true })).toBeVisible();
  await expect(section.getByText(/Selected for .* New terminals wait for the tunnel/)).toBeVisible();
  expect(savedPersistence).toBe("vault");
  expect(selectedVpnProfile).toBe("vpn-uploaded");
  const geometry = await section.evaluate((element) => ({
    clientWidth: element.clientWidth,
    scrollWidth: element.scrollWidth,
    buttonHeights: [...element.querySelectorAll<HTMLElement>("button")].map((button) => button.getBoundingClientRect().height),
  }));
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  expect(geometry.buttonHeights.every((height) => height >= 30)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include("#automation-runtime-settings").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("assistant upgrade scrolls between current turn and latest message without overriding reader intent", async ({ page }, testInfo) => {
  test.skip(!["desktop", "compact", "mobile-chromium-small", "mobile-chromium-ledger-390", "mobile-chromium-wide", "mobile-webkit-small", "mobile-webkit", "mobile-webkit-wide"].includes(testInfo.project.name), "Covered by the desktop and mobile scroll projects.");
  const provider = {
    ...entity,
    id: "provider-scroll-test",
    name: "Scroll test provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["scroll-test-model"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "scroll-test-model" },
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([provider]) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const paragraph = "Streaming output keeps extending this response while the analyst reads the transcript. ";
      const deltas = Array.from({ length: 120 }, (_, index) => `${index + 1}. ${paragraph.repeat(3)}\n\n`);
      const content = deltas.join("");
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const frames: unknown[] = [
            { type: "started", provider_id: "provider-scroll-test", model: "scroll-test-model", session_id: "scroll-session", turn_id: "scroll-turn" },
            ...deltas.map((delta) => ({ type: "delta", provider_id: "provider-scroll-test", model: "scroll-test-model", delta })),
            {
              type: "done",
              provider_id: "provider-scroll-test",
              model: "scroll-test-model",
              session_id: "scroll-session",
              turn_id: "scroll-turn",
              message: { id: "scroll-assistant", role: "assistant", content },
              usage: { input_tokens: 4, output_tokens: 1200, total_tokens: 1204 },
              finish_reason: "stop",
              citations: [],
            },
          ];
          let index = 0;
          const timer = globalThis.setInterval(() => {
            const frame = frames[index++];
            if (frame) controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
            if (index >= frames.length) {
              globalThis.clearInterval(timer);
              controller.enqueue(encoder.encode("data: [DONE]\n\n"));
              controller.close();
            }
          }, 20);
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await expect(composer).toBeEnabled();
  await expect(page.getByRole("button", { name: "Scroll to start of current turn" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Scroll to latest message" })).toHaveCount(0);
  await composer.fill("Stream a long response for scroll testing.");
  await page.getByRole("button", { name: "Send message" }).click();
  const chatScroll = page.locator(".chat-scroll");
  await expect.poll(() => chatScroll.evaluate((element) => getComputedStyle(element).overscrollBehaviorY)).toBe("none");
  await expect.poll(() => chatScroll.evaluate((element) => element.scrollHeight - element.clientHeight)).toBeGreaterThan(500);
  await chatScroll.hover();
  let previousTrackpadPosition = await chatScroll.evaluate((element) => element.scrollTop);
  for (let index = 0; index < 8; index += 1) {
    if (testInfo.project.name.startsWith("mobile-webkit")) {
      await chatScroll.evaluate((element) => { element.scrollTop += 180; });
    } else {
      await page.mouse.wheel(0, 180);
    }
    await page.waitForTimeout(25);
    const currentTrackpadPosition = await chatScroll.evaluate((element) => element.scrollTop);
    expect(currentTrackpadPosition).toBeGreaterThanOrEqual(previousTrackpadPosition - 2);
    previousTrackpadPosition = currentTrackpadPosition;
  }
  const distanceFromBottom = () => chatScroll.evaluate((element) => element.scrollHeight - element.scrollTop - element.clientHeight);
  await expect.poll(distanceFromBottom).toBeLessThanOrEqual(2);
  const scrollToTurn = page.getByRole("button", { name: "Scroll to start of current turn" });
  await expect(scrollToTurn).toBeEnabled();
  expect((await scrollToTurn.boundingBox())?.height).toBeGreaterThanOrEqual(44);
  await scrollToTurn.click();
  await expect.poll(() => chatScroll.evaluate((element) => element.scrollTop)).toBeGreaterThan(24);
  await expect.poll(() => page.locator(".chat-message.assistant").last().evaluate((element) =>
    Math.abs(element.getBoundingClientRect().top - document.querySelector(".chat-scroll")!.getBoundingClientRect().top))).toBeLessThan(40);
  await expect(page.getByRole("button", { name: "Scroll to latest message" })).toBeEnabled();
  await chatScroll.evaluate((element) => element.dispatchEvent(new WheelEvent("wheel", { deltaY: -500, bubbles: true })));
  await page.waitForTimeout(50);
  await chatScroll.evaluate((element) => element.scrollTop = Math.max(0, element.scrollHeight - element.clientHeight - 500));
  await expect.poll(distanceFromBottom).toBeGreaterThan(100);
  const scrollToLatest = page.getByRole("button", { name: "Scroll to latest message" });
  await expect(scrollToLatest).toBeEnabled();
  await scrollToLatest.click();
  await expect.poll(distanceFromBottom).toBeLessThanOrEqual(2);
  await page.waitForTimeout(300);
  expect(await distanceFromBottom()).toBeLessThanOrEqual(2);

  await expect(page.getByRole("button", { name: "Stop response" })).toHaveCount(0, { timeout: 10_000 });
  await expect.poll(distanceFromBottom).toBeLessThanOrEqual(2);
  await expect.poll(async () => {
    const before = await chatScroll.evaluate((element) => element.scrollTop);
    await page.waitForTimeout(120);
    return Math.abs((await chatScroll.evaluate((element) => element.scrollTop)) - before);
  }).toBeLessThanOrEqual(2);

  await chatScroll.evaluate((element) => element.dispatchEvent(new WheelEvent("wheel", { deltaY: -500, bubbles: true })));
  if (testInfo.project.name.startsWith("mobile-webkit")) {
    await chatScroll.evaluate((element) => { element.scrollTop -= 500; });
  } else {
    await page.mouse.wheel(0, -500);
  }
  await expect.poll(distanceFromBottom).toBeGreaterThan(100);
  const readerPosition = await chatScroll.evaluate((element) => element.scrollTop);
  await page.waitForTimeout(300);
  expect(await chatScroll.evaluate((element) => element.scrollTop)).toBeLessThanOrEqual(readerPosition + 2);

});

test("assistant follow-up queue delegates ordered provider messages to Core", async ({ page }, testInfo) => {
  test.setTimeout(60_000);
  test.skip(![
    "desktop", "compact",
    "mobile-chromium-small", "mobile-chromium-ledger-390", "mobile-chromium-wide",
    "mobile-webkit-small", "mobile-webkit", "mobile-webkit-wide",
  ].includes(testInfo.project.name), "Covered by the permanent desktop and mobile assistant queue projects.");
  const provider = {
    ...entity,
    id: "provider-follow-up-queue",
    name: "Queue test provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["queue-test-model"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "queue-test-model" },
  };
  const activeGoal = {
    ...entity,
    id: "queue-goal",
    engagement_id: "scratch-project",
    session_id: "queue-session",
    objective: "Keep queued work manageable while the current goal runs",
    completion_criteria: ["The current response finishes"],
    plan: ["Finish the current response", "Continue with queued work"],
    current_step: 1,
    status: "running",
    usage: { input_tokens: 1200, output_tokens: 300, total_tokens: 1500 },
    elapsed_seconds: 30,
    children_started: 1,
    linked_turn_ids: [],
    completion_evidence: [],
    skill_snapshots: [],
  };
  const activeSubagent = {
    id: "queue-subagent",
    name: "Review queued context",
    task: "Check the queued context before the next turn.",
    status: "running",
    parent_session_id: "queue-session",
    parent_turn_id: "queue-turn-1",
    parent_backend: "provider",
    child_session_id: "queue-child-session",
    child_turn_id: "queue-child-turn",
    provider_profile_id: provider.id,
    model: "queue-test-model",
    step_count: 1,
    recent_steps: [],
    usage: { input_tokens: 200, output_tokens: 40, total_tokens: 240 },
    started_at: "2026-07-12T10:00:00Z",
    elapsed_seconds: 30,
    result: "",
  };
  await page.route("**/api/v1/chat/sessions/*/goal", route => route.fulfill({ json: activeGoal }));
  await page.route("**/api/v1/chat/sessions/*/subagents", route => route.fulfill({
    json: { session_id: "queue-session", subagents: [activeSubagent] },
  }));
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([provider]) });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && request.method() === "POST") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ provider_id: provider.id, healthy: true, models: ["queue-test-model"] }) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.includes("/chat/sessions/") && (path.endsWith("/messages") || path.endsWith("/pending-turn"))) {
      await route.fulfill({ status: 200, contentType: "application/json", body: path.endsWith("/pending-turn") ? "null" : "[]" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    let requestNumber = 0;
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const request = JSON.parse(String(init?.body ?? "{}")) as { messages?: Array<{ content?: string }> };
      requestNumber += 1;
      const current = requestNumber;
      const requests = (globalThis as typeof globalThis & { __queueChatRequests?: unknown[] }).__queueChatRequests ??= [];
      requests.push(request);
      const encoder = new TextEncoder();
      const answer = current === 1 ? "The first response is still running." : "The queued follow-up completed.";
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enqueue = (frame: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
          enqueue({ type: "started", provider_id: "provider-follow-up-queue", model: "queue-test-model", session_id: "queue-session", turn_id: `queue-turn-${current}` });
          enqueue({ type: "delta", provider_id: "provider-follow-up-queue", model: "queue-test-model", delta: answer });
          const finish = () => {
            enqueue({
              type: "done",
              provider_id: "provider-follow-up-queue",
              model: "queue-test-model",
              session_id: "queue-session",
              turn_id: `queue-turn-${current}`,
              message: { id: `queue-assistant-${current}`, role: "assistant", content: answer },
              usage: { input_tokens: 4, output_tokens: 8, total_tokens: 12 },
              finish_reason: "stop",
              citations: [],
            });
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          };
          if (current === 1) globalThis.setTimeout(finish, 6_000);
          else finish();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  const durable = await installCoreQueueFixture(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await expect(composer).toBeEnabled();
  await composer.fill("Start the first response.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByRole("button", { name: "Stop response" })).toBeVisible();

  const queueComposer = page.getByRole("textbox", {name: "Message the analyst assistant"});
  await expect(queueComposer).toBeVisible();
  await queueComposer.fill("First queued follow-up.");
  await queueComposer.press("Enter");
  await expect(queueComposer).toHaveValue("");
  await queueComposer.fill("Second queued follow-up.");
  await queueComposer.press("Enter");
  await expect(page.getByRole("region", { name: "Core follow-up queue" }).locator("li")).toHaveCount(2, { timeout: 10_000 });
  await expect(page.getByRole("region", { name: "Core follow-up queue" })).toContainText("First queued follow-up.");
  await expect(page.getByRole("region", { name: "Core follow-up queue" })).toContainText("Second queued follow-up.");
  const queue = page.getByRole("region", { name: "Core follow-up queue" });
  await openConversationGoal(page);
  const subagents = page.getByRole("status", {name: "Subagents"}).or(page.getByRole("region", {name: "Subagents", exact: true}));
  await expect(subagents).toBeVisible();
  expect(await queue.evaluate(element => element.parentElement?.classList.contains("chat-composer"))).toBe(true);
  const pauseQueue = queue.getByRole("button", { name: "Pause queue" });
  await expect(pauseQueue).toBeVisible();
  await expect(pauseQueue).toBeInViewport();
  await expect(queue.getByRole("button", { name: "Clear queue" })).toBeVisible();
  await expect(queue.getByRole("button", { name: "Edit queued message 1" })).toBeVisible();
  const queueGeometry = await queue.evaluate((element) => ({
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
    viewportWidth: window.innerWidth,
  }));
  expect(queueGeometry.scrollWidth).toBeLessThanOrEqual(queueGeometry.clientWidth + 1);
  expect(queueGeometry.clientWidth).toBeLessThanOrEqual(queueGeometry.viewportWidth + 1);
  const queueAccessibility = await new AxeBuilder({ page }).include(".queued-messages").analyze();
  expect(queueAccessibility.violations).toEqual([]);

  expect(durable.queue.items.map(item => item.request.messages[0].content)).toEqual(["First queued follow-up.", "Second queued follow-up."]);
  await expect(page.getByRole("button", {name: "Stop response"})).toHaveCount(0, {timeout: 15000});
  expect(await page.evaluate(() => (globalThis as typeof globalThis & {__queueChatRequests?: unknown[]}).__queueChatRequests?.length)).toBe(1);
  await expect(queue).toContainText("2 queued · sent in order after this response");

  durable.queue.items[0].status = "sending";
  durable.queue.items[0].turn_id = "accepted-follow-up-turn";
  durable.queue.revision += 1;
  await expect(queue.locator("li")).toHaveCount(1, {timeout: 10_000});
  await expect(queue).not.toContainText("First queued follow-up.");
  await expect(queue).toContainText("Second queued follow-up.");

  durable.queue.items[0].status = "needs_review";
  durable.queue.revision += 1;
  await expect(queue.locator("li")).toHaveCount(2, {timeout: 10_000});
  await expect(queue).toContainText("First queued follow-up.");
  await expect(queue).toContainText("needs attention");
  const summary = queue.locator("button[aria-expanded]");
  await expect(summary).toHaveAttribute("aria-expanded", "true");
  const openHeight = await queue.evaluate(element => element.getBoundingClientRect().height);
  if (testInfo.project.name.startsWith("mobile-")) await summary.tap();
  else await summary.click();
  await expect(summary).toHaveAttribute("aria-expanded", "false");
  const collapsedHeight = await queue.evaluate(element => element.getBoundingClientRect().height);
  expect(collapsedHeight).toBeLessThan(openHeight);
  expect(await summary.evaluate(element => element.getBoundingClientRect().height)).toBeGreaterThanOrEqual(testInfo.project.use.hasTouch ? MIN_TOUCH_TARGET : 32);
  await expect(summary).toContainText("needs attention");
  await expect(queue.getByRole("button", {name: "Retry as new message"})).toBeHidden();
  await summary.focus();
  await page.keyboard.press("Enter");
  await expect(summary).toHaveAttribute("aria-expanded", "true");
  await expect(queue.getByRole("button", {name: "Retry as new message"})).toBeVisible();
});

test("assistant live guidance steers an active Codex turn with advertised steering capabilities", async ({ page }, testInfo) => {
  test.skip(!["desktop", "narrow", "mobile-chromium-small", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent desktop and mobile assistant guidance projects.");
  const profile = {
    ...entity,
    id: "harness-stale-steering",
    name: "Codex harness",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "codex",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "gpt-5.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, skills: true },
    capabilities: { models: ["gpt-5.6"], steering: true, interruption: true, checked_at: entity.updated_at, authentication_state: "verified", harness_version: "0.149.0" },
  };
  let guidance = "";
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([profile]) });
      return;
    }
    if (path.endsWith("/harness-sessions/live-guidance-session/activity") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: "live-guidance-session",
        session_status: "running",
        busy: true,
        live: true,
        turn_id: "live-guidance-turn",
        turn_status: "running",
        turn_origin: "chat",
        started_at: entity.updated_at,
        last_activity_at: entity.updated_at,
        detail: "The Codex harness is processing this turn.",
      }) });
      return;
    }
    if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harness-turns/live-guidance-turn/steer") && request.method() === "POST") {
      guidance = (request.postDataJSON() as { text: string }).text;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...entity,
        id: "live-guidance-turn",
        status: "running",
        origin: "chat",
        harness_session_id: "live-guidance-session",
        chat_session_id: "live-guidance-chat",
        metadata: {},
      }) });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enqueue = (frame: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
          enqueue({ type: "started", harness_profile_id: "harness-stale-steering", harness_session_id: "live-guidance-session", harness_turn_id: "live-guidance-turn", session_id: "live-guidance-chat", model: "gpt-5.6" });
          enqueue({ type: "message_delta", harness_session_id: "live-guidance-session", harness_turn_id: "live-guidance-turn", model: "gpt-5.6", delta: "Working on the original request." });
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  await composer.fill("Start the long analysis.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Working on the original request.")).toBeVisible();
  await expect(composer).toHaveAttribute("placeholder", "Add guidance while the harness works…");
  await expect(page.getByRole("button", { name: "Add guidance" })).toHaveCount(0);
  await composer.fill("Prioritize the parser first.");
  await composer.press("Enter");
  await expect.poll(() => guidance).toBe("Prioritize the parser first.");
  await expect(page.getByRole("region", { name: "Queued follow-up messages" })).toHaveCount(0);
  await expect(page.getByText("Guidance sent to the active harness turn.")).toBeVisible();
});

test("assistant live guidance exposes interruption as stop and Core queue priority", async ({ page }, testInfo) => {
  test.skip(!["desktop", "narrow", "mobile-chromium-small", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent desktop and mobile Assistant lifecycle projects.");
  const profile = {
    ...entity,
    id: "harness-grok-send-now",
    name: "Grok harness",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "/usr/bin/grok",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "grok-4.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true },
    capabilities: { models: ["grok-4.6"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0.5", steering: false, interruption: true },
  };
  let stopped = false;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([profile]) });
      return;
    }
    if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harness-sessions/grok-send-now-session/activity")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: "grok-send-now-session",
        session_status: stopped ? "idle" : "running",
        busy: !stopped,
        live: !stopped,
        turn_id: stopped ? null : "grok-send-now-turn-1",
        turn_status: stopped ? null : "running",
        turn_origin: stopped ? null : "chat",
        started_at: stopped ? null : entity.updated_at,
        last_activity_at: entity.updated_at,
        detail: stopped ? "This harness session is ready for another turn." : "A harness turn is currently running.",
      }) });
      return;
    }
    if (path.endsWith("/harness-turns/grok-send-now-turn-1/stop") && request.method() === "POST") {
      stopped = true;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...entity,
        id: "grok-send-now-turn-1",
        status: "cancelled",
        origin: "chat",
        harness_session_id: "grok-send-now-session",
        chat_session_id: "grok-send-now-chat",
        metadata: {},
      }) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "grok-send-now-chat",
        engagement_id: "scratch-project",
        title: "Grok send-now conversation",
        backend: "harness",
        harness_profile_id: profile.id,
        harness_session_id: "grok-send-now-session",
        model: "grok-4.6",
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith("/chat/sessions/grok-send-now-chat/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/chat/sessions/grok-send-now-chat/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    let requestNumber = 0;
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const request = JSON.parse(String(init?.body ?? "{}")) as { messages?: Array<{ content?: string }> };
      requestNumber += 1;
      const current = requestNumber;
      const requests = (globalThis as typeof globalThis & { __grokSendNowRequests?: unknown[] }).__grokSendNowRequests ??= [];
      requests.push(request);
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enqueue = (frame: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
          enqueue({ type: "started", harness_profile_id: "harness-grok-send-now", harness_session_id: "grok-send-now-session", harness_turn_id: `grok-send-now-turn-${current}`, session_id: "grok-send-now-chat", model: "grok-4.6" });
          enqueue({ type: "message_delta", harness_session_id: "grok-send-now-session", harness_turn_id: `grok-send-now-turn-${current}`, model: "grok-4.6", delta: current === 1 ? "Working on the original request." : "The urgent direction completed." });
          if (current === 1) return;
          enqueue({ type: "done", session_id: "grok-send-now-chat", harness_profile_id: "harness-grok-send-now", harness_session_id: "grok-send-now-session", harness_turn_id: "grok-send-now-turn-2", model: "grok-4.6", message: { id: "grok-send-now-assistant", role: "assistant", content: "The urgent direction completed." }, usage: { input_tokens: 4, output_tokens: 8, total_tokens: 12 }, finish_reason: "stop", citations: [] });
          controller.enqueue(encoder.encode("data: [DONE]\n\n"));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  const durable = await installCoreQueueFixture(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Start the long Grok task.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Working on the original request.")).toBeVisible();

  const activeComposer = page.getByPlaceholder(/^Queue a follow-up, or (⌘↵|Ctrl\+↵) to send it now…$/);
  await activeComposer.fill("Keep this ordinary follow-up queued.");
  await activeComposer.press("Enter");
  await expect(page.getByRole("region", {name: "Core follow-up queue"})).toContainText("Keep this ordinary follow-up queued.");
  await expect(activeComposer).toHaveValue("");
  await activeComposer.fill("Handle the urgent direction instead.");
  await expect(page.getByRole("button", { name: "Queue follow-up message" })).toBeVisible();
  await page.getByRole("button", { name: "Send now" }).click();

  await expect.poll(() => stopped).toBe(true);
  // One Core write puts the message first and keeps the queue moving; no pause/resume dance.
  expect(durable.actions).toEqual(["enqueue", "enqueue", "interrupt"]);
  expect(durable.queue.items.map(item => item.request.messages[0].content)).toEqual(["Handle the urgent direction instead.", "Keep this ordinary follow-up queued."]);
  expect(durable.queue.paused).toBe(false);
  expect(await page.evaluate(() => (globalThis as typeof globalThis & {__grokSendNowRequests?: unknown[]}).__grokSendNowRequests?.length)).toBe(1);
  const composerGeometry = await page.locator(".chat-composer").evaluate((element) => ({ scrollWidth: element.scrollWidth, clientWidth: element.clientWidth }));
  expect(composerGeometry.scrollWidth).toBeLessThanOrEqual(composerGeometry.clientWidth + 1);
  const accessibility = await new AxeBuilder({ page }).include(".chat-composer").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("assistant live guidance releases stale busy UI when Core reports a terminal Grok turn", async ({ page }, testInfo) => {
  test.skip(!["desktop", "narrow", "mobile-chromium-small", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent desktop and mobile Assistant lifecycle projects.");
  const profile = {
    ...entity,
    id: "harness-grok-terminal-recovery",
    name: "Grok harness",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "/usr/bin/grok",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "grok-4.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true },
    capabilities: { models: ["grok-4.6"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0.5", steering: false, interruption: true },
  };
  let activityReads = 0;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat/sessions/grok-terminal-chat/state")) {
      const terminal = activityReads > 1;
      await route.fulfill({json: {
        schema: "nebula.session-state/v1", session_id: "grok-terminal-chat", revision: terminal ? 2 : 1,
        turn_id: "grok-terminal-turn", harness_turn_id: "grok-terminal-turn", execution: terminal ? "interrupted" : "running",
        busy: !terminal, detail: terminal ? "The harness turn was interrupted." : "A harness turn is currently running.",
        connection: "connected", actions: terminal ? [] : ["stop"], pending: [], decisions: [],
      }});
      return;
    }
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([profile]) });
      return;
    }
    if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harness-sessions/grok-terminal-session/activity")) {
      activityReads += 1;
      const terminal = activityReads > 1;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: "grok-terminal-session",
        session_status: terminal ? "interrupted" : "running",
        busy: !terminal,
        live: !terminal,
        turn_id: "grok-terminal-turn",
        turn_status: terminal ? "interrupted" : "running",
        turn_origin: "chat",
        started_at: entity.updated_at,
        last_activity_at: entity.updated_at,
        detail: terminal ? "The harness turn was interrupted." : "A harness turn is currently running.",
      }) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enqueue = (frame: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
          enqueue({ type: "started", harness_profile_id: "harness-grok-terminal-recovery", harness_session_id: "grok-terminal-session", harness_turn_id: "grok-terminal-turn", session_id: "grok-terminal-chat", model: "grok-4.6" });
          enqueue({ type: "message_delta", harness_session_id: "grok-terminal-session", harness_turn_id: "grok-terminal-turn", model: "grok-4.6", delta: "Working before the connection failed." });
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Start work that will be interrupted.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Harness is working")).toBeVisible();

  await expect(page.getByText("Harness is working")).toHaveCount(0, { timeout: 6_000 });
  await expect(page.getByRole("button", { name: "Stop response" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Send message" })).toBeVisible();
  await expect(page.locator(".chat-composer textarea").first()).toBeEditable();
});

test("an idle resumed harness keeps routine telemetry quiet", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Harness status placement needs one desktop interaction run.");
  const harnessSessionId = "c9745e80-1111-4222-8333-444455556666";
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat/sessions/chat-ready/state")) {
      await route.fulfill({json: followState("chat-ready", 1, null, "idle", false)});
      return;
    }
    if (path.endsWith("/harnesses")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "harness-ready",
        name: "Codex harness",
        kind: "codex_app_server",
        connection_mode: "spawn",
        transport: "stdio",
        executable: "codex",
        endpoint: null,
        auth_mode: "existing_session",
        secret_ref: null,
        default_model: "gpt-5-codex",
        enabled: true,
        privacy: { local_only: true, permits_sensitive_data: true },
        native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
        capabilities: { models: ["gpt-5-codex"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0" },
      }]) });
      return;
    }
    if (path.endsWith(`/harness-sessions/${harnessSessionId}/activity`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: harnessSessionId,
        session_status: "idle",
        busy: false,
        live: true,
        turn_id: null,
        turn_status: null,
        turn_origin: null,
        started_at: null,
        last_activity_at: entity.updated_at,
        detail: "This harness session is ready for another turn.",
      }) });
      return;
    }
    if (path.endsWith("/harness-sessions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: harnessSessionId,
        engagement_id: "scratch-project",
        harness_profile_id: "harness-ready",
        model: "gpt-5-codex",
        status: "idle",
        mcp_server_ids: [],
        last_activity_at: entity.updated_at,
      }]) });
      return;
    }
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "chat-ready",
        engagement_id: "scratch-project",
        title: "Ready harness conversation",
        backend: "harness",
        harness_profile_id: "harness-ready",
        harness_session_id: harnessSessionId,
        model: "gpt-5-codex",
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-ready/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-ready/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "Show conversations" }).click();
  await page.locator(".session-select").filter({ hasText: "Ready harness conversation" }).click();
  await expect(page.locator(".chat-composer footer")).toContainText("Codex harness");
  await expect(page.locator(".chat-composer footer")).toContainText("gpt-5-codex");
  await expect(page.locator(".chat-composer footer")).not.toContainText("0 MCP");
  await expect(page.locator(".harness-status-rail")).toHaveCount(0);
  await expect(page.locator(".chat-harness-progress")).toHaveCount(0);
  await openSessionDetails(page);
  await expect(page.locator(".session-inspector").getByRole("heading", {name: "Working context"})).toBeVisible();

  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBeNull();
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  await expect(page.locator(".session-new-chat.active")).toContainText("New chat");
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await expect(page.getByRole("combobox", { name: "Chat runtime" })).toBeEnabled();
});

/**
 * Count, from the production bundle, how often the conversation page and its
 * transcript rows re-render. React reports every commit to a DevTools hook;
 * an element re-rendered when it received a new props object. The chat
 * composer form is rendered by the page itself, so it counts page renders.
 */
async function installRenderCounter(page: Page) {
  await page.addInitScript(() => {
    type Fiber = { type: unknown; stateNode: unknown; memoizedProps: unknown; child: Fiber | null; sibling: Fiber | null };
    const counts = { commits: 0, pageRenders: 0, rowRenders: 0, rows: {} as Record<string, number> };
    const seen = new WeakMap<object, unknown>();
    (window as unknown as { __nebulaRenderCounts: typeof counts }).__nebulaRenderCounts = counts;
    const visit = (root: Fiber | null) => {
      const pending = [root];
      while (pending.length) {
        const node = pending.pop();
        if (!node) continue;
        const element = node.stateNode;
        const row = node.type === "article" && element instanceof HTMLElement && element.classList.contains("chat-message");
        const page = node.type === "form" && element instanceof HTMLElement && element.classList.contains("chat-composer");
        if (row || page) {
          if (seen.has(element as object) && seen.get(element as object) !== node.memoizedProps) {
            counts[row ? "rowRenders" : "pageRenders"] += 1;
            if (row) counts.rows[(element as HTMLElement).id] = (counts.rows[(element as HTMLElement).id] ?? 0) + 1;
          }
          seen.set(element as object, node.memoizedProps);
        }
        pending.push(node.sibling, node.child);
      }
    };
    const renderers = new Map<number, unknown>();
    (window as unknown as { __REACT_DEVTOOLS_GLOBAL_HOOK__: unknown }).__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
      isDisabled: false,
      supportsFiber: true,
      renderers,
      inject(renderer: unknown) { renderers.set(renderers.size + 1, renderer); return renderers.size; },
      checkDCE() {},
      onScheduleFiberRoot() {},
      onCommitFiberUnmount() {},
      onPostCommitFiberRoot() {},
      onCommitFiberRoot(_id: number, root: { current: Fiber }) { counts.commits += 1; visit(root.current); },
    };
  });
}

async function readRenderCounts(page: Page) {
  return page.evaluate(() => {
    const counts = (window as unknown as { __nebulaRenderCounts: { commits: number; pageRenders: number; rowRenders: number; rows: Record<string, number> } }).__nebulaRenderCounts;
    return { ...counts, rows: { ...counts.rows } };
  });
}

/** Emulate the browser backgrounding or restoring this tab. */
async function setPageHidden(page: Page, hidden: boolean) {
  await page.evaluate((value) => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value ? "hidden" : "visible" });
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

test("assistant upgrade idle conversation pauses its polls in a hidden tab and keeps its transcript rows still", async ({ page, browserName }, testInfo) => {
  test.setTimeout(120_000);
  const sessionId = "idle-polling-chat";
  const provider = {
    ...entity, id: "idle-provider", name: "Idle provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["idle-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "idle-model" },
  };
  const state = {
    schema: "nebula.session-state/v1", session_id: sessionId, revision: 3, turn_id: "idle-turn", harness_turn_id: null,
    execution: "complete", busy: false, detail: "Response complete.", connection: "unknown", connection_scope: "harness_transport",
    actions: ["check_status"], pending: [], decisions: [],
  };
  const polled = /\/chat\/sessions\/[^/]+\/(state|queue|catch-up|goal|subagents|pending-turn)$|\/structured-results$|\/chat\/session-activity$|\/container-terminal\/public-ip$|\/health$|\/terminal\/commands\/(status)$/;
  const requests: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    const match = path.match(polled);
    if (match) requests.push(match[2] ? "terminal-audit" : match[1] ?? path.split("/").pop()!);
  });
  await installRenderCounter(page);
  await page.clock.install();
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    // Core answers 304 when the page already holds the current validator.
    // Playwright cannot fulfill a 304 in WebKit, so there the unchanged
    // answer repeats its body; the page must keep its state either way.
    const conditional = async (body: unknown) => {
      const etag = `"${path.length}-${JSON.stringify(body).length}"`;
      if (request.headers()["if-none-match"] === etag && browserName !== "webkit") await route.fulfill({ status: 304, headers: { ETag: etag } });
      else await route.fulfill({ status: 200, headers: { ETag: etag }, contentType: "application/json", body: JSON.stringify(body) });
    };
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["idle-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      return route.fulfill({ json: [{
        ...entity, id: sessionId, engagement_id: "scratch-project", title: "Idle finished conversation",
        backend: "provider", provider_profile_id: provider.id, model: "idle-model", metadata: {},
      }] });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      return route.fulfill({ json: Array.from({ length: 12 }, (_, index) => ({
        ...entity, id: `idle-message-${index}`, engagement_id: "scratch-project", session_id: sessionId, sequence: index + 1,
        role: index % 2 ? "assistant" : "user", content: `Saved message ${index} with enough prose to wrap across the transcript.`,
        citations: [], metadata: {},
      })) });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) return route.fulfill({ json: null });
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) return conditional(state);
    if (path.endsWith(`/chat/sessions/${sessionId}/queue`)) return conditional({ revision: 0, paused: false, items: [] });
    if (path.endsWith("/structured-results")) return conditional([]);
    if (path.endsWith("/chat/session-activity")) return conditional([{ session_id: sessionId, state: "idle", turn_id: null }]);
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await expect(page.getByText("Saved message 11 with enough prose", { exact: false })).toBeVisible();
  await expect.poll(() => page.locator("article.chat-message").count()).toBeGreaterThan(0);
  expect(await page.locator("article.chat-message").count()).toBeLessThan(12);
  // Let the first reads settle before measuring an idle minute.
  const idleFor = async (seconds: number) => {
    for (let second = 0; second < seconds; second += 1) {
      await page.clock.runFor(1_000);
      await page.waitForTimeout(20);
    }
  };
  await idleFor(5);
  const counts = () => readRenderCounts(page);

  requests.length = 0;
  const before = await counts();
  await idleFor(60);
  const visible = [...requests];
  const afterVisible = await counts();

  requests.length = 0;
  await setPageHidden(page, true);
  await idleFor(60);
  const hidden = [...requests];

  requests.length = 0;
  await setPageHidden(page, false);
  await idleFor(1);
  const returned = [...requests];

  const tally = (items: string[]) => items.reduce<Record<string, number>>((all, item) => ({ ...all, [item]: (all[item] ?? 0) + 1 }), {});
  const report = {
    visiblePerMinute: tally(visible), hiddenPerMinute: tally(hidden), onReturn: tally(returned),
    pageRendersPerIdleMinute: afterVisible.pageRenders - before.pageRenders,
    rowRendersPerIdleMinute: afterVisible.rowRenders - before.rowRenders,
  };
  await testInfo.attach("idle-polling.json", { body: JSON.stringify(report, null, 2), contentType: "application/json" });
  console.log("idle polling", JSON.stringify(report));

  // An idle, finished conversation renders nothing while its polls return unchanged answers.
  expect(report.pageRendersPerIdleMinute).toBe(0);
  expect(report.rowRendersPerIdleMinute).toBe(0);
  // Idle polls back off: at most one state read every 6 s, one queue read every 10 s.
  expect(report.visiblePerMinute.state ?? 0).toBeLessThanOrEqual(11);
  expect(report.visiblePerMinute.queue ?? 0).toBeLessThanOrEqual(7);
  expect(report.visiblePerMinute["structured-results"] ?? 0).toBeLessThanOrEqual(5);
  // The terminal stays mounted behind the chat for its shells, but its audit
  // health is read only while it is shown.
  expect(report.visiblePerMinute["terminal-audit"] ?? 0).toBe(0);
  // A hidden tab asks for nothing, and reads everything again as soon as it is visible.
  expect(hidden).toEqual([]);
  expect(report.onReturn.state).toBeGreaterThanOrEqual(1);
  expect(report.onReturn.queue).toBeGreaterThanOrEqual(1);
  await expect(page.getByText("Saved message 11 with enough prose", { exact: false })).toBeVisible();
  await expect(page.getByText("Response status could not sync")).toHaveCount(0);
});

test("assistant upgrade streaming turn re-renders only its own transcript row", async ({ page }, testInfo) => {
  const sessionId = "streaming-render-chat";
  const provider = {
    ...entity, id: "stream-provider", name: "Stream provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["stream-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "stream-model" },
  };
  await installRenderCounter(page);
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["stream-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      return route.fulfill({ json: [{
        ...entity, id: sessionId, engagement_id: "scratch-project", title: "Streaming conversation",
        backend: "provider", provider_profile_id: provider.id, model: "stream-model", metadata: {},
      }] });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      return route.fulfill({ json: Array.from({ length: 12 }, (_, index) => ({
        ...entity, id: `saved-message-${index}`, engagement_id: "scratch-project", session_id: sessionId, sequence: index + 1,
        role: index % 2 ? "assistant" : "user", content: `Saved message ${index} in a long conversation.`, citations: [], metadata: {},
      })) });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) return route.fulfill({ json: null });
    await route.fallback();
  });
  await page.addInitScript((session) => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const frame = (event: unknown) => encoder.encode(`data: ${JSON.stringify(event)}\n\n`);
      const base = { provider_id: "stream-provider", model: "stream-model" };
      const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
          controller.enqueue(frame({ type: "started", ...base, session_id: session, turn_id: "stream-turn" }));
          // One chunk per animation frame, as a real provider stream arrives.
          for (let index = 0; index < 40; index += 1) {
            await new Promise((resolve) => setTimeout(resolve, 25));
            controller.enqueue(frame({ type: "delta", ...base, delta: `word${index} ` }));
          }
          controller.enqueue(frame({ type: "done", ...base, turn_id: "stream-turn", session_id: session, message: { role: "assistant", content: Array.from({ length: 40 }, (_, index) => `word${index} `).join("") }, usage: { input_tokens: 3, output_tokens: 40, total_tokens: 43 }, finish_reason: "stop", citations: [] }));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  }, sessionId);

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await expect.poll(() => page.locator("article.chat-message").count()).toBeGreaterThan(0);
  expect(await page.locator("article.chat-message").count()).toBeLessThan(12);
  await page.waitForTimeout(500);
  const before = await readRenderCounts(page);
  await page.getByRole("textbox", { name: "Message the analyst assistant" }).fill("Stream a long answer.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(page.locator(".chat-message.assistant").last()).toContainText("word39");
  await page.waitForTimeout(500);
  const after = await readRenderCounts(page);
  const savedRows = Array.from({ length: 12 }, (_, index) => `chat-message-saved-message-${index}`);
  const perSavedRow = savedRows.map((id) => (after.rows[id] ?? 0) - (before.rows[id] ?? 0));
  const report = {
    pageRenders: after.pageRenders - before.pageRenders,
    rowRenders: after.rowRenders - before.rowRenders,
    maxRendersOfAnEarlierRow: Math.max(...perSavedRow),
  };
  await testInfo.attach("streaming-renders.json", { body: JSON.stringify(report, null, 2), contentType: "application/json" });
  console.log("streaming renders", JSON.stringify(report));
  // Forty streamed chunks leave earlier messages alone: they re-render only
  // when the response starts and ends (Send and edit controls change then).
  expect(report.maxRendersOfAnEarlierRow).toBeLessThanOrEqual(3);
});

test("assistant upgrade shows Core's live queue position until the turn is admitted", async ({ page }) => {
  const sessionId = "queue-position-chat";
  const provider = {
    ...entity, id: "queue-provider", name: "Queue provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["queue-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "queue-model" },
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["queue-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      return route.fulfill({ json: [{
        ...entity, id: sessionId, engagement_id: "scratch-project", title: "Busy Core",
        backend: "provider", provider_profile_id: provider.id, model: "queue-model", metadata: {},
      }] });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      return route.fulfill({ json: [{
        ...entity, id: "earlier-question", engagement_id: "scratch-project", session_id: sessionId, sequence: 1,
        role: "user", content: "Earlier question.", citations: [], metadata: {},
      }] });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) return route.fulfill({ json: null });
    await route.fallback();
  });
  // Core queues every turn. The first is admitted at once, as with a free
  // slot; Core holds the second, and the test releases each of its frames.
  await page.addInitScript((session) => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    const steps: Array<() => void> = [];
    const shown: string[] = [];
    const scope = globalThis as unknown as { releaseQueueFrame: () => void; waitingTexts: string[] };
    scope.releaseQueueFrame = () => steps.shift()?.();
    scope.waitingTexts = shown;
    new MutationObserver(() => {
      // A live turn says what it waits for in its work block header (or the bare dots line).
      for (const row of document.querySelectorAll(".chat-thinking, .work-block .work-now")) {
        const text = row.textContent?.trim() ?? "";
        if (text && shown.at(-1) !== text) shown.push(text);
      }
    }).observe(document, { subtree: true, childList: true, characterData: true });
    let turns = 0;
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      let sequence = 0;
      const turnId = `queued-turn-${++turns}`;
      const frame = (event: Record<string, unknown>) => encoder.encode(`data: ${JSON.stringify({ ...event, sequence: ++sequence, epoch: "runtime-a" })}\n\n`);
      const released = () => new Promise<void>((resolve) => steps.push(resolve));
      const queued = (position: number) => frame({ type: "queued", turn_id: turnId, queued_at: new Date().toISOString(), queue_position: position, capacity_lane: "direct", detail: "Waiting for Core capacity" });
      const base = { provider_id: "queue-provider", model: "queue-model", turn_id: turnId };
      if (turns === 1) {
        const immediate = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(queued(1));
            await new Promise((resolve) => setTimeout(resolve, 60));
            controller.enqueue(frame({ type: "admitted", turn_id: turnId, admitted_at: new Date().toISOString(), capacity_lane: "direct" }));
            controller.enqueue(frame({ type: "started", ...base, session_id: session }));
            await new Promise((resolve) => setTimeout(resolve, 60));
            controller.enqueue(frame({ type: "delta", ...base, delta: "Answered at once." }));
            controller.enqueue(frame({ type: "done", ...base, session_id: session, backend: "provider", message: { role: "assistant", content: "Answered at once." }, usage: { input_tokens: 3, output_tokens: 3, total_tokens: 6 }, finish_reason: "stop", citations: [] }));
            controller.close();
          },
        });
        return new Response(immediate, { status: 200, headers: { "content-type": "text/event-stream" } });
      }
      const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
          controller.enqueue(queued(3));
          await released();
          controller.enqueue(queued(2));
          await released();
          controller.enqueue(queued(1));
          await released();
          controller.enqueue(frame({ type: "admitted", turn_id: turnId, admitted_at: new Date().toISOString(), capacity_lane: "direct" }));
          controller.enqueue(frame({ type: "started", ...base, session_id: session }));
          await released();
          controller.enqueue(frame({ type: "delta", ...base, delta: "Answered once Core had capacity." }));
          controller.enqueue(frame({ type: "done", ...base, session_id: session, backend: "provider", message: { role: "assistant", content: "Answered once Core had capacity." }, usage: { input_tokens: 3, output_tokens: 5, total_tokens: 8 }, finish_reason: "stop", citations: [] }));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  }, sessionId);

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await expect(page.getByText("Earlier question.", { exact: true })).toBeVisible();
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  const waitingTexts = () => page.evaluate(() => [...(globalThis as unknown as { waitingTexts: string[] }).waitingTexts]);
  // A turn Core admits at once never flashes a queue position.
  await composer.fill("Answer this now.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(page.locator(".chat-message.assistant").last()).toContainText("Answered at once.");
  await expect(page.getByRole("button", { name: "Stop response", exact: true })).toHaveCount(0);
  const immediateTexts = await waitingTexts();
  expect(immediateTexts.filter((text) => text.includes("Core capacity")), JSON.stringify(immediateTexts)).toEqual([]);

  await composer.fill("Run this when Core is free.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  const reply = page.locator(".chat-message.assistant").last();
  const status = reply.locator(".work-block .work-now");
  await expect(reply.getByRole("region", { name: "Work summary" }).locator(".work-header")).toContainText("Running");
  const release = () => page.evaluate(() => (globalThis as unknown as { releaseQueueFrame: () => void }).releaseQueueFrame());
  // Each position Core reports replaces the last one in place.
  await expect(status).toHaveText("Waiting for Core capacity · position 3");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".chat-thread").analyze()).violations).toEqual([]);
  await release();
  await expect(status).toHaveText("Waiting for Core capacity · position 2");
  await release();
  await expect(status).toHaveText("Waiting for Core capacity · position 1");
  // Admission ends the wait: the turn now waits on the provider.
  await release();
  await expect(status).toHaveText("Waiting for provider");
  await expect(page.getByRole("button", { name: "Stop response", exact: true })).toBeVisible();
  await release();
  await expect(reply).toContainText("Answered once Core had capacity.");
  await expect(page.getByText(/Waiting for Core capacity/)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Stop response", exact: true })).toHaveCount(0);
});

test("assistant upgrade keeps a short operator message's actions on top and clickable", async ({ page }, testInfo) => {
  const sessionId = "short-operator-chat";
  const forked: unknown[] = [];
  const provider = {
    ...entity, id: "actions-provider", name: "Actions provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["actions-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "actions-model" },
  };
  const session = (id: string, title: string, parent?: string) => ({
    ...entity, id, engagement_id: "scratch-project", title, backend: "provider", provider_profile_id: provider.id, model: "actions-model", metadata: {},
    ...(parent ? { parent_session_id: parent, forked_from_message_id: "hello-message" } : {}),
  });
  const hello = { ...entity, id: "hello-message", engagement_id: "scratch-project", session_id: sessionId, sequence: 1, role: "user", content: "Hello", citations: [], metadata: {} };
  const answer = {
    ...entity, id: "hello-answer", engagement_id: "scratch-project", session_id: sessionId, sequence: 2, role: "assistant",
    content: "Real Core retained the exact research context. The reply is long enough to sit directly below the operator's short greeting.", citations: [], metadata: {},
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["actions-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: [session(sessionId, "Short greeting"), ...(forked.length ? [session("forked-chat", "Forked greeting", sessionId)] : [])] });
    if (path.endsWith(`/chat/sessions/${sessionId}/fork`) && request.method() === "POST") {
      forked.push(request.postDataJSON());
      return route.fulfill({ json: session("forked-chat", "Forked greeting", sessionId) });
    }
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) return route.fulfill({ json: [hello, answer] });
    if (path.endsWith("/chat/sessions/forked-chat/messages")) return route.fulfill({ json: [{ ...hello, id: "forked-hello", session_id: "forked-chat" }] });
    if (path.endsWith("/pending-turn")) return route.fulfill({ json: null });
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  const operator = page.locator(".chat-message.operator");
  await expect(operator).toContainText("Hello");
  await expect(page.locator(".chat-message.assistant")).toContainText("exact research context");
  // Rows the transcript has measured get content-visibility containment. Which
  // rows are measured depends on when they mounted, so contain both here.
  await page.locator(".chat-message").evaluateAll((rows) => rows.forEach((row) => row.classList.add("render-contained")));
  // Operator text renders through the transcript's Markdown surface (#597).
  await operator.locator(".chat-message-body > .assistant-markdown").getByText("Hello", { exact: true }).hover();
  const actions = operator.locator(".chat-message-actions > button");
  await expect(actions).toHaveCount(5);
  await expect(operator.locator(".chat-message-actions")).toHaveCSS("opacity", "1");
  // Every action is the element under its own center: nothing clips or covers it.
  const reach = await actions.evaluateAll((buttons) => buttons.map((button) => {
    const box = button.getBoundingClientRect();
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return { label: button.getAttribute("aria-label"), top: Math.round(box.top), reachable: Boolean(hit && button.contains(hit)), hit: hit ? `${hit.tagName.toLowerCase()}.${[...hit.classList].join(".")}` : "none" };
  }));
  expect(reach.filter((item) => !item.reachable), JSON.stringify(reach)).toEqual([]);
  if (!testInfo.project.name.startsWith("mobile-")) {
    // With a fine pointer they float as one row below the bubble.
    expect(new Set(reach.map((item) => item.top)).size, JSON.stringify(reach)).toBe(1);
  }
  await operator.getByRole("button", { name: "Fork conversation here", exact: true }).click();
  await expect.poll(() => forked).toEqual([expect.objectContaining({ through_message_id: "hello-message" })]);
  await expect(page.getByRole("button", { name: "Open parent" })).toBeVisible();
});

reloadTest("assistant upgrade Back keeps a late side-chat completion closed", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) > 760, "Back is the phone-width side-chat control.");
  const provider = {...entity, id: "late-side-provider", name: "Side chat provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true, secret_ref: null, model_allowlist: ["side-model"], capabilities: {streaming: true}, privacy: {local_only: true, permits_sensitive_data: true}, metadata: {default_model: "side-model"}};
  const parent = {...entity, id: "late-side-parent", engagement_id: "scratch-project", title: "Main research", backend: "provider", provider_profile_id: provider.id, model: "side-model", metadata: {}};
  const side = {...parent, id: "late-side-child", title: "Side research", parent_session_id: parent.id, metadata: {side_chat: true}};
  let completionAccepted = false;
  let completionReadWaiting = false;
  let releaseCompletion!: () => void;
  const completionGate = new Promise<void>(resolve => { releaseCompletion = resolve; });
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({json: [provider]});
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({json: {provider_id: provider.id, healthy: true, models: ["side-model"]}});
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [parent]});
    if (path.endsWith(`/chat-sessions/${parent.id}`)) return route.fulfill({json: parent});
    if (path.endsWith(`/chat-sessions/${side.id}`) && request.method() === "GET") {
      if (completionAccepted) { completionReadWaiting = true; await completionGate; }
      return route.fulfill({json: side});
    }
    if (path.endsWith(`/chat/sessions/${parent.id}/side-chats`)) return route.fulfill({json: [side]});
    if (path.endsWith(`/chat/sessions/${parent.id}/messages`)) return route.fulfill({json: [{...entity, id: "late-parent-answer", engagement_id: "scratch-project", session_id: parent.id, sequence: 1, role: "assistant", content: "Parent context stays selected.", citations: [], metadata: {}}]});
    if (path.endsWith(`/chat/sessions/${side.id}/messages`)) return route.fulfill({json: []});
    if (path.endsWith("/pending-turn")) return route.fulfill({json: null});
    if (path.endsWith("/chat/completions")) {
      completionAccepted = true;
      const frames = [
        {type: "started", session_id: side.id, turn_id: "late-side-turn", provider_id: provider.id, model: "side-model"},
        {type: "delta", session_id: side.id, delta: "Side answer is complete.", provider_id: provider.id, model: "side-model"},
        {type: "done", session_id: side.id, turn_id: "late-side-turn", provider_id: provider.id, model: "side-model", message: {id: "late-side-answer", role: "assistant", content: "Side answer is complete."}, usage: {input_tokens: 2, output_tokens: 3, total_tokens: 5}, finish_reason: "stop", citations: []},
      ];
      return route.fulfill({contentType: "text/event-stream", body: frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join("") + "data: [DONE]\n\n"});
    }
    return route.fallback();
  });
  try {
    await openWorkspace(page, `/?view=chat&session=${parent.id}&sideChat=${side.id}`, "Workbench");
    const pane = page.locator(".side-chat-pane");
    await expect(pane).toBeVisible();
    await pane.getByRole("textbox", {name: "Message the analyst assistant"}).fill("Finish this side turn.");
    await pane.getByRole("button", {name: "Send message", exact: true}).click();
    await expect.poll(() => completionReadWaiting).toBe(true);
    await pane.getByRole("button", {name: "Back to main chat"}).click();
    await expect.poll(() => new URL(page.url()).searchParams.get("sideChat")).toBe("none");
    await expect(pane).toHaveCount(0);
    const response = page.waitForResponse(reply => new URL(reply.url()).pathname.endsWith(`/chat-sessions/${side.id}`));
    releaseCompletion();
    await (await response).finished();
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    expect(new URL(page.url()).searchParams.get("sideChat")).toBe("none");
    expect(new URL(page.url()).searchParams.get("session")).toBe(parent.id);
    await expect(pane).toHaveCount(0);
    await expect(page.getByText("Parent context stays selected.", {exact: true})).toBeVisible();
    await page.getByRole("button", {name: "Conversation actions", exact: true}).click({trial: true});
  } finally {
    releaseCompletion();
  }
});

reloadTest("assistant upgrade side chat toolbar inherits saved history and restores an adjustable parallel conversation", async ({ page }, testInfo) => {
  await installTruthfulCore(page);
  const provider = {
    ...entity, id: "side-chat-provider", name: "Side chat provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["side-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "side-model" },
  };
  const parent = { ...entity, id: "side-parent", engagement_id: "scratch-project", title: "Main research", backend: "provider", provider_profile_id: provider.id, model: "side-model", metadata: {} };
  const other = { ...parent, id: "side-other", title: "Other research" };
  const side = { ...parent, id: "side-child", title: "Side chat · Main research", parent_session_id: parent.id, forked_from_message_id: "parent-answer", metadata: { side_chat: true } };
  const question = { ...entity, id: "parent-question", engagement_id: "scratch-project", session_id: parent.id, sequence: 1, role: "user", content: "What did we find?", citations: [], metadata: {} };
  const answer = { ...question, id: "parent-answer", sequence: 2, role: "assistant", content: "The release needs a rollback plan." };
  let forkPayload: Record<string, unknown> | undefined;
  let forkAttempts = 0;
  let discardAttempts = 0;
  let sideCreated = false;
  let sideDiscarded = false;
  let parentMessageLoads = 0;
  await page.context().route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["side-model"] } });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: [parent, other] });
    if (path.endsWith(`/chat-sessions/${side.id}`) && request.method() === "GET") return route.fulfill({ json: side });
    if (path.endsWith(`/chat/sessions/${parent.id}/side-chats`) && request.method() === "GET") return route.fulfill({ json: sideCreated && !sideDiscarded ? [side] : [] });
    if (path.endsWith(`/chat/sessions/${other.id}/side-chats`) && request.method() === "GET") return route.fulfill({ json: [] });
    if (path.endsWith(`/chat/temporary-sessions/${side.id}`) && request.method() === "DELETE") {
      discardAttempts += 1;
      if (discardAttempts === 1) return route.fulfill({ status: 503, json: { detail: "Could not discard side chat" } });
      sideDiscarded = true;
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith(`/chat/temporary-sessions/${side.id}/keepalive`) && request.method() === "POST") return route.fulfill({ status: 204 });
    if (path.endsWith(`/chat/sessions/${parent.id}/fork`) && request.method() === "POST") {
      forkAttempts += 1;
      if (forkAttempts === 1) return route.fulfill({ status: 503, json: { detail: "Side chat temporarily unavailable" } });
      forkPayload = request.postDataJSON();
      sideCreated = true;
      return route.fulfill({ status: 201, json: side });
    }
    if (path.endsWith(`/chat/sessions/${parent.id}/messages`)) { parentMessageLoads += 1; return route.fulfill({ json: [question, answer] }); }
    if (path.endsWith(`/chat/sessions/${other.id}/messages`)) return route.fulfill({ json: [] });
    if (path.endsWith(`/chat/sessions/${side.id}/messages`)) return route.fulfill({ json: [
      { ...question, id: "side-question", session_id: side.id, source_message_id: question.id },
      { ...answer, id: "side-answer", session_id: side.id, source_message_id: answer.id },
    ] });
    if (path.endsWith("/pending-turn")) return route.fulfill({ json: null });
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${parent.id}`, "Workbench");
  await expect.poll(() => parentMessageLoads).toBeGreaterThan(0);
  const toolbarOrder = async (selector: string) => page.locator(`${selector} .chat-composer-toolbar`).evaluate(toolbar =>
    Array.from(toolbar.querySelectorAll<HTMLButtonElement>(".chat-composer-tools > button, .chat-composer-turn-actions > button"))
      .map(button => button.getAttribute("aria-label") ?? "")
      .filter(label => label.startsWith("Open context details") || ["Results", "Project Snapshot", "Attach image or file", "Send message"].includes(label))
      .map(label => label.startsWith("Open context details") ? "Open context details" : label));
  const expectedToolbarOrder = ["Open context details", "Results", "Project Snapshot", "Attach image or file", "Send message"];
  await expect.poll(() => toolbarOrder(".session-workspace > .chat-studio > .chat-panel")).toEqual(expectedToolbarOrder);
  const parentLoadsBeforeFork = parentMessageLoads;
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  if (mobile) {
    await page.getByRole("button", { name: "Conversation actions" }).click();
    await page.getByRole("menuitem", { name: /Open side chat/ }).click();
  } else {
    await page.getByRole("button", { name: "Chat tools" }).click();
    await page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: /Side chat/ }).click();
  }
  await expect(page.getByRole("alert").filter({ hasText: "Side chat temporarily unavailable" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Side chat" })).toHaveCount(0);
  if (mobile) {
    await page.getByRole("button", { name: "Conversation actions" }).click();
    await page.getByRole("menuitem", { name: /Open side chat/ }).click();
  } else {
    await page.getByRole("button", { name: "Chat tools" }).click();
    await page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: /Side chat/ }).click();
  }
  await expect.poll(() => forkPayload).toMatchObject({ through_latest: true, side_chat: true });
  expect(parentMessageLoads).toBe(parentLoadsBeforeFork);
  await expect(page).toHaveURL(new RegExp(`session=${parent.id}.*sideChat=${side.id}`));
  const sidePane = page.getByRole("region", { name: "Side chat" });
  await expect(sidePane).toBeVisible();
  await expect.poll(() => toolbarOrder("#workbench-side-chat")).toEqual(expectedToolbarOrder);
  const sideToolbar = sidePane.locator(".chat-composer-toolbar");
  const toolbarGeometry = async () => sideToolbar.evaluate(toolbar => {
    const toolbarBox = toolbar.getBoundingClientRect();
    const buttons = Array.from(toolbar.querySelectorAll<HTMLButtonElement>(".chat-composer-tools > button, .chat-composer-turn-actions > button"))
      .filter(button => ["Results", "Project Snapshot", "Attach image or file", "Send message"].includes(button.getAttribute("aria-label") ?? "") || button.getAttribute("aria-label")?.startsWith("Open context details"))
      .map(button => ({ label: button.getAttribute("aria-label"), box: button.getBoundingClientRect() }));
    return { toolbar: { left: toolbarBox.left, right: toolbarBox.right }, buttons: buttons.map(({ label, box }) => ({ label, left: box.left, right: box.right, top: box.top, bottom: box.bottom, height: box.height })) };
  });
  const assertSideToolbarGeometry = async () => {
    const geometry = await toolbarGeometry();
    expect(geometry.buttons).toHaveLength(expectedToolbarOrder.length);
    for (const [index, button] of geometry.buttons.entries()) {
      expect(button.height).toBeGreaterThanOrEqual(44);
      expect(button.left).toBeGreaterThanOrEqual(geometry.toolbar.left - 1);
      expect(button.right).toBeLessThanOrEqual(geometry.toolbar.right + 1);
      if (index) {
        expect(button.left).toBeGreaterThanOrEqual(geometry.buttons[index - 1].right);
        expect(Math.abs(button.top - geometry.buttons[0].top)).toBeLessThanOrEqual(1);
      }
    }
  };
  await assertSideToolbarGeometry();
  await expect(page.locator(`.session-select[data-session-id="${side.id}"]`)).toHaveCount(0);
  await expect(sidePane.getByRole("button", { name: "Inherited history · 2 messages" })).toBeVisible();
  await expect(sidePane.locator(".chat-message")).toHaveCount(0);
  await sidePane.getByRole("button", { name: "Inherited history · 2 messages" }).click();
  await expect(sidePane.locator(".chat-message")).toHaveCount(2);
  await sidePane.getByRole("button", { name: "Inherited history · 2 messages" }).click();
  const sideDraft = sidePane.locator("textarea[data-guide='composer']");
  await sideDraft.fill("Keep this side chat open");
  const otherConversation = page.locator(`.session-select[data-session-id="${other.id}"]`);
  if (!(await otherConversation.isVisible())) {
    if ((page.viewportSize()?.width ?? 1440) <= 1100) {
      const chooser = sidePane.getByRole("button", { name: "Choose main conversation" });
      if (mobile) await activateControl(chooser);
      else { await chooser.focus(); await page.keyboard.press("Enter"); }
      await expect(chooser).toHaveAttribute("aria-expanded", "true");
    } else await page.getByRole("button", { name: "Show conversations" }).click();
  }
  if (mobile) await activateControl(otherConversation);
  else await otherConversation.click();
  await expect(page).toHaveURL(new RegExp(`session=${other.id}`));
  await expect(page).not.toHaveURL(/sideChat=/);
  await expect(sidePane).toHaveCount(0);
  expect(discardAttempts).toBe(0);
  // WebKit's full reload bypasses this fixture's mocked API routes. The
  // real-Core journey checks reload against a production server instead.
  if (!testInfo.project.name.startsWith("mobile-webkit")) {
    await page.reload();
    await expect(sidePane).toHaveCount(0);
    await expect(page).toHaveURL(new RegExp(`session=${other.id}`));
    await expect(page).not.toHaveURL(/sideChat=/);
    expect(discardAttempts).toBe(0);
  }
  const parentConversation = page.locator(`.session-select[data-session-id="${parent.id}"]`);
  await page.locator(".session-workspace > .chat-studio > .chat-panel").waitFor();
  if (mobile) await page.getByRole("button", { name: "Open conversations" }).click();
  else if (!(await parentConversation.isVisible())) await page.getByRole("button", { name: "Show conversations" }).click();
  await parentConversation.waitFor({state: "visible"});
  if (mobile) await activateControl(parentConversation);
  else await parentConversation.click();
  await expect(page).toHaveURL(new RegExp(`session=${parent.id}.*sideChat=${side.id}`));
  await expect(sidePane).toBeVisible();
  await expect(sideDraft).toHaveValue("Keep this side chat open");
  await expect.poll(() => toolbarOrder("#workbench-side-chat")).toEqual(expectedToolbarOrder);
  await assertSideToolbarGeometry();
  if ((page.viewportSize()?.width ?? 1440) > 760) {
    const resize = page.getByRole("separator", { name: "Resize side chat" });
    await expect(resize).toBeVisible();
    await expect(page.locator(".session-workspace.side-chat-open > .chat-studio > .chat-panel")).toBeVisible();
    if ((page.viewportSize()?.width ?? 1440) <= 1100) await expect(page.locator(".session-list")).toBeHidden();
    const widths = async () => page.locator(".session-workspace.side-chat-open > .chat-studio, .side-chat-pane").evaluateAll(nodes => nodes.map(node => Math.round(node.getBoundingClientRect().width)));
    const initial = await widths();
    expect(Math.abs(initial[0] - initial[1])).toBeLessThanOrEqual(2);
    await resize.focus();
    await page.keyboard.press("ArrowRight");
    await expect.poll(async () => (await widths())[0]).toBeGreaterThan(initial[0]);
    const keyboardWidth = (await widths())[0];
    const handle = await resize.boundingBox();
    expect(handle).not.toBeNull();
    await page.mouse.move(handle!.x + handle!.width / 2, handle!.y + handle!.height / 2);
    await page.mouse.down();
    await page.mouse.move(handle!.x + handle!.width / 2 + 60, handle!.y + handle!.height / 2);
    await page.mouse.up();
    await expect.poll(async () => (await widths())[0]).toBeGreaterThan(keyboardWidth);
    await page.reload();
    await expect(sidePane).toBeVisible();
    await expect.poll(async () => (await widths())[0]).toBeGreaterThan(initial[0]);
  } else {
    await expect(page.getByRole("separator", { name: "Resize side chat" })).toBeHidden();
    const sideWidth = await sidePane.evaluate(node => node.getBoundingClientRect().width);
    const workspaceWidth = await page.locator(".session-workspace.side-chat-open").evaluate(node => node.getBoundingClientRect().width);
    expect(Math.abs(sideWidth - workspaceWidth)).toBeLessThanOrEqual(2);
  }
  expect((await new AxeBuilder({ page }).include("#workbench-side-chat").analyze()).violations).toEqual([]);
  await sidePane.getByRole("button", { name: "Close side chat" }).click();
  await expect(sidePane).toBeVisible();
  await expect(sidePane.getByRole("alert").filter({ hasText: "Could not discard side chat" })).toBeVisible();
  await sidePane.getByRole("button", { name: "Close side chat" }).click();
  await expect(sidePane).toHaveCount(0);
  expect(discardAttempts).toBe(2);
  await expect(page).not.toHaveURL(/sideChat=/);
  await expect(page.locator(`.session-select[data-session-id="${side.id}"]`)).toHaveCount(0);
});

reloadTest("assistant upgrade multiple side chats switch and a linked file opens code in the side pane", async ({page}, testInfo) => {
  await installTruthfulCore(page);
  const provider = {...entity, id: "multi-side-provider", name: "Local provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["side-model"], capabilities: {streaming: true},
    privacy: {local_only: true, permits_sensitive_data: true}, metadata: {default_model: "side-model"}};
  const parent = {...entity, id: "multi-side-parent", engagement_id: "scratch-project", title: "Project research", backend: "provider", provider_profile_id: provider.id, model: "side-model", metadata: {}};
  const side = [1, 2].map(index => ({...parent, id: `multi-side-${index}`, title: `Side chat #${index} · Project research`,
    created_at: `2026-07-12T10:0${index}:00Z`, parent_session_id: parent.id, forked_from_message_id: "parent-answer", metadata: {side_chat: true}}));
  const question = {...entity, id: "parent-question", engagement_id: "scratch-project", session_id: parent.id, sequence: 1, role: "user", content: "Review the file", citations: [], metadata: {}};
  const answer = {...question, id: "parent-answer", sequence: 2, role: "assistant", content: "Review complete"};
  const created: typeof side = [];
  const discarded: string[] = [];
  const openedFiles: string[] = [];
  await page.context().route("**/api/v1/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({json: [provider]});
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({json: {provider_id: provider.id, healthy: true, models: ["side-model"]}});
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [parent]});
    const selected = side.find(item => path.endsWith(`/chat-sessions/${item.id}`));
    if (selected && request.method() === "GET") return route.fulfill({json: selected});
    if (path.endsWith(`/chat/sessions/${parent.id}/side-chats`) && request.method() === "GET") return route.fulfill({json: [...created].reverse()});
    if (path.endsWith(`/chat/sessions/${parent.id}/fork`) && request.method() === "POST") {
      const next = side[created.length];
      if (!next) return route.fulfill({status: 409, json: {detail: "Only two fixture chats"}});
      created.push(next);
      return route.fulfill({status: 201, json: next});
    }
    const closing = side.find(item => path.endsWith(`/chat/temporary-sessions/${item.id}`));
    if (closing && request.method() === "DELETE") {
      discarded.push(closing.id);
      created.splice(created.findIndex(item => item.id === closing.id), 1);
      return route.fulfill({status: 204});
    }
    if (path.includes("/chat/temporary-sessions/") && path.endsWith("/keepalive")) return route.fulfill({status: 204});
    if (path.endsWith(`/chat/sessions/${parent.id}/messages`)) return route.fulfill({json: [question, answer]});
    const messageSide = side.find(item => path.endsWith(`/chat/sessions/${item.id}/messages`));
    if (messageSide) return route.fulfill({json: [
      {...question, id: `${messageSide.id}-inherited-question`, session_id: messageSide.id, source_message_id: question.id},
      {...answer, id: `${messageSide.id}-inherited-answer`, session_id: messageSide.id, source_message_id: answer.id},
      {...question, id: `${messageSide.id}-question`, session_id: messageSide.id, sequence: 3, content: `Question in ${messageSide.id}`},
      {...answer, id: `${messageSide.id}-answer`, session_id: messageSide.id, sequence: 4,
        content: messageSide.id === side[0].id ? "Read [example.py](src/example.py#L2)." : "Second branch answer."},
    ]});
    if (path.endsWith("/workspace/download")) {
      openedFiles.push(url.searchParams.get("path") ?? "");
      return route.fulfill({contentType: "text/plain", body: "first line\nsecond line\n"});
    }
    if (path.endsWith("/pending-turn")) return route.fulfill({json: null});
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${parent.id}`, "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  if (mobile) {
    await page.getByRole("button", {name: "Conversation actions"}).click();
    await page.getByRole("menuitem", {name: /Open side chat/}).click();
  } else {
    await page.getByRole("button", {name: "Chat tools"}).click();
    await page.getByRole("group", {name: "Chat tools"}).getByRole("button", {name: /Side chats/}).click();
  }
  const pane = page.getByRole("region", {name: "Side chat", exact: true});
  await expect(pane.getByRole("tab", {name: "Side 1"})).toHaveAttribute("aria-selected", "true");
  if (mobile) {
    await pane.getByRole("button", {name: "Back to main chat"}).click();
    await page.getByRole("button", {name: "Conversation actions"}).click();
    await page.getByRole("menuitem", {name: /New side chat/}).click();
  } else {
    await page.getByRole("button", {name: "Chat tools"}).click();
    await page.getByRole("group", {name: "Chat tools"}).getByRole("button", {name: /New side chat/}).click();
  }
  await expect(pane.getByRole("tab", {name: "Side 2"})).toHaveAttribute("aria-selected", "true");
  await expect(pane.getByRole("tab", {name: /Code 1/})).toHaveCount(0);
  expect(discarded).toEqual([]);
  const secondDraft = pane.locator("textarea[data-guide='composer']");
  await secondDraft.fill("Keep this draft");
  await pane.getByRole("tab", {name: "Side 2"}).focus();
  await page.keyboard.press("ArrowLeft");
  await expect(pane.getByRole("tab", {name: "Side 1"})).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/sideChat=multi-side-1/);
  await pane.getByRole("tab", {name: "Side 2"}).click();
  await expect(secondDraft).toHaveValue("Keep this draft");
  await pane.getByRole("tab", {name: "Side 1"}).click();

  if (testInfo.project.name === "desktop") await page.setViewportSize({width: 1920, height: 900});
  await pane.getByRole("link", {name: "example.py"}).click();
  await expect.poll(() => openedFiles).toContain("src/example.py");
  const code = page.getByRole("region", {name: "Code 1 beside chat"});
  await expect(code).toBeVisible();
  await expect(code.getByText("example.py", {exact: true}).first()).toBeVisible();
  await expect(page.locator(".session-workspace.side-tool-active")).toBeVisible();
  await expect(pane).toBeHidden();
  await expect(code.getByRole("tab", {name: "Code 1"})).toHaveAttribute("aria-selected", "true");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  await code.getByRole("tab", {name: "Side 2"}).click();
  await expect(pane.getByRole("tab", {name: "Side 2"})).toHaveAttribute("aria-selected", "true");
  await pane.getByRole("tab", {name: "Code 1"}).click();
  await expect(code).toBeVisible();
  await expect(code.getByText("example.py", {exact: true}).first()).toBeVisible();
  await code.getByRole("tab", {name: "Side 1"}).click();
  await pane.getByRole("link", {name: "example.py"}).click();
  const secondCode = page.getByRole("region", {name: "Code 2 beside chat"});
  await expect(secondCode).toBeVisible();
  await expect(secondCode.getByRole("tab", {name: "Code 2"})).toHaveAttribute("aria-selected", "true");
  await secondCode.getByRole("button", {name: "Close Code 2 tab"}).click();
  await expect(code).toBeVisible();
  await code.getByRole("button", {name: "Close Code 1 tab"}).click();
  await expect(pane).toBeVisible();
  await pane.getByRole("tab", {name: "Side 1"}).click();
  await expect(pane.getByRole("tab", {name: "Side 1"})).toHaveAttribute("aria-selected", "true");
  await pane.getByRole("button", {name: "Close side chat"}).click();
  await expect(pane.getByRole("tab", {name: "Side 2"})).toHaveAttribute("aria-selected", "true");
  expect(discarded).toEqual([side[0].id]);
  await pane.getByRole("button", {name: "Close side chat"}).click();
  await expect(pane).toHaveCount(0);
  expect(discarded).toEqual([side[0].id, side[1].id]);
});

reloadTest("assistant upgrade Chat tools menu creates a tab for every companion", async ({page}) => {
  await installTruthfulCore(page);
  const provider = {...entity, id: "menu-panel-provider", name: "Local provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["side-model"], capabilities: {streaming: true},
    privacy: {local_only: true, permits_sensitive_data: true}, metadata: {default_model: "side-model"}};
  const parent = {...entity, id: "menu-panel-parent", engagement_id: "scratch-project", title: "Panel menu", backend: "provider", provider_profile_id: provider.id, model: "side-model", metadata: {}};
  const side = {...parent, id: "menu-panel-side", title: "Side chat #1 · Panel menu", parent_session_id: parent.id, forked_from_message_id: "menu-panel-answer", metadata: {side_chat: true}};
  await page.context().route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") return route.fulfill({json: [provider]});
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({json: {provider_id: provider.id, healthy: true, models: ["side-model"]}});
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") return route.fulfill({json: [parent]});
    if (path.endsWith(`/chat-sessions/${side.id}`) && route.request().method() === "GET") return route.fulfill({json: side});
    if (path.endsWith(`/chat/sessions/${parent.id}/side-chats`)) return route.fulfill({json: [side]});
    if (path.endsWith(`/chat/sessions/${parent.id}/messages`) || path.endsWith(`/chat/sessions/${side.id}/messages`)) return route.fulfill({json: []});
    if (path.endsWith("/pending-turn")) return route.fulfill({json: null});
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${parent.id}&sideChat=${side.id}`, "Workbench");
  const pane = page.getByRole("region", {name: "Side chat", exact: true});
  await expect(pane).toBeVisible();
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const entries = [
    {menu: "Terminal", tab: "Terminal 1"}, {menu: "Terminal", tab: "Terminal 2"},
    {menu: "Code editor", tab: "Code 1"}, {menu: "Browser", tab: "Browser 1"},
    {menu: "Notes", tab: "Notes 1"}, {menu: "Notebook", tab: "Notebook 1"},
    {menu: "Chat details", tab: "Chat details 1"}, {menu: "Tool assistance", tab: "Tool assistance 1"},
  ];
  for (const [index, entry] of entries.entries()) {
    if (mobile) {
      if (index > 0) await page.getByRole("region", {name: `${entries[index - 1].tab} beside chat`}).getByRole("tab", {name: "Side 1"}).click();
      await pane.getByRole("button", {name: "Back to main chat"}).click();
      await page.getByRole("button", {name: "Conversation actions"}).click();
      await page.getByRole("menuitem", {name: new RegExp(`^${entry.menu}\\b`)}).click();
    } else {
      await page.getByRole("button", {name: "Chat tools"}).click();
      await page.getByRole("group", {name: "Chat tools"}).getByRole("button", {name: new RegExp(`^${entry.menu}\\b`)}).click();
    }
    const active = page.getByRole("region", {name: `${entry.tab} beside chat`});
    await expect(active).toBeVisible();
    await expect(active.getByRole("tablist", {name: "Side panels for this conversation"}).getByRole("tab", {name: entry.tab, exact: true})).toHaveAttribute("aria-selected", "true");
    await expect(active.getByRole("tab", {name: "Side 1"})).toBeVisible();
  }
  await page.reload();
  const last = page.getByRole("region", {name: "Tool assistance 1 beside chat"});
  await expect(last).toBeVisible();
  await expect(last.getByRole("tab", {name: "Terminal 2"})).toBeVisible();
  await expect(last.getByRole("tab", {name: "Code 1"})).toBeVisible();
  await expect(page.getByRole("button", {name: "Add side chat tab"})).toHaveCount(0);
});

test("conversation switching pages long history and renders only nearby transcript rows", async ({ page }, testInfo) => {
  await installTruthfulCore(page);
  const provider = {
    ...entity, id: "paged-provider", name: "Paged provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1",
    enabled: true, is_local: true, secret_ref: null, model_allowlist: ["page-model"], capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "page-model" },
  };
  const session = { ...entity, id: "paged-session", engagement_id: "scratch-project", title: "Long conversation", backend: "provider", provider_profile_id: provider.id, model: "page-model", metadata: {} };
  const saved = Array.from({length: 150}, (_, index) => ({
    ...entity, id: `paged-message-${index + 1}`, engagement_id: "scratch-project", session_id: session.id,
    sequence: index + 1, role: index % 2 ? "assistant" : "user", content: `Saved message ${index + 1}`,
    reasoning: "", citations: [], metadata: index === 149 ? {reasoning_available: true} : {},
  }));
  const pageRequests: Array<{limit: number; before: string | null}> = [];
  let reasoningReads = 0;
  await page.context().route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({json: [provider]});
    if (path.endsWith(`/providers/${provider.id}/health`)) return route.fulfill({json: {provider_id: provider.id, healthy: true, models: ["page-model"]}});
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [session]});
    if (path.endsWith(`/chat/sessions/${session.id}/messages/paged-message-150/reasoning`)) {
      reasoningReads += 1;
      return route.fulfill({json: {reasoning: "Deferred saved reasoning."}});
    }
    if (path.endsWith(`/chat/sessions/${session.id}/messages`)) {
      const limit = Number(url.searchParams.get("limit"));
      const before = url.searchParams.get("before_message_id");
      pageRequests.push({limit, before});
      const boundary = before ? saved.findIndex(item => item.id === before) : saved.length;
      return route.fulfill({json: saved.slice(Math.max(0, boundary - limit), boundary)});
    }
    if (path.endsWith("/pending-turn")) return route.fulfill({json: null});
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${session.id}`, "Workbench");
  await expect.poll(() => pageRequests.length).toBeGreaterThan(0);
  expect(pageRequests[0]).toEqual({limit: 61, before: null});
  const viewport = page.locator(".session-workspace > .chat-studio > .chat-panel .chat-scroll");
  await expect.poll(() => viewport.locator(".chat-message").count()).toBeLessThan(30);
  expect(reasoningReads).toBe(0);
  await viewport.evaluate(element => {element.scrollTop = element.scrollHeight;});
  const latestMessage = viewport.locator("#chat-message-paged-message-150");
  await expect(latestMessage).toBeVisible();
  // Deferred saved thinking loads once, when its work block opens.
  await expect(latestMessage.locator(".work-header")).toContainText("Thought");
  expect(reasoningReads).toBe(0);
  await latestMessage.locator(".work-header").click();
  await expect(viewport.getByText("Deferred saved reasoning.")).toBeVisible();
  expect(reasoningReads).toBe(1);
  await viewport.evaluate(element => {
    element.dispatchEvent(new WheelEvent("wheel", {bubbles: true, deltaY: -1000}));
    element.scrollTop = 0;
  });
  await expect(viewport.getByRole("button", {name: "Load earlier messages"})).toBeVisible();
  await viewport.getByRole("button", {name: "Load earlier messages"}).click();
  await expect.poll(() => pageRequests.length).toBe(2);
  expect(pageRequests[1]).toEqual({limit: 61, before: "paged-message-91"});
  await expect.poll(() => viewport.locator(".chat-message").count()).toBeLessThan(30);
  const profile = await page.evaluate(() => ({
    switchMs: performance.getEntriesByName("nebula.chat_switch.authoritative", "measure").at(-1)?.duration ?? null,
    renderedRows: document.querySelectorAll(".session-workspace > .chat-studio > .chat-panel .chat-message").length,
    domNodes: document.querySelectorAll("*").length,
    messageRequests: performance.getEntriesByType("resource")
      .filter(entry => entry.name.includes(`/chat/sessions/paged-session/messages`))
      .map(entry => ({durationMs: entry.duration, transferBytes: (entry as PerformanceResourceTiming).transferSize})),
  }));
  await testInfo.attach("chat-history-profile.json", {body: JSON.stringify(profile, null, 2), contentType: "application/json"});
  console.info(`CHAT_PROFILE ${testInfo.project.name} ${JSON.stringify(profile)}`);
});

test("New chat detaches from an in-flight saved conversation load", async ({ page }) => {
  const savedSessionId = "chat-loading-while-detaching";
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: savedSessionId,
        engagement_id: "scratch-project",
        title: "Slow saved conversation",
        backend: "provider",
        provider_id: null,
        harness_profile_id: null,
        harness_session_id: null,
        model: null,
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${savedSessionId}/messages`) || path.endsWith(`/chat/sessions/${savedSessionId}/pending-turn`)) {
      await new Promise((resolve) => setTimeout(resolve, 1_000));
      await route.fulfill({ status: 200, contentType: "application/json", body: path.endsWith("/pending-turn") ? "null" : "[]" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${savedSessionId}`, "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBeNull();
  await page.waitForTimeout(1_100);
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "Open conversations", exact: true }).click();
  } else {
    await page.getByRole("button", { name: "Show conversations" }).click();
  }
  await expect(page.locator(".session-list .session-new-chat.active")).toContainText("New chat");
  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "Close conversations", exact: true }).click();
  }
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await expect(page.getByRole("combobox", { name: "Chat runtime" })).toBeEnabled();
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBeNull();
});

reloadTest("conversation switching requests deep-linked history while workspace catalogs load", async ({page}) => {
  await installTruthfulCore(page);
  await page.context().addCookies([{name: "nebula_csrf", value: "paired-test", url: test.info().project.use.baseURL!}]);
  let releaseMain = () => {};
  const mainHold = new Promise<void>(resolve => {releaseMain = resolve;});
  let mainRequested = false;
  await page.context().route("**/src/main.tsx", async route => {
    mainRequested = true;
    await mainHold;
    return route.continue();
  });
  const sessionId = "reload-history";
  const path = `/projects/scratch-project/workbench?view=chat&session=${sessionId}`;
  let releaseCatalog = () => {};
  const catalogHold = new Promise<void>(resolve => {releaseCatalog = resolve;});
  let catalogStarted = false;
  let releaseProfiles = () => {};
  const profilesHold = new Promise<void>(resolve => {releaseProfiles = resolve;});
  const profileReads = new Set<string>();
  const startupReads = new Set<string>();
  let releasePendingTurn = () => {};
  const pendingTurnHold = new Promise<void>(resolve => {releasePendingTurn = resolve;});
  let pendingTurnStarted = false;
  let workbenchReads = 0;
  let separateReads = 0;
  let inProject = true;
  const entryPath = `/api/v1/engagements/scratch-project/chat-sessions/${sessionId}/workbench`;
  const session = {
    ...entity, id: sessionId, engagement_id: "scratch-project", title: "Saved reload chat",
    backend: "provider", provider_profile_id: followProvider.id, model: "follow-model", metadata: {},
  };
  await page.context().route("**/api/v1/**", async route => {
    const location = new URL(route.request().url());
    if (["/api/v1/health", "/api/v1/runtime/identity", "/api/v1/engagements"].includes(location.pathname)) {
      startupReads.add(location.pathname);
    }
    if (location.pathname === "/api/v1/providers" || location.pathname === "/api/v1/harnesses") {
      profileReads.add(location.pathname);
      await profilesHold;
      return route.fulfill({json: location.pathname === "/api/v1/providers" ? [followProvider] : []});
    }
    if (location.pathname.endsWith("/provider-catalog")) {
      catalogStarted = true;
      await catalogHold;
      return route.fallback();
    }
    if (location.pathname.endsWith("/chat-sessions")) return route.fulfill({json: []});
    if (location.pathname === entryPath) {
      workbenchReads++;
      if (!inProject) return route.fulfill({status: 404, json: {
        detail: "Conversation is not in this project", code: "workbench_chat_not_found",
      }});
      const messages = Array.from({length: 61}, (_, index) => {
        const latest = index === 60;
        return {
          ...entity, id: latest ? "saved-reload-message" : `older-reload-message-${index}`,
          role: "assistant", content: latest ? "Saved reload transcript." : `Older saved reload message ${index}.`,
          sequence: index + 1, session_id: sessionId, engagement_id: session.engagement_id, metadata: {},
        };
      });
      return route.fulfill({json: {session, messages}});
    }
    if (location.pathname.endsWith(`/chat-sessions/${sessionId}`) || location.pathname.endsWith(`/${sessionId}/messages`)) {
      separateReads++;
      return route.fulfill({status: 500, json: {detail: "Unexpected separate read"}});
    }
    if (location.pathname.endsWith(`/${sessionId}/pending-turn`)) {
      pendingTurnStarted = true;
      await pendingTurnHold;
      return route.fulfill({json: null});
    }
    return route.fallback();
  });

  try {
    await page.goto(path, {waitUntil: "commit"});
    await expect.poll(() => mainRequested).toBe(true);
    await expect.poll(() => workbenchReads).toBe(1);
    await expect.poll(() => startupReads.size).toBe(3);
    releaseMain();
    await expect.poll(() => catalogStarted).toBe(true);
    await expect.poll(() => profileReads.size).toBe(2);
    expect(workbenchReads).toBe(1);
    await expect.poll(() => pendingTurnStarted).toBe(true);
    await expect(page.locator("#chat-message-saved-reload-message")).toBeInViewport();
    const composer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
    await expect(composer).toBeDisabled();
    await expect(composer).toHaveAttribute("placeholder", "Loading assistant runtime…");
    const pendingResponse = page.waitForResponse(response => new URL(response.url()).pathname.endsWith(`/${sessionId}/pending-turn`));
    releasePendingTurn();
    await pendingResponse;
    await expect(composer).toBeDisabled();
    await expect(page.getByRole("button", {name: "Assistant settings", exact: true})).toBeDisabled();
    releaseProfiles();
    await expect(composer).toBeEnabled();
  } finally {
    releaseMain();
    releaseCatalog();
    releaseProfiles();
    releasePendingTurn();
  }
  await expect(page.getByText("Saved reload transcript.")).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`session=${sessionId}$`));
  expect(workbenchReads).toBe(1);
  expect(separateReads).toBe(0);

  inProject = false;
  const scopedRead = page.waitForResponse(response => new URL(response.url()).pathname === entryPath);
  const recentList = page.waitForResponse(response => new URL(response.url()).pathname.endsWith("/chat-sessions"));
  await page.reload({waitUntil: "domcontentloaded"});
  const [denied] = await Promise.all([scopedRead, recentList]);
  expect(denied.status()).toBe(404);
  await expect(page.getByText("Saved reload transcript.")).toHaveCount(0);
  expect(workbenchReads).toBe(2);
  expect(separateReads).toBe(0);
});

test("conversation switching commits URL identity and keeps prefetched work details collapsed", async ({ page }) => {
  test.setTimeout(90_000); // Several held-refresh/retry cycles plus mobile accessibility analysis.
  const sourceSessionId = "chat-switch-source";
  const targetSessionId = "chat-switch-target";
  let sourceMessageLoads = 0;
  let targetActivityLoads = 0;
  let targetStateLoads = 0;
  const firstSwitchCompanionReads: string[] = [];
  let gateFirstRead = true;
  let releaseFirstHistory = () => {};
  const firstHistoryGate = new Promise<void>(resolve => { releaseFirstHistory = resolve; });
  let firstHistoryStarted = false;
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (gateFirstRead && path.startsWith(`/api/v1/chat/sessions/${targetSessionId}/`)
      && !path.endsWith("/messages")) firstSwitchCompanionReads.push(path);
  });
  let releaseRefresh = () => {};
  let refreshGate: Promise<void> | undefined;
  let failRefresh = false;
  let failPending = false;
  let freshSource = false;
  let freshTarget = false;
  let targetPendingGate: Promise<void> | undefined;
  let releaseTargetPending = () => {};
  const switchSessions = [
    {
      ...entity,
      id: targetSessionId,
      engagement_id: "scratch-project",
      title: "Target conversation",
      backend: "harness",
      harness_profile_id: "harness-ready",
      harness_session_id: "harness-session-target",
      model: "gpt-5-codex",
      metadata: {},
    },
    {
      ...entity,
      id: sourceSessionId,
      engagement_id: "scratch-project",
      title: "Source conversation",
      backend: "harness",
      harness_profile_id: "harness-ready",
      harness_session_id: "harness-session-source",
      model: "gpt-5-codex",
      metadata: {},
    },
  ];
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/harnesses")) {
      await route.fulfill({json: [{
        ...entity, id: "harness-ready", name: "Ready harness", kind: "codex_app_server",
        connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session",
        enabled: true, default_model: "gpt-5-codex", privacy: {local_only: true, permits_sensitive_data: true},
        capabilities: {models: ["gpt-5-codex"], checked_at: entity.updated_at, authentication_state: "verified"},
      }]});
      return;
    }
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: switchSessions });
      return;
    }
    if (path.endsWith(`/chat-sessions/${sourceSessionId}`) || path.endsWith(`/chat-sessions/${targetSessionId}`)) {
      await route.fulfill({ json: switchSessions.find(session => path.endsWith(`/chat-sessions/${session.id}`)) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${sourceSessionId}/messages`)) {
      sourceMessageLoads += 1;
      if (refreshGate) await refreshGate;
      if (failRefresh) {
        await route.fulfill({status: 503, contentType: "application/json", body: JSON.stringify({detail: "Preview refresh unavailable"})});
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([
        ...Array.from({length: 20}, (_, index) => ({
          ...entity, id: `source-history-${index}`, engagement_id: "scratch-project",
          session_id: sourceSessionId, sequence: index + 1, role: "assistant",
          content: `Earlier source message ${index}. A durable paragraph to preserve the reading position.`, citations: [], metadata: {},
        })), {
        ...entity,
        id: "assistant-switch-source",
        engagement_id: "scratch-project",
        session_id: sourceSessionId,
        sequence: 21,
        role: "assistant",
        content: freshSource ? "Fresh source transcript" : "Source transcript",
        citations: [],
        metadata: { harness_turn_id: "turn-switch-source" },
      }]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${targetSessionId}/messages`)) {
      if (gateFirstRead) {
        firstHistoryStarted = true;
        await firstHistoryGate;
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "assistant-switch-target",
        engagement_id: "scratch-project",
        session_id: targetSessionId,
        sequence: 1,
        role: "assistant",
        content: freshTarget ? "Fresh target transcript" : "Target transcript",
        reasoning: `${"Deferred target reasoning. ".repeat(800)}Deferred target reasoning token.`,
        citations: [],
        metadata: { harness_turn_id: "turn-switch-target" },
      }]) });
      return;
    }
    if (path.endsWith(`/chat/sessions/${targetSessionId}/state`)) {
      targetStateLoads += 1;
      await route.fallback();
      return;
    }
    if (path.endsWith("/pending-turn")) {
      if (path.includes(targetSessionId) && targetPendingGate) await targetPendingGate;
      if (failPending) {
        await route.fulfill({status: 503, contentType: "application/json", body: JSON.stringify({detail: "Action state unavailable"})});
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    if (path.includes("/harness-sessions/") && path.endsWith("/activity")) {
      const target = path.includes("harness-session-target");
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: target ? "harness-session-target" : "harness-session-source",
        session_status: "idle",
        busy: false,
        live: true,
        turn_id: null,
        turn_status: null,
        turn_origin: null,
        started_at: null,
        last_activity_at: entity.updated_at,
        detail: "This harness session is idle.",
      }) });
      return;
    }
    if (path.endsWith("/harness-turns/turn-switch-target/events")) {
      targetActivityLoads += 1;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        events: [{
          id: "event-switch-target",
          schema_version: "nebula.harness-activity/v1",
          sequence: 1,
          type: "item_upsert",
          vendor: "codex_app_server",
          harness_session_id: "harness-session-target",
          harness_turn_id: "turn-switch-target",
          item_id: "command-switch-target",
          item_kind: "command",
          item_status: "completed",
          title: "Deferred command",
          artifact_ids: [],
          payload: {},
        }],
        next_sequence: 1,
      }) });
      return;
    }
    if (path.endsWith("/harness-turns/turn-switch-target/interactions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${sourceSessionId}`, "Workbench");
  await expect(page.getByText("Source transcript")).toBeVisible();
  await expect.poll(() => page.locator(".chat-scroll").evaluate(element => element.scrollHeight - element.scrollTop - element.clientHeight)).toBeLessThanOrEqual(4);
  await expect.poll(() => page.evaluate((id) => performance.getEntriesByName(`nebula.chat_image.ready:${id}`, "mark").length, sourceSessionId)).toBeGreaterThan(0);
  // Rich content can grow after the transcript has initially reached the bottom.
  await page.locator(".chat-message").last().evaluate(element => {element.style.minHeight = "1200px";});
  await expect.poll(() => page.locator(".chat-scroll").evaluate(element => element.scrollHeight - element.scrollTop - element.clientHeight)).toBeLessThanOrEqual(4);
  await page.getByRole("textbox", {name: "Message the analyst assistant"}).fill("Unsent source draft");
  await page.locator(".chat-scroll").evaluate(element => {element.scrollTop = 150; element.dispatchEvent(new Event("scroll"));});
  await expect.poll(() => page.locator(".chat-scroll").evaluate(element => element.scrollTop)).toBe(150);
  const sourceAnchorTopBeforeList = await page.getByText("Earlier source message 0. A durable paragraph to preserve the reading position.", {exact: true}).evaluate(element => element.getBoundingClientRect().top);
  if ((page.viewportSize()?.width ?? 1_000) <= 760) await page.getByRole("button", { name: "Open conversations", exact: true }).click();
  else await page.getByRole("button", { name: "Show conversations" }).click();
  try {
    await page.locator(".session-select").filter({ hasText: "Target conversation" }).click();
    await expect.poll(() => firstHistoryStarted).toBe(true);
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    expect(firstSwitchCompanionReads).toEqual([]);
  } finally {
    gateFirstRead = false;
    releaseFirstHistory();
  }

  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe(targetSessionId);
  if ((page.viewportSize()?.width ?? 1_000) > 760) await expect(page.locator(".session-list-item.active")).toContainText("Target conversation");
  await expect(page.getByText("Target transcript")).toBeVisible();
  const targetMessage = page.locator(".chat-message.assistant").filter({ hasText: "Target transcript" });
  // Prefetched work stays collapsed: neither thinking nor saved actions render until opened.
  await expect(targetMessage.getByText(/Deferred target reasoning token/)).toHaveCount(0);
  expect(sourceMessageLoads).toBe(1);
  await expect.poll(() => targetStateLoads).toBeGreaterThanOrEqual(1);
  await expect.poll(() => targetActivityLoads).toBe(1);
  await expect(page.getByText("Deferred command")).toHaveCount(0);
  const targetWork = targetMessage.locator(".work-header");
  await expect(targetWork).toHaveAttribute("aria-expanded", "false");
  await targetWork.click();
  await expect(targetMessage.getByRole("list", { name: "Work, oldest first" }).getByText("Deferred command")).toBeVisible();
  await targetWork.click();
  await expect(page.getByText("Deferred command")).toHaveCount(0);
  await expect(targetMessage.getByText(/Deferred target reasoning token/)).toHaveCount(0);
  expect(targetActivityLoads).toBe(1);

  // Regression: authoritative replacements used to measure every rendered row
  // in a layout effect and synchronously write the measurements back to state.
  // A rapid switch burst could then exceed React's nested update limit and
  // replace the entire workspace with the fatal diagnostic boundary.
  if ((page.viewportSize()?.width ?? 1_000) > 760) {
    for (let index = 0; index < 20; index += 1) {
      await page.locator(".session-select").filter({hasText: index % 2 ? "Target conversation" : "Source conversation"}).click();
    }
    await expect(page.getByRole("heading", {name: "The workspace could not be displayed"})).toHaveCount(0);
    await expect(page.getByRole("textbox", {name: "Message the analyst assistant"})).toBeVisible();
  }

  const selectChat = async (title: string) => {
    const button = page.locator(".session-select").filter({hasText: title});
    if (!await button.isVisible()) {
      await page.getByRole("button", {name: "Open conversations", exact: true}).click();
    }
    if ((page.viewportSize()?.width ?? 1_000) <= 760) await activateControl(button);
    else { await button.focus(); await button.press("Enter"); }
  };
  const expectTranscriptAfterPreview = async (text: string) => {
    // Preview visibility may change between two Playwright locator operations.
    // Query and reveal in one browser task, then require the authoritative text.
    await expect.poll(() => page.evaluate((expected) => {
      document.querySelector<HTMLElement>('[data-testid="chat-image-preview"]')?.click();
      return [...document.querySelectorAll(".chat-message")].some((message) => message.textContent?.includes(expected));
    }, text)).toBe(true);
    await expect(page.getByText(text, { exact: true })).toBeVisible();
  };
  // Hold the network response: preview visibility must not depend on a timer.
  refreshGate = new Promise<void>(resolve => {releaseRefresh = resolve;});
  await selectChat("Source conversation");
  const imagePreview = page.getByTestId("chat-image-preview");
  await expect(imagePreview).toBeVisible();
  expect(await imagePreview.locator("img").count()).toBeGreaterThan(1);
  // Act on the visible viewport. Locator.focus/tap targets the tall image itself
  // and scrolls it before the gesture, changing the reading place.
  const viewport = await page.locator(".chat-scroll").boundingBox();
  if (!viewport) throw new Error("Expected a visible chat viewport");
  const previewX = viewport.x + viewport.width / 2;
  const previewY = viewport.y + Math.min(viewport.height / 2, 120);
  if (test.info().project.use.hasTouch) await page.touchscreen.tap(previewX, previewY);
  else await page.mouse.click(previewX, previewY);
  const readingAnchor = page.getByText("Earlier source message 0. A durable paragraph to preserve the reading position.", {exact: true});
  await expect(readingAnchor).toBeAttached();
  await expect.poll(async () => Math.abs(await page.locator(".chat-scroll").evaluate(element => element.scrollTop) - 150)).toBeLessThanOrEqual(8);
  const readingAnchorTop = await readingAnchor.evaluate(element => element.getBoundingClientRect().top);
  expect(Math.abs(readingAnchorTop - sourceAnchorTopBeforeList)).toBeLessThanOrEqual(8);
  await expect(page.getByText("Showing saved messages · syncing…", {exact: true})).toBeVisible();
  await expect(page.getByRole("textbox", {name: "Message the analyst assistant"})).toBeEnabled();
  await expect(page.getByRole("textbox", {name: "Message the analyst assistant"})).toHaveValue("Unsent source draft");
  await expect(page.getByRole("button", {name: "Send message", exact: true})).toBeEnabled();
  freshSource = true;
  releaseRefresh(); refreshGate = undefined;
  await expect(readingAnchor).toBeAttached();
  // WebKit may adjust scrollTop as the syncing notice is removed. The reader's
  // place is the message's viewport position, not the container pixel offset.
  await expect.poll(async () => Math.abs(await readingAnchor.evaluate(element => element.getBoundingClientRect().top) - readingAnchorTop)).toBeLessThanOrEqual(4);
  await expect(page.getByText("Showing saved messages · syncing…", {exact: true})).toHaveCount(0);
  await expect(page.getByRole("button", {name: "Send message", exact: true})).toBeEnabled();

  freshTarget = true;
  targetPendingGate = new Promise<void>(resolve => { releaseTargetPending = resolve; });
  await selectChat("Target conversation");
  await expectTranscriptAfterPreview("Fresh target transcript");
  await expect(page.getByText("Showing saved messages · syncing…", {exact: true})).toBeVisible();
  releaseTargetPending(); targetPendingGate = undefined;
  await expect(page.getByText("Showing saved messages · syncing…", {exact: true})).toHaveCount(0);
  failRefresh = true;
  await selectChat("Source conversation");
  await expect(page.getByText("Fresh source transcript", {exact: true})).toHaveCount(0);
  await expect(page.getByRole("button", {name: "Reload conversation", exact: true})).toBeVisible();
  await expect(page.getByRole("button", {name: "Send message", exact: true})).toBeDisabled();
  failRefresh = false;
  await page.getByRole("button", {name: "Reload conversation", exact: true}).click();
  await expect(page.getByRole("button", {name: "Reload conversation", exact: true})).toHaveCount(0);

  await selectChat("Target conversation");
  failPending = true;
  await selectChat("Source conversation");
  await page.locator(".chat-scroll").evaluate((element) => { element.scrollTop = element.scrollHeight; });
  await expect(page.getByText("Fresh source transcript", {exact: true})).toBeVisible();
  await expect(page.getByText("Conversation messages loaded, but Nebula could not verify its active response state.")).toBeVisible();
  await expect(page.getByRole("button", {name: "Send message", exact: true})).toBeDisabled();
  failPending = false;
  await page.getByRole("button", {name: "Reload conversation", exact: true}).click();
  await expect(page.getByRole("button", {name: "Reload conversation", exact: true})).toHaveCount(0);

  await selectChat("Target conversation");
  await expect(page.getByText("Showing saved messages · syncing…", {exact: true})).toHaveCount(0);
  refreshGate = new Promise<void>(resolve => {releaseRefresh = resolve;});
  await selectChat("Source conversation");
  await page.locator(".chat-scroll").evaluate((element) => { element.scrollTop = element.scrollHeight; });
  await expectTranscriptAfterPreview("Fresh source transcript");
  await selectChat("Target conversation");
  releaseRefresh(); refreshGate = undefined;
  await expect(page.getByText("Fresh target transcript", {exact: true})).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe(targetSessionId);
  await expect.poll(() => page.evaluate(() => performance.getEntriesByName("nebula.chat_switch.authoritative", "measure").at(-1)?.duration)).toBeGreaterThanOrEqual(0);
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  const newChatComposer = page.getByRole("textbox", {name: "Message the analyst assistant", exact: true});
  await newChatComposer.fill("Unsent new-chat draft survives a conversation switch");
  await selectChat("Target conversation");
  await expect(page.getByText("Fresh target transcript", {exact: true})).toBeVisible();
  await expect.poll(() => page.evaluate(() => performance.getEntriesByName("nebula.chat_switch.authoritative", "measure").at(-1)?.duration)).toBeGreaterThanOrEqual(0);
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  await expect(newChatComposer).toHaveValue("Unsent new-chat draft survives a conversation switch");
  const switchMeasures = await page.evaluate(() => Object.fromEntries(
    ["nebula.chat_switch.preview", "nebula.chat_switch.authoritative"].map((name) => [name, performance.getEntriesByName(name, "measure").at(-1)?.duration]),
  ));
  expect(switchMeasures["nebula.chat_switch.preview"]).toBeGreaterThanOrEqual(0);
  expect(switchMeasures["nebula.chat_switch.authoritative"]).toBeGreaterThanOrEqual(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
  expect((await new AxeBuilder({page}).include(".chat-thread").analyze()).violations).toEqual([]);
});

test("conversation switching between projects detaches the provider viewer without stopping Core work", async ({ page }) => {
  test.setTimeout(60_000);
  let cancelRequests = 0;
  const projects = [
    { ...entity, id: "project-a", name: "Project A", description: "Active provider work", status: "active", tags: [], metadata: {} },
    { ...entity, id: "project-b", name: "Project B", description: "Parallel workspace", status: "active", tags: [], metadata: {} },
  ];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers/provider-continuity/health")) {
      await route.fulfill({json: {provider_id: "provider-continuity", healthy: true, models: ["model-a"]}});
      return;
    }
    if (path.endsWith("/engagements") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(projects) });
      return;
    }
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "provider-continuity",
        name: "Local provider",
        provider_type: "vllm",
        endpoint: "http://127.0.0.1:8000/v1",
        enabled: true,
        is_local: true,
        secret_ref: null,
        model_allowlist: ["model-a"],
        capabilities: { streaming: true },
        privacy: { local_only: true, permits_sensitive_data: true },
        metadata: { default_model: "model-a" },
      }]) });
      return;
    }
    if (path.includes("/chat/turns/") && path.endsWith("/cancel")) {
      cancelRequests += 1;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...entity,
        id: "provider-turn-a",
        session_id: "provider-session-a",
        status: "cancelled",
        approval_id: null,
        harness_turn_id: null,
        tool_call_ids: [],
      }) });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      let streamController: ReadableStreamDefaultController<Uint8Array> | undefined;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller;
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "started", provider_id: "provider-continuity", model: "model-a", session_id: "provider-session-a", turn_id: "provider-turn-a" })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "delta", provider_id: "provider-continuity", model: "model-a", delta: "Inspecting Project A without blocking navigation." })}\n\n`));
        },
      });
      init?.signal?.addEventListener("abort", () => {
        (globalThis as typeof globalThis & { __providerViewerDetached?: boolean }).__providerViewerDetached = true;
        streamController?.error(new DOMException("Viewer detached", "AbortError"));
        globalThis.setTimeout(() => {
          (globalThis as typeof globalThis & { __providerCoreCompleted?: boolean }).__providerCoreCompleted = true;
        }, 60);
      }, { once: true });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Continue while I inspect another project");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Inspecting Project A without blocking navigation.")).toBeVisible();

  const mobileViewport = (page.viewportSize()?.width ?? 1_000) <= 760;
  // Phones switch projects from the Workbench More tab.
  if (mobileViewport) await page.getByRole("button", { name: "More workbench views" }).click();
  await page.getByRole("button", { name: "Switch project" }).click();
  await page.getByRole("dialog", { name: "Project switcher" }).getByRole("button", { name: "Project B active", exact: true }).click();
  await expect(page.getByRole("button", { name: "Switch project" })).toContainText("Project B");
  await expect.poll(() => page.evaluate(() => (globalThis as typeof globalThis & { __providerViewerDetached?: boolean }).__providerViewerDetached)).toBe(true);
  await expect.poll(() => page.evaluate(() => (globalThis as typeof globalThis & { __providerCoreCompleted?: boolean }).__providerCoreCompleted)).toBe(true);
  expect(cancelRequests).toBe(0);

  await page.getByRole("button", { name: "Switch project" }).click();
  await page.getByRole("dialog", { name: "Project switcher" }).getByRole("button", { name: "Project A active", exact: true }).click();
  if (mobileViewport) {
    await page.getByRole("button", { name: "Close sidebar" }).click({
      position: { x: (page.viewportSize()?.width ?? 390) - 8, y: 80 },
      force: true,
    });
    await expect(page.locator(".app-shell")).toHaveClass(/sidebar-collapsed/);
  }
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByPlaceholder("Ask about this project…").fill("Stop this response explicitly");
  await page.getByRole("button", { name: "Send message" }).click();
  await page.getByRole("button", { name: "Stop response" }).click();
  await expect.poll(() => cancelRequests).toBe(1);
});

test("assistant upgrade provider lifecycle hooks are selected and visible after the turn", async ({ page }) => {
  const provider = {
    ...entity,
    id: "provider-hooks",
    name: "Hook provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["model-1"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "model-1" },
  };
  const harness = {
    ...entity,
    id: "harness-hooks",
    name: "Grok ACP",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "grok",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "grok-4.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
    capabilities: { models: ["grok-4.6"], model_options: [], checked_at: entity.updated_at, harness_version: "1.0.5" },
  };
  await installTruthfulCore(page);
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [provider] });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && route.request().method() === "POST") {
      await route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["model-1"] } });
      return;
    }
    if (path.endsWith("/harnesses") && route.request().method() === "GET") {
      await route.fulfill({ json: [harness] });
      return;
    }
    if (path.endsWith("/hooks") && !path.includes("/chat/") && route.request().method() === "GET") {
      await route.fulfill({ json: [{
        id: "audit",
        source: "project",
        path: "/workspace/.agents/hooks/audit",
        manifest: {
          version: 1,
          name: "Audit lifecycle",
          description: "Record turn outcomes",
          events: ["chat.turn.started", "chat.turn.completed"],
          command: ["run.sh"],
          timeout_seconds: 10,
          side_effects: "none",
          failure_policy: "continue",
        },
        manifest_sha256: "a".repeat(64),
        executable_sha256: "b".repeat(64),
      }] });
      return;
    }
    if (path.endsWith("/chat/turns/turn-hook/hooks")) {
      // One run per tool call: the outcomes list shares a row for identical clean runs.
      const hookRun = (id: string, event_name: string) => ({ id, hook_id: "audit", event_name, status: "complete", side_effects: "none", started_at: entity.created_at, completed_at: entity.updated_at });
      await route.fulfill({ json: [hookRun("hook-run-1", "chat.turn.completed"), hookRun("hook-run-2", "tool.before"), hookRun("hook-run-3", "tool.before")] });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    (globalThis as typeof globalThis & { __selectedHookIds?: string[] }).__selectedHookIds = [];
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const body = JSON.parse(String(init?.body ?? "{}")) as { hook_ids?: string[] };
      (globalThis as typeof globalThis & { __selectedHookIds?: string[] }).__selectedHookIds = body.hook_ids ?? [];
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "started", provider_id: "provider-hooks", model: "model-1", session_id: "session-hook", turn_id: "turn-hook" })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "delta", provider_id: "provider-hooks", model: "model-1", delta: "Hooked answer" })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "done", turn_id: "turn-hook", session_id: "session-hook", provider_id: "provider-hooks", model: "model-1", message: { role: "assistant", content: "Hooked answer" }, usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 }, finish_reason: "stop", citations: [] })}\n\n`));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings" });
  const hookToggle = settings.getByRole("checkbox", { name: /Audit lifecycle/ });
  await expect(hookToggle).toBeVisible();
  const hookGeometry = await hookToggle.evaluate((element) => {
    const bounds = (element.closest("label") ?? element).getBoundingClientRect();
    return { height: bounds.height, width: bounds.width };
  });
  expect(hookGeometry.height).toBeGreaterThanOrEqual(24);
  await hookToggle.check();
  expect((await new AxeBuilder({ page }).include("#assistant-settings-popover").analyze()).violations).toEqual([]);
  await page.getByRole("button", { name: "Close assistant settings" }).click();
  await page.getByRole("textbox", { name: "Message the analyst assistant" }).fill("Run the audit hook");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(page.getByText("Hooked answer")).toBeVisible();
  const hookSummary = page.getByText("Lifecycle hooks · 3/3 completed");
  await expect(hookSummary).toBeVisible();
  await hookSummary.click();
  const hookRows = page.getByRole("list", { name: "Lifecycle hook outcomes" }).getByRole("listitem");
  await expect(hookRows).toHaveCount(2);
  await expect(hookRows.nth(1)).toHaveText(/Before tool · 2 complete$/);
  const hookLayout = await hookRows.nth(1).evaluate((row) => {
    const name = row.querySelector("strong")!.getBoundingClientRect();
    const detail = row.querySelector("small")!.getBoundingClientRect();
    const list = row.parentElement!.getBoundingClientRect();
    return { nameStartsList: Math.abs(name.left - row.getBoundingClientRect().left) < 1, gap: detail.left - name.right, wrapped: detail.top >= name.bottom - 1, listLeft: list.left, rowLeft: row.getBoundingClientRect().left };
  });
  // Left-aligned rows, and the hook name never runs into its detail.
  expect(hookLayout.nameStartsList).toBe(true);
  expect(hookLayout.wrapped || hookLayout.gap >= 4).toBe(true);
  expect(hookLayout.rowLeft - hookLayout.listLeft).toBeLessThan(24);
  expect((await new AxeBuilder({ page }).include('[data-guide="hook-outcomes"]').analyze()).violations).toEqual([]);
  expect(await page.evaluate(() => (globalThis as typeof globalThis & { __selectedHookIds?: string[] }).__selectedHookIds)).toEqual(["audit"]);
  await openSessionDetails(page);
  await expect(page.getByRole("heading", { name: "Working context" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Workspace controls" })).toHaveCount(0);
  const closeDetails = page.getByRole("button", { name: "Close details" });
  if (await closeDetails.count()) await closeDetails.click();
  else await page.getByRole("button", { name: "Hide session details" }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("harness");
  await expect(page.getByRole("combobox", { name: "Chat runtime" })).toHaveValue("harness");
  await expect(page.getByRole("checkbox", { name: /Audit lifecycle/ })).toBeVisible();
  await expect(page.getByRole("checkbox", { name: /Audit lifecycle/ })).not.toBeChecked();
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

test("assistant settings expose provider metadata when switching a saved provider conversation to an available harness", async ({ page }) => {
  const provider = {
    ...entity,
    id: "provider-saved-runtime",
    name: "Saved provider",
    provider_type: "openai",
    endpoint: "https://api.openai.com/v1",
    enabled: true,
    is_local: false,
    secret_ref: "env:OPENAI_API_KEY",
    model_allowlist: ["provider-model"],
    capabilities: { streaming: true },
    privacy: { local_only: false, permits_sensitive_data: true },
    metadata: { default_model: "provider-model" },
  };
  const harness = {
    ...entity,
    id: "harness-saved-runtime",
    name: "Codex harness",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    auth_mode: "existing_session",
    default_model: "codex-model",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true },
    capabilities: {
      checked_at: entity.updated_at,
      authentication_state: "verified",
      models: ["codex-model"],
      model_options: [{
        model: "codex-model",
        cyber_access_programs: ["standard", "daybreakBlue"],
      }],
    },
  };
  await installTruthfulCore(page);
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [provider] });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && route.request().method() === "POST") {
      await route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["provider-model"] } });
      return;
    }
    if (path.endsWith("/harnesses") && route.request().method() === "GET") {
      await route.fulfill({ json: [harness] });
      return;
    }
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") {
      await route.fulfill({ json: [{
        ...entity,
        id: "saved-provider-chat",
        engagement_id: "scratch-project",
        title: "Saved provider chat",
        backend: "provider",
        provider_profile_id: provider.id,
        model: "provider-model",
        metadata: { message_count: 0 },
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/saved-provider-chat/messages")) {
      await route.fulfill({ json: [] });
      return;
    }
    if (path.endsWith("/chat/sessions/saved-provider-chat/pending-turn")) {
      await route.fulfill({ status: 404, json: { detail: "No pending turn" } });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=saved-provider-chat", "Workbench");
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings" });
  await expect(settings.getByRole("combobox", { name: "Chat runtime" })).toHaveValue("provider");

  await settings.getByRole("combobox", { name: "Chat runtime" }).selectOption("harness");

  await expect(settings.getByLabel("Chat harness", { exact: true })).toHaveValue(harness.id);
  await expect(settings.getByLabel("Chat harness model", { exact: true })).toHaveValue("codex-model");
  await settings.getByLabel("Codex cyber access").selectOption("daybreakBlue");
  await expect(settings.getByLabel("Codex cyber access")).toHaveValue("daybreakBlue");
  await expect(page.getByRole("button", { name: "Assistant settings", exact: true })).toContainText("Codex harness");
  expect((await new AxeBuilder({ page }).include("#assistant-settings-popover").analyze()).violations).toEqual([]);
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

reloadTest("assistant upgrade provider queue position survives refresh and queued work can be cancelled", async ({page}) => {
  let cancelled = false;
  let cancelRequests = 0;
  await installTruthfulCore(page);
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.includes("/chat/turns/queued-turn/events")) return nativeFetch(input, init);
      const stream = new ReadableStream<Uint8Array>({start() { /* Core owns the queued turn. */ }});
      return new Response(stream, {status: 200, headers: {"content-type": "text/event-stream"}});
    };
  });
  await page.context().route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({json: [{
        ...entity, id: "queued-provider", name: "Queued provider", provider_type: "vllm",
        endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true,
        model_allowlist: ["model-a"], capabilities: {streaming: true, tool_calling: true},
        privacy: {local_only: true, permits_sensitive_data: true}, metadata: {default_model: "model-a"},
      }]});
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({json: [{
        ...entity, id: "queued-session", engagement_id: "scratch-project", title: "Queued work",
        backend: "provider", provider_profile_id: "queued-provider", model: "model-a", metadata: {},
      }]});
      return;
    }
    if (path.endsWith("/chat/sessions/queued-session/messages")) {
      await route.fulfill({json: [{
        ...entity, id: "queued-prompt", engagement_id: "scratch-project", session_id: "queued-session",
        sequence: 1, role: "user", content: "Analyze the queued workload.", citations: [], metadata: {},
      }]});
      return;
    }
    if (path.endsWith("/chat/sessions/queued-session/pending-turn")) {
      await route.fulfill({json: cancelled ? null : {
        ...entity, id: "queued-turn", session_id: "queued-session", status: "queued",
        started_at: entity.created_at, queued_at: entity.created_at, admitted_at: null,
        queue_position: 3, capacity_lane: "direct", tool_call_ids: [], content: "", reasoning: "",
      }});
      return;
    }
    if (path.endsWith("/chat/turns/queued-turn/cancel") && request.method() === "POST") {
      cancelRequests += 1;
      cancelled = true;
      await route.fulfill({json: {
        ...entity, id: "queued-turn", session_id: "queued-session", status: "cancelled",
        queued_at: entity.created_at, queue_position: null, capacity_lane: "direct", tool_call_ids: [],
      }});
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=queued-session", "Workbench");
  await expect(page.getByText("Analyze the queued workload.", {exact: true})).toBeVisible();
  await expect(page.getByText("Waiting for Core capacity · position 3", {exact: true})).toBeVisible();
  await page.reload();
  await expect(page.getByText("Waiting for Core capacity · position 3", {exact: true})).toBeVisible();
  await page.getByRole("button", {name: "Stop response", exact: true}).click();
  await expect.poll(() => cancelRequests).toBe(1);
  await expect(page.getByText("Stopped", {exact: false})).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({page}).include(".chat-thread").analyze()).violations).toEqual([]);
});

reloadTest("assistant upgrade restores paused provider supervisor thinking and partial text after refresh", async ({ page }, testInfo) => {
  await installTruthfulCore(page);
  await page.context().route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{
        ...entity,
        id: "paused-supervisor",
        engagement_id: "scratch-project",
        title: "Paused supervisor",
        backend: "provider",
        provider_profile_id: "provider-thinking",
        model: "deepseek/deepseek-v4.1-flash",
        metadata: { allow_subagents: true },
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/paused-supervisor/messages")) {
      await route.fulfill({ json: [{
        ...entity,
        id: "resume-prompt",
        engagement_id: "scratch-project",
        session_id: "paused-supervisor",
        sequence: 1,
        role: "user",
        content: "Resume work on the active conversation goal now.",
        citations: [],
        metadata: {},
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/paused-supervisor/pending-turn")) {
      await route.fulfill({ json: {
        ...entity,
        id: "paused-turn",
        session_id: "paused-supervisor",
        started_at: entity.created_at,
        status: "waiting_callback",
        tool_call_ids: ["command-call"],
        content: "I checked admission state.\n\nI have dispatched the command.",
        reasoning: "Check the returned evidence before continuing.",
      } });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=paused-supervisor", "Workbench");
  const reply = page.locator(".chat-message.assistant").last();
  const work = reply.getByRole("region", { name: "Work summary" });
  // Collapsed, the paused turn previews only its newest update paragraph.
  const peek = work.locator(".work-peek");
  await expect(peek).toContainText("I have dispatched the command.", { timeout: 20_000 });
  await expect(peek.locator("small")).toHaveText("Update");
  await expect(work.getByText("I checked admission state.")).toBeHidden();
  await expect(work.getByText("Check the returned evidence before continuing.")).toBeHidden();
  const viewWork = work.locator(".work-header");
  await expect(viewWork).toHaveAttribute("aria-expanded", "false");
  const target = await viewWork.boundingBox();
  expectTouchTarget(target?.height, "Show work target height");
  expect(await page.locator("body").evaluate(body => body.scrollWidth <= body.clientWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath("provider-progress-compact.png") });
  const expectSavedWork = async () => {
    const rows = work.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li");
    // The thought came before the progress it led to.
    await expect(rows.nth(0)).toHaveClass(/work-thought/);
    await expect(rows.nth(0)).toContainText("Check the returned evidence before continuing.");
    await expect(rows.nth(1)).toHaveClass(/work-update/);
    await expect(rows.nth(1)).toContainText("I checked admission state.");
    await expect(rows.nth(1)).toContainText("I have dispatched the command.");
  };
  await viewWork.click();
  await expectSavedWork();

  await page.reload();
  await expect(peek).toContainText("I have dispatched the command.", { timeout: 20_000 });
  await expect(work.getByText("I checked admission state.")).toBeHidden();
  await work.locator(".work-header").click();
  await expectSavedWork();

  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const runtime = page.getByRole("combobox", { name: "Chat runtime", exact: true });
  await expect(runtime).toBeEnabled();
  await runtime.selectOption("harness");
  await expect(page.getByRole("combobox", { name: "Chat harness", exact: true })).toBeEnabled();
});

reloadTest("assistant upgrade keeps parent and subagent final answers clear of saved routing updates", async ({ page }) => {
  const sessions = [
    { id: "progress-parent", title: "Parent investigation", answer: "Parent conclusion: the evidence is ready." },
    { id: "progress-child", title: "Subagent investigation", answer: "Child conclusion: the banner is present." },
  ];
  const progress = "I am checking the evidence.\n\nI have dispatched the remaining work.";
  await installTruthfulCore(page);
  await page.context().route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: sessions.map((session, index) => ({
      ...entity, id: session.id, engagement_id: "scratch-project", title: session.title, backend: "provider",
      provider_profile_id: "provider-thinking", model: "deepseek/deepseek-v4.1-flash",
      parent_session_id: index ? "progress-parent" : null,
      metadata: index ? { subagent_id: "progress-subagent" } : {},
    })) });
    const session = sessions.find(item => path.endsWith(`/chat/sessions/${item.id}/messages`));
    if (session) return route.fulfill({ json: [
      { ...entity, id: `${session.id}-prompt`, engagement_id: "scratch-project", session_id: session.id, sequence: 1, role: "user", content: "Review the evidence.", citations: [], metadata: {} },
      { ...entity, id: `${session.id}-answer`, engagement_id: "scratch-project", session_id: session.id, sequence: 2, role: "assistant", content: `${progress}\n\n${session.answer}`, reasoning: "The evidence supports this conclusion.", citations: [], metadata: { progress_prefix_utf16_length: progress.length } },
    ] });
    if (sessions.some(item => path.endsWith(`/chat/sessions/${item.id}/pending-turn`))) return route.fulfill({ json: null });
    await route.fallback();
  });

  for (const session of sessions) {
    await openWorkspace(page, `/?view=chat&session=${session.id}`, "Workbench");
    const reply = page.locator(".chat-message.assistant").last();
    await expect(reply.locator(".chat-message-body > .assistant-markdown")).toContainText(session.answer, { timeout: 20_000 });
    await expect(reply.locator(".chat-message-body > .assistant-markdown")).not.toContainText("I am checking the evidence.");
    const work = reply.getByRole("region", { name: "Work summary" });
    await expect(work.getByText("I am checking the evidence.")).toBeHidden();
    await expect(work.locator(".work-header")).toContainText("1 thought · 1 update");
    await work.locator(".work-header").click();
    const update = work.locator(".work-row.work-update");
    await expect(update).toContainText("I am checking the evidence.");
    await expect(update).toContainText("I have dispatched the remaining work.");
    await expect(update).not.toContainText(session.answer);
    await expect(work.locator(".work-row.work-thought")).toContainText("The evidence supports this conclusion.");
    await reply.getByRole("button", { name: "Quote in composer" }).click();
    await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toHaveValue(`> ${session.answer}\n\n`);
    await page.reload();
    await expect(reply.locator(".chat-message-body > .assistant-markdown")).toContainText(session.answer, { timeout: 20_000 });
    await expect(work.getByText("I am checking the evidence.")).toBeHidden();
  }
});

reloadTest("assistant upgrade shows each saved running tool and its input on demand", async ({ page }) => {
  await installTruthfulCore(page);
  await page.context().route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{
      ...entity,
      id: "running-tools-session",
      engagement_id: "scratch-project",
      title: "Inspect the simulation corpus",
      backend: "provider",
      provider_profile_id: "provider-thinking",
      model: "deepseek/deepseek-v4.1-flash",
      metadata: {},
    }] });
    if (path.endsWith("/chat/sessions/running-tools-session/messages")) return route.fulfill({ json: [{
      ...entity,
      id: "running-tools-prompt",
      engagement_id: "scratch-project",
      session_id: "running-tools-session",
      sequence: 1,
      role: "user",
      content: "Inspect the simulation corpus.",
      citations: [],
      metadata: {},
    }] });
    if (path.endsWith("/chat/sessions/running-tools-session/pending-turn")) return route.fulfill({ json: {
      ...entity,
      id: "running-tools-turn",
      session_id: "running-tools-session",
      started_at: entity.created_at,
      status: "waiting_callback",
      tool_call_ids: ["completed-read", "running-command"],
      tool_calls: [
        { tool_call_id: "completed-read", capability: "tool_output.read", display_name: "Read tool output", status: "complete", arguments: { artifact_id: "previous-output" }, summary: "Read the previous output." },
        { tool_call_id: "running-command", capability: "ssh.simulation-host.run_command", display_name: "Command runtime", status: "running", arguments: { command: "python3 inspect.py --index corpus_index.json" }, summary: null },
      ],
      content: "",
      reasoning: "",
    } });
    await route.fallback();
  });

  const inspect = async () => {
    const ledger = page.getByRole("region", { name: "Work summary" });
    // Collapsed, the parked turn says what it waits for; the running call is named in its timeline.
    await expect(ledger.locator(".work-now")).toHaveText("Waiting for command results");
    await expect(ledger.locator(".work-counts-line")).toContainText("2 actions");
    await ledger.locator(".work-header").click();
    const timeline = ledger.getByRole("list", { name: "Work, oldest first" });
    const runningRow = timeline.locator(":scope > li").filter({ hasText: "Command on simulation-host" });
    const completedRow = timeline.locator(":scope > li").filter({ hasText: "Read tool output" });
    const running = runningRow.locator("details");
    const completed = completedRow.locator("details");
    await expect(runningRow).toHaveClass(/status-active/);
    await expect(running.locator("summary")).toContainText("running");
    await expect(completedRow).toHaveClass(/status-complete/);
    await expect(completed.locator("summary")).not.toContainText("running");
    await running.locator("summary").click();
    await expect(running).toHaveAttribute("open");
    await expect(running.getByText("python3 inspect.py --index corpus_index.json")).toBeVisible();
    await expect(completed).not.toHaveAttribute("open");
    await completed.locator("summary").click();
    await expect(completed.getByText("Read the previous output.")).toBeVisible();
    await running.locator("summary").click();
    await expect(running).not.toHaveAttribute("open");
    await expect(completed).toHaveAttribute("open");
    expect(await ledger.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
  };

  await openWorkspace(page, "/?view=chat&session=running-tools-session", "Workbench");
  await inspect();
  await page.reload();
  await inspect();
});

reloadTest("assistant upgrade replaces a callback wait when its turn finishes between polls", async ({ page }) => {
  let callbackComplete = false;
  await installTruthfulCore(page);
  await page.context().route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{
        ...entity,
        id: "callback-finished",
        engagement_id: "scratch-project",
        title: "Callback recovery",
        backend: "provider",
        provider_profile_id: "provider-thinking",
        model: "deepseek/deepseek-v4.1-flash",
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/callback-finished/messages")) {
      await route.fulfill({ json: [
        { ...entity, id: "callback-prompt", engagement_id: "scratch-project", session_id: "callback-finished", sequence: 1, role: "user", content: "Continue after the command.", citations: [], metadata: {} },
        ...(callbackComplete ? [{ ...entity, id: "callback-answer", engagement_id: "scratch-project", session_id: "callback-finished", sequence: 2, role: "assistant", content: "The command completed and I checked its result.", reasoning: "The returned evidence supports this answer.", citations: [], metadata: {} }] : []),
      ] });
      return;
    }
    if (path.endsWith("/chat/sessions/callback-finished/pending-turn")) {
      await route.fulfill({ json: callbackComplete ? null : {
        ...entity,
        id: "callback-turn",
        session_id: "callback-finished",
        started_at: entity.created_at,
        status: "waiting_callback",
        tool_call_ids: ["command-call"],
        content: "Waiting for the command output.",
        reasoning: "I will inspect the result before answering.",
      } });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=callback-finished", "Workbench");
  await expect(page.locator(".chat-message.assistant").last()).toContainText("Waiting for the command output.");
  callbackComplete = true;
  const reply = page.locator(".chat-message.assistant").last();
  await expect(reply).toContainText("The command completed and I checked its result.", { timeout: 10_000 });
  const work = reply.getByRole("region", { name: "Work summary" });
  await expect(work.locator(".work-header")).toContainText("Thought");
  await work.locator(".work-header").click();
  await expect(work.locator(".work-row.work-thought")).toContainText("The returned evidence supports this answer.");
  // The answer replaced the wait; the wait's progress is not left behind as work.
  await expect(work.locator(".work-row.work-update")).toHaveCount(0);
  await expect(page.getByText("Waiting for command results")).toHaveCount(0);
});

test("assistant upgrade provider thinking stays collapsed and out of the reply", async ({ page }) => {
  const provider = {
    ...entity,
    id: "provider-thinking",
    name: "Thinking provider",
    provider_type: "openrouter",
    endpoint: "https://openrouter.ai/api/v1",
    enabled: true,
    is_local: false,
    secret_ref: "env:OPENROUTER_API_KEY",
    model_allowlist: ["deepseek/deepseek-v4-flash"],
    capabilities: { streaming: true },
    privacy: { local_only: false, permits_sensitive_data: false },
    metadata: { default_model: "deepseek/deepseek-v4-flash" },
  };
  await installTruthfulCore(page);
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [provider] });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && route.request().method() === "POST") {
      await route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["deepseek/deepseek-v4-flash"] } });
      return;
    }
    // Sending first checks the provider credential is available on the host.
    if (path.endsWith(`/credentials/${encodeURIComponent(provider.secret_ref)}/status`)) {
      await route.fulfill({ json: { reference: provider.secret_ref, persistence: "environment", available: true, state: "available" } });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "started", provider_id: "provider-thinking", model: "deepseek/deepseek-v4-flash", session_id: "session-thinking", turn_id: "turn-thinking" })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "reasoning_delta", provider_id: "provider-thinking", model: "deepseek/deepseek-v4-flash", delta: "Private chain of thought.\n\nSecond reasoning paragraph." })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "delta", provider_id: "provider-thinking", model: "deepseek/deepseek-v4-flash", delta: "FLASH_OK" })}\n\n`));
          controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "done", turn_id: "turn-thinking", session_id: "session-thinking", provider_id: "provider-thinking", model: "deepseek/deepseek-v4-flash", message: { role: "assistant", content: "FLASH_OK", reasoning: "Private chain of thought.\n\nSecond reasoning paragraph." }, usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 }, elapsed_ms: 8240, approval_wait_ms: 1400, finish_reason: "stop", citations: [] })}\n\n`));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("provider");
  await page.getByRole("combobox", { name: "Chat provider" }).selectOption(provider.id);
  await page.getByRole("button", { name: "Close assistant settings" }).click();
  await page.getByRole("textbox", { name: "Message the analyst assistant" }).fill("Reply with FLASH_OK.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  const reply = page.locator(".chat-message.assistant").last();
  await expect(reply).toContainText("FLASH_OK");
  const work = reply.getByRole("region", { name: "Work summary" });
  const header = work.locator(".work-header");
  await expect(header).toContainText("Thought for 8s");
  await expect(header).toHaveAttribute("aria-expanded", "false");
  await expect(work.getByText("Private chain of thought.")).toHaveCount(0);
  await expect(reply.locator(".chat-message-body > .assistant-markdown")).toHaveText("FLASH_OK");
  // Work stays above the answer after the turn ends.
  expect(await work.evaluate(element => Boolean(element.compareDocumentPosition(element.closest(".chat-message")!.querySelector(".chat-message-body > .assistant-markdown")!) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  await header.click();
  const thinking = work.locator(".work-row.work-thought");
  await expect(thinking).toContainText("Private chain of thought.");
  const reasoningParagraphs = thinking.locator(".assistant-markdown p");
  await expect(reasoningParagraphs).toHaveCount(2);
  const paragraphGap = await reasoningParagraphs.evaluateAll((paragraphs) => {
    const first = paragraphs[0].getBoundingClientRect();
    const second = paragraphs[1].getBoundingClientRect();
    return second.top - first.bottom;
  });
  expect(paragraphGap).toBeLessThanOrEqual(20);
  const usage = reply.locator(".chat-message-usage");
  await expect(usage.locator("summary")).toHaveText("5 tokens · 8.2s");
  await usage.locator("summary").click();
  await expect(usage).toContainText("8.2s elapsed · 1.4s waiting for approval");
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

test("assistant upgrade names a provider turn that thinks without answering and retries final synthesis", async ({ page }) => {
  const provider = {
    ...entity,
    id: "provider-thinking-only",
    name: "Thinking provider",
    provider_type: "openrouter",
    endpoint: "https://openrouter.ai/api/v1",
    enabled: true,
    is_local: false,
    secret_ref: "env:OPENROUTER_API_KEY",
    model_allowlist: ["deepseek/deepseek-v4-flash"],
    capabilities: { streaming: true },
    privacy: { local_only: false, permits_sensitive_data: false },
    metadata: { default_model: "deepseek/deepseek-v4-flash" },
  };
  await installTruthfulCore(page);
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [{
        ...entity,
        id: "session-thinking-only",
        engagement_id: "scratch-project",
        title: "Reasoning recovery",
        backend: "provider",
        provider_profile_id: provider.id,
        harness_profile_id: null,
        harness_session_id: null,
        model: "deepseek/deepseek-v4-flash",
        metadata: { tools_enabled: true },
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/session-thinking-only/messages")) {
      await route.fulfill({ json: [{
        ...entity,
        id: "user-thinking-only",
        engagement_id: "scratch-project",
        session_id: "session-thinking-only",
        sequence: 1,
        role: "user",
        content: "Reply with FLASH_OK.",
        citations: [],
        metadata: {},
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/session-thinking-only/pending-turn")) {
      await route.fulfill({ json: {
        ...entity,
        id: "turn-thinking-only",
        session_id: "session-thinking-only",
        started_at: entity.created_at,
        status: "failed",
        tool_call_ids: [],
        error: "Provider returned no operator-facing answer after bounded recovery.",
      } });
      return;
    }
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [provider] });
      return;
    }
    if (path.endsWith(`/providers/${provider.id}/health`) && route.request().method() === "POST") {
      await route.fulfill({ json: { provider_id: provider.id, healthy: true, models: ["deepseek/deepseek-v4-flash"] } });
      return;
    }
    // Sending first checks the provider credential is available on the host.
    if (path.endsWith(`/credentials/${encodeURIComponent(provider.secret_ref)}/status`)) {
      await route.fulfill({ json: { reference: provider.secret_ref, persistence: "environment", available: true, state: "available" } });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    const calls = { completion: 0, resume: 0 };
    (globalThis as typeof globalThis & { __finalAnswerCalls?: typeof calls }).__finalAnswerCalls = calls;
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      const isCompletion = url.endsWith("/chat/completions");
      const isResume = url.endsWith("/chat/turns/turn-thinking-only/resume");
      if (!isCompletion && !isResume) return nativeFetch(input, init);
      if (isCompletion) calls.completion += 1;
      if (isResume) calls.resume += 1;
      const encoder = new TextEncoder();
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          if (isCompletion) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "started", provider_id: "provider-thinking-only", model: "deepseek/deepseek-v4-flash", session_id: "session-thinking-only", turn_id: "turn-thinking-only" })}\n\n`));
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "reasoning_delta", provider_id: "provider-thinking-only", model: "deepseek/deepseek-v4-flash", delta: "The read is bounded, so run it first." })}\n\n`));
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "reasoning_delta", provider_id: "provider-thinking-only", model: "deepseek/deepseek-v4-flash", delta: "\n\nThe budget ran out before the answer." })}\n\n`));
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "error", code: "provider_final_answer_missing", feature: "providers", retryable: true, detail: "Provider returned no operator-facing answer after bounded recovery." })}\n\n`));
          } else {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "delta", provider_id: "provider-thinking-only", model: "deepseek/deepseek-v4-flash", delta: "FLASH_OK" })}\n\n`));
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: "done", turn_id: "turn-thinking-only", session_id: "session-thinking-only", provider_id: "provider-thinking-only", model: "deepseek/deepseek-v4-flash", message: { role: "assistant", content: "FLASH_OK", reasoning: "The read is bounded, so run it first.\n\nThe budget ran out before the answer." }, usage: { input_tokens: 6, output_tokens: 4, total_tokens: 10 }, finish_reason: "stop", citations: [] })}\n\n`));
          }
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("provider");
  await page.getByRole("combobox", { name: "Chat provider" }).selectOption(provider.id);
  await page.getByRole("button", { name: "Close assistant settings" }).click();
  await page.getByRole("textbox", { name: "Message the analyst assistant" }).fill("Reply with FLASH_OK.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  const reply = page.locator(".chat-message.assistant").last();
  // A turn that thought and did not write is unfinished, not broken: nothing
  // was lost, so it reads as a status with one way forward, not an error.
  const unfinished = page.getByRole("status").filter({ hasText: "The model stopped without finishing this reply." });
  await expect(unfinished).toBeVisible();
  await expect(unfinished).toContainText("Everything it did is saved");
  await expect(page.getByRole("button", { name: "Reload conversation" })).toHaveCount(0);
  const work = reply.getByRole("region", { name: "Work summary" });
  await expect(work.locator(".work-header")).toContainText("Failed");
  await work.locator(".work-header").click();
  const thinking = work.getByRole("list", { name: "Work, oldest first" });
  // Every step's thinking is kept, in the order the model had it.
  await expect(thinking).toContainText("The read is bounded, so run it first.");
  await expect(thinking).toContainText("The budget ran out before the answer.");
  expect((await thinking.innerText()).indexOf("The read is bounded")).toBeLessThan((await thinking.innerText()).indexOf("The budget ran out"));
  await page.getByRole("button", { name: "Finish the answer" }).click();
  await expect(reply.locator(".chat-message-body > .assistant-markdown")).toHaveText("FLASH_OK");
  await expect(page.getByRole("button", { name: "Finish the answer" })).toHaveCount(0);
  expect(await page.evaluate(() => (globalThis as typeof globalThis & { __finalAnswerCalls?: { completion: number; resume: number } }).__finalAnswerCalls)).toEqual({ completion: 1, resume: 1 });
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

test("assistant upgrade provider lifecycle hooks recover without operator actions", async ({ page }) => {
  const provider = {
    ...entity,
    id: "provider-hooks",
    name: "Hook provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["model-1"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "model-1" },
  };
  const session = {
    ...entity,
    id: "session-hook",
    engagement_id: "scratch-project",
    title: "Interrupted hook",
    backend: "provider",
    provider_profile_id: provider.id,
    model: "model-1",
    metadata: { message_count: 1 },
  };
  let recoveryBlocked = true;
  let turnRevision = 3;
  let hookStatus = "interrupted";
  let reconcileAttempts = 0;
  await installTruthfulCore(page);
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    if (path.endsWith("/providers") && method === "GET") {
      await route.fulfill({ json: [provider] });
      return;
    }
    if (path.endsWith("/chat-sessions") && method === "GET") {
      await route.fulfill({ json: [session] });
      return;
    }
    if (path.endsWith("/chat/sessions/session-hook/messages")) {
      await route.fulfill({ json: [{
        ...entity,
        id: "message-user",
        engagement_id: "scratch-project",
        session_id: "session-hook",
        sequence: 1,
        role: "user",
        content: "Audit this turn",
        citations: [],
        usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
      }] });
      return;
    }
    if (path.endsWith("/chat/sessions/session-hook/pending-turn")) {
      await route.fulfill({ json: {
        id: "turn-hook",
        session_id: "session-hook",
        revision: turnRevision,
        status: "interrupted",
        tool_call_ids: [],
        error: "Core restarted before the hook outcome was known.",
        recovery_blocked: recoveryBlocked,
        unresolved_tool_call_ids: [],
        unresolved_hook_execution_ids: recoveryBlocked ? ["hook-run-1"] : [],
      } });
      return;
    }
    if (path.endsWith("/chat/turns/turn-hook/hooks")) {
      await route.fulfill({ json: [{
        id: "hook-run-1",
        hook_id: "audit",
        event_name: "chat.turn.started",
        status: hookStatus,
        side_effects: "external",
        started_at: entity.created_at,
        completed_at: entity.updated_at,
        late_outcome_status: hookStatus === "interrupted" ? "failed" : null,
        late_outcome_exit_code: hookStatus === "interrupted" ? 2 : null,
        reconciliation: recoveryBlocked ? null : { outcome: "complete", detail: "Verified the external audit write." },
      }] });
      return;
    }
    if (path.endsWith("/hooks") && !path.includes("/chat/") && method === "GET") {
      await route.fulfill({ json: [{
        id: "audit",
        source: "project",
        path: "/workspace/.agents/hooks/audit",
        manifest: {
          version: 1,
          name: "Audit lifecycle",
          description: "Record turn outcomes",
          events: ["chat.turn.started"],
          command: ["run.sh"],
          timeout_seconds: 10,
          side_effects: "external",
          failure_policy: "continue",
        },
        manifest_sha256: "a".repeat(64),
        executable_sha256: "b".repeat(64),
      }] });
      return;
    }
    if (path.endsWith("/chat/turns/turn-hook/reconcile-hook") && method === "POST") {
      reconcileAttempts += 1;
      if (reconcileAttempts === 1) {
        turnRevision += 1;
        await route.fulfill({ status: 409, json: { detail: "interrupted response changed; reload before reconciling" } });
        return;
      }
      recoveryBlocked = false;
      turnRevision += 1;
      hookStatus = "reconciled";
      await route.fulfill({ json: {
        id: "turn-hook",
        session_id: "session-hook",
        revision: turnRevision,
        status: "interrupted",
        tool_call_ids: [],
        error: "Core restarted before the hook outcome was known.",
        recovery_blocked: false,
        unresolved_tool_call_ids: [],
        unresolved_hook_execution_ids: [],
      } });
      return;
    }
    if (path.endsWith("/chat/turns/turn-hook/resume") && method === "POST") {
      await route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: `data: ${JSON.stringify({ type: "done", turn_id: "turn-hook", session_id: "session-hook", provider_id: provider.id, model: "model-1", message: { role: "assistant", content: "Resumed after hook confirmation" }, usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 }, finish_reason: "stop", citations: [] })}\n\n`,
      });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=session-hook", "Workbench");
  await expect(page.getByText("Core is recovering this response automatically. Recorded receipts will be adopted; uncertain effects will not be replayed.")).toBeVisible();
  await expect(page.getByText("Later process exit: failed (code 2). Effects may be partial; verify before continuing.")).toBeVisible();
  await expect(page.getByPlaceholder("Operator verification note")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Confirm completed" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Mark failed" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Resume response" })).toHaveCount(0);
  expect(reconcileAttempts).toBe(0);
});

test("assistant settings expose provider metadata and harness model options", async ({ page }, testInfo) => {
  let harnessSessionsCompleted = false;
  let releaseHarnessSessions!: () => void;
  const harnessSessionsGate = new Promise<void>((resolve) => { releaseHarnessSessions = resolve; });
  const harnesses = [{
    ...entity,
    id: "harness-grok-options",
    name: "Grok ACP",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "grok",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "grok-4.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
    capabilities: {
      models: ["grok-4.6", "grok-4.5"],
      model_options: [
        {
          model: "grok-4.6",
          reasoning_efforts: [
            { id: "xhigh", label: "Extra high", description: "Maximum reasoning depth." },
            { id: "high", label: "High", description: "Thorough reasoning." },
            { id: "medium", label: "Medium", description: "Balanced reasoning." },
            { id: "low", label: "Low", description: "Light reasoning." },
          ],
          default_reasoning_effort: "high",
          service_tiers: [],
          default_service_tier: null,
        },
        {
          model: "grok-4.5",
          reasoning_efforts: [
            { id: "high", label: "High", description: null },
            { id: "medium", label: "Medium", description: null },
            { id: "low", label: "Low", description: null },
          ],
          default_reasoning_effort: "high",
          service_tiers: [],
          default_service_tier: null,
        },
      ],
      checked_at: entity.updated_at,
      harness_version: "1.0.5",
    },
  }, {
    ...entity,
    id: "harness-codex-options",
    name: "Codex",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "codex",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "gpt-5.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
    capabilities: {
      models: ["gpt-5.6"],
      model_options: [{
        model: "gpt-5.6",
        reasoning_efforts: [
          { id: "medium", label: "Medium", description: null },
          { id: "high", label: "High", description: null },
        ],
        default_reasoning_effort: "medium",
        service_tiers: [
          { id: "default", label: "Default", description: "Standard service tier." },
          { id: "fast", label: "Fast", description: "Priority service tier." },
        ],
        default_service_tier: "default",
      }],
      checked_at: entity.updated_at,
      harness_version: "0.149.0",
    },
  }];
  const openRouterProvider = {
    ...entity,
    id: "provider-openrouter-options",
    name: "OpenRouter",
    provider_type: "openrouter",
    endpoint: "https://openrouter.ai/api/v1",
    enabled: true,
    is_local: false,
    secret_ref: "vault:0123456789abcdef0123456789abcdef",
    model_allowlist: [],
    capabilities: { streaming: true },
    privacy: { local_only: false, permits_sensitive_data: false, residency: [] },
    metadata: {},
  };
  const providerModels = [
    "anthropic/claude-sonnet-4.5", "openai/gpt-5", "x-ai/grok-4.7",
    "deepseek/deepseek-flash", "google/gemini-pro", "meta/llama-4",
    "qwen/qwen3", "mistral/medium", "cohere/command-r",
  ];
  let providerProfileReads = 0;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/skills/catalog") && route.request().method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        project_root: "/workspace/.agents/skills",
        managed_root: "/var/lib/nebula/.agents/skills",
      }) });
      return;
    }
    if (path.endsWith("/skills") && route.request().method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([
        { name: "review", path: "/workspace/.agents/skills/review/SKILL.md", source: "project" },
        { name: "report", path: "/var/lib/nebula/.agents/skills/report/SKILL.md", source: "installed" },
      ]) });
      return;
    }
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([openRouterProvider]) });
      return;
    }
    if (path.endsWith(`/providers/${openRouterProvider.id}/capabilities/verify`) && route.request().method() === "POST") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        provider_id: openRouterProvider.id,
        provider_revision: openRouterProvider.revision + 1,
        verification: { model: "anthropic/claude-sonnet-4.5", status: "verified", checked_at: entity.updated_at, contract_version: "1" },
      }) });
      return;
    }
    // The profile read that follows verification carries allowed models only.
    if (path.endsWith(`/providers/${openRouterProvider.id}`) && route.request().method() === "GET") {
      providerProfileReads += 1;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        ...openRouterProvider,
        revision: openRouterProvider.revision + 1,
        capability_verifications: { "anthropic/claude-sonnet-4.5": { model: "anthropic/claude-sonnet-4.5", status: "verified", checked_at: entity.updated_at, contract_version: "1" } },
      }) });
      return;
    }
    if (path.endsWith(`/providers/${openRouterProvider.id}/health`) && route.request().method() === "POST") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        provider_id: openRouterProvider.id,
        healthy: true,
        models: providerModels,
        model_descriptors: [{
          id: "anthropic/claude-sonnet-4.5",
          name: "Claude Sonnet 4.5",
          description: "A capable model",
          canonical_slug: "anthropic/claude-sonnet-4.5",
          context_window: 200000,
          max_output_tokens: 32000,
          input_modalities: ["text", "image"],
          output_modalities: ["text"],
          supported_parameters: ["tools"],
          pricing: { prompt: "0.000003" },
        }],
        detail: "Account model catalog loaded; inference is not yet verified.",
      }) });
      return;
    }
    if (path.endsWith("/harness-sessions")) {
      await harnessSessionsGate;
      harnessSessionsCompleted = true;
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harnesses")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(harnesses) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const settingsButton = page.getByRole("button", { name: "Assistant settings", exact: true });
  await expect(page.getByRole("dialog", { name: "Assistant settings" })).toHaveCount(0);
  const triggerStyle = await settingsButton.evaluate((element) => {
    const style = getComputedStyle(element);
    return {
      borderWidths: [style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth],
      background: style.backgroundColor,
    };
  });
  expect(triggerStyle.borderWidths).toEqual(["0px", "0px", "0px", "0px"]);
  expect(triggerStyle.background).toBe("rgba(0, 0, 0, 0)");
  await settingsButton.click();
  const settingsDialog = page.getByRole("dialog", { name: "Assistant settings" });
  await expect(settingsDialog).toBeVisible();
  const expandedTriggerStyle = await settingsButton.evaluate((element) => {
    const style = getComputedStyle(element);
    return { background: style.backgroundColor, borderWidths: [style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth] };
  });
  expect(expandedTriggerStyle.background).toBe("rgba(0, 0, 0, 0)");
  expect(expandedTriggerStyle.borderWidths).toEqual(["0px", "0px", "0px", "0px"]);
  const settingsGeometry = await settingsDialog.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    const header = element.querySelector<HTMLElement>("header")!.getBoundingClientRect();
    const fields = element.querySelector<HTMLElement>(".chat-settings-fields")!;
    const firstControl = fields.querySelector<HTMLSelectElement>("select")!.getBoundingClientRect();
    return {
      width: bounds.width,
      left: bounds.left,
      right: bounds.right,
      top: bounds.top,
      bottom: bounds.bottom,
      headerHeight: header.height,
      columns: getComputedStyle(fields).gridTemplateColumns.split(" ").length,
      controlHeight: firstControl.height,
      coarsePointer: matchMedia("(hover: none), (pointer: coarse)").matches,
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
    };
  });
  expect(settingsGeometry.width).toBeLessThanOrEqual(721);
  expectTouchTarget(settingsGeometry.headerHeight);
  expect(settingsGeometry.headerHeight).toBeLessThanOrEqual(64);
  expect(settingsGeometry.columns).toBe(settingsGeometry.width >= 430 ? 2 : 1);
  expect(settingsGeometry.controlHeight).toBeGreaterThanOrEqual(43.5);
  expect(settingsGeometry.controlHeight).toBeLessThanOrEqual(44.5);
  expect(settingsGeometry.left).toBeGreaterThanOrEqual(0);
  expect(settingsGeometry.right).toBeLessThanOrEqual((page.viewportSize()?.width ?? 1440) + 1);
  expect(settingsGeometry.top).toBeGreaterThanOrEqual(0);
  expect(settingsGeometry.bottom).toBeLessThanOrEqual((page.viewportSize()?.height ?? 900) + 1);
  expect(settingsGeometry.scrollWidth).toBeLessThanOrEqual(settingsGeometry.clientWidth + 1);
  // Settings use the viewport rather than the remaining space above the composer.
  await expect(page.getByRole("dialog", { name: "Assistant settings" })).toBeInViewport({ ratio: 1 });
  expect((await new AxeBuilder({ page }).include("#assistant-settings-popover").analyze()).violations).toEqual([]);
  const providerModel = settingsDialog.getByRole("button", { name: /^Chat model:/ });
  await expect(providerModel).toContainText("Claude Sonnet 4.5");
  // Capability verification re-reads the profile; discovered models must survive it.
  await expect.poll(() => providerProfileReads).toBeGreaterThan(0);
  await expect(providerModel).toBeEnabled();
  await providerModel.click();
  const modelSearch = settingsDialog.getByRole("combobox", { name: "Search models" });
  await expect(modelSearch).toBeFocused();
  await modelSearch.fill("deepseek/deepseek-flash");
  await expect(settingsDialog.getByRole("listbox", { name: "Models" }).getByRole("option")).toHaveCount(1);
  const deepseekOption = settingsDialog.getByRole("option", { name: /deepseek\/deepseek-flash/ });
  await expect(deepseekOption).toBeVisible();
  const pickerGeometry = await deepseekOption.evaluate((element) => {
    const option = element.getBoundingClientRect();
    const dialog = element.closest<HTMLElement>("#assistant-settings-popover")!;
    const bounds = dialog.getBoundingClientRect();
    return { height: option.height, left: option.left, right: option.right, dialogLeft: bounds.left, dialogRight: bounds.right, scrollWidth: dialog.scrollWidth, clientWidth: dialog.clientWidth };
  });
  expect(pickerGeometry.height).toBeGreaterThanOrEqual(44);
  expect(pickerGeometry.left).toBeGreaterThanOrEqual(pickerGeometry.dialogLeft);
  expect(pickerGeometry.right).toBeLessThanOrEqual(pickerGeometry.dialogRight);
  expect(pickerGeometry.scrollWidth).toBeLessThanOrEqual(pickerGeometry.clientWidth + 1);
  await page.screenshot({ path: testInfo.outputPath("searchable-model-picker.png") });
  if (testInfo.project.name.startsWith("mobile")) {
    for (const width of [320, 430]) {
      await page.setViewportSize({ width, height: 844 });
      await expect(settingsDialog).toBeInViewport({ ratio: 1 });
      await expect(modelSearch).toBeVisible();
      expect(await settingsDialog.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    }
  }
  await modelSearch.press("Escape");
  await expect(settingsDialog.getByRole("listbox", { name: "Models" })).toHaveCount(0);
  await expect(providerModel).toContainText("Claude Sonnet 4.5");
  await expect(settingsDialog.getByText("text + image · tools advertised · 32,000 max output")).toBeVisible();
  await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("harness");
  expect(harnessSessionsCompleted).toBe(false);
  await page.getByRole("combobox", { name: "Chat harness", exact: true }).selectOption("harness-grok-options");
  releaseHarnessSessions();
  await expect.poll(() => settingsButton.evaluate((element) => getComputedStyle(element).backgroundColor)).toBe("rgba(0, 0, 0, 0)");
  await page.screenshot({ path: testInfo.outputPath("assistant-settings.png") });

  const model = page.getByRole("combobox", { name: "Chat harness model" });
  const effort = page.getByRole("combobox", { name: "Harness reasoning effort" });
  await expect(model).toHaveValue("grok-4.6");
  await expect(model.locator("option")).toHaveText(["Select model", "grok-4.6", "grok-4.5"]);
  await expect(effort).toHaveValue("high");
  await expect(effort.locator("option")).toHaveText(["Harness default", "Extra high", "High", "Medium", "Low"]);
  await expect(page.getByRole("combobox", { name: "Harness speed" })).toHaveCount(0);
  await effort.selectOption("xhigh");
  await expect(settingsDialog.locator(".provider-dialog-note[role=status]")).toHaveText("Effort updated. Applies to your next message.");
  await expect(effort).toHaveValue("xhigh");

  await page.getByRole("combobox", { name: "Chat harness", exact: true }).selectOption("harness-codex-options");
  await expect(model).toHaveValue("gpt-5.6");
  await expect(effort).toHaveValue("medium");
  await expect(page.getByRole("combobox", { name: "Harness speed" })).toHaveValue("default");
  await expect(page.getByRole("combobox", { name: "Harness speed" }).locator("option"))
    .toHaveText(["Harness default", "Default", "Fast"]);

  const setup = settingsDialog.getByRole("region", { name: "Assistant setup" });
  await expect(setup.getByRole("button")).toHaveCount(4);
  await expect(setup.getByRole("button", { name: /Assistant harnesses/ })).toContainText("2 enabled");
  await expect(setup.getByRole("button", { name: /MCP tools/ })).toContainText("None configured");
  await expect(setup.getByRole("button", { name: /Command runtime/ })).toBeVisible();
  await expect(setup.getByRole("button", { name: /Tool follow-up/ })).toBeVisible();
  await setup.getByRole("button", { name: /Assistant harnesses/ }).click();
  await expect(page.getByRole("dialog", { name: "Assistant settings" })).toHaveCount(0);
  const harnessLens = page.getByRole("dialog", { name: "Assistant harnesses" });
  await expect(harnessLens).toBeVisible();
  await harnessLens.getByRole("button", { name: "Done" }).click();
  await expect(settingsButton).toBeFocused();

  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);

  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings", exact: true }).click();
  await page.locator("details.settings-group > summary", { hasText: "Models" }).click();
  const sharedSkills = page.locator("#native-skill-settings");
  await expect(sharedSkills.getByRole("heading", { name: "Shared skills" })).toBeVisible();
  await expect(sharedSkills).toContainText("/workspace/.agents/skills");
  await expect(sharedSkills).toContainText("/var/lib/nebula/.agents/skills");
  await expect(sharedSkills).toContainText("review project");
  await expect(sharedSkills).toContainText("report installed");
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

reloadTest("assistant upgrade saved harness chat switches to provider only after Core saves the binding", async ({ page }, testInfo) => {
  test.skip(!["desktop", "compact", "mobile-chromium", "mobile-webkit"].includes(testInfo.project.name), "Covered by the runtime-switch browser matrix.");
  const provider = {
    ...entity, id: "provider-after-harness", name: "Local provider", provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true,
    model_allowlist: ["provider-model"], capabilities: {streaming: true},
    privacy: {local_only: true, permits_sensitive_data: true},
    metadata: {default_model: "provider-model"},
  };
  const harness = {
    ...entity, id: "harness-before-provider", name: "Local harness", kind: "codex_app_server",
    enabled: true, default_model: "harness-model", capabilities: {models: ["harness-model"]},
    privacy: {local_only: true, permits_sensitive_data: true},
  };
  let switched = false;
  let blocked = true;
  let submitted: Record<string, unknown> | undefined;
  const session = () => ({
    ...entity, revision: switched ? 2 : 1, id: "harness-provider-chat",
    engagement_id: "scratch-project", title: "Saved harness context",
    backend: switched ? "provider" : "harness",
    provider_profile_id: switched ? provider.id : null,
    harness_profile_id: switched ? null : harness.id,
    harness_session_id: switched ? null : "vendor-session",
    model: switched ? "provider-model" : "harness-model",
    metadata: {message_count: 1, assistant_config: {
      backend: switched ? "provider" : "harness", profile_id: switched ? provider.id : harness.id,
      model: switched ? "provider-model" : "harness-model", mcp_server_ids: [], hook_ids: [],
      tools_enabled: false, allow_subagents: false,
    }},
  });
  await page.context().route("**/api/v1/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (pathname.endsWith("/providers") && request.method() === "GET") return route.fulfill({json: [provider]});
    if (pathname.endsWith("/harnesses") && request.method() === "GET") return route.fulfill({json: [harness]});
    if (pathname.endsWith("/harness-sessions/vendor-session/activity")) return route.fulfill({json: {
      session_id: "vendor-session", session_status: "idle", busy: false, live: false,
      turn_id: null, turn_status: null, last_activity_at: entity.updated_at, detail: "Saved harness is idle.",
    }});
    if (pathname.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [session()]});
    if (pathname.endsWith("/chat-sessions/harness-provider-chat") && request.method() === "GET") return route.fulfill({json: session()});
    if (pathname.endsWith("/chat/sessions/harness-provider-chat/messages")) return route.fulfill({json: [{
      ...entity, id: "prior-harness-message", engagement_id: "scratch-project",
      session_id: "harness-provider-chat", sequence: 1, role: "user",
      content: "Earlier harness context", content_blocks: [], metadata: {},
    }]});
    if (pathname.endsWith("/chat/sessions/harness-provider-chat/pending-turn")) return route.fulfill({json: null});
    if (pathname.endsWith("/chat/sessions/harness-provider-chat/goal")) return route.fulfill({status: 404, json: {detail: "No goal"}});
    if (pathname.endsWith("/chat/sessions/harness-provider-chat/runtime-switch/preflight")) return route.fulfill({json: {
      session_id: "harness-provider-chat", session_revision: 1,
      current_provider_id: null, current_model: "harness-model",
      target_provider_id: provider.id, target_model: "provider-model",
      compatible: !blocked, reason_code: blocked ? "harness_not_idle" : null,
      reason: blocked ? "Wait for the active response before switching to a provider." : null,
      requires_compaction_confirmation: false, estimated_active_input_tokens: 50,
      target_context_window: 8000, target_input_tokens: 6000,
    }});
    if (pathname.endsWith("/chat-sessions/harness-provider-chat/assistant-config") && request.method() === "PATCH") {
      switched = true;
      return route.fulfill({json: {session_id: session().id, revision: session().revision, session: session(), settings: session().metadata.assistant_config}});
    }
    if (pathname.endsWith("/chat/completions") && request.method() === "POST") {
      submitted = request.postDataJSON() as Record<string, unknown>;
      return route.fulfill({contentType: "text/event-stream", body: `event: done\ndata: ${JSON.stringify({
        type: "done", session_id: "harness-provider-chat", turn_id: "provider-turn", provider_id: provider.id,
        model: "provider-model", message: {id: "provider-answer", role: "assistant", content: "Provider turn saved."},
        usage: {input_tokens: 5, output_tokens: 3, total_tokens: 8}, finish_reason: "stop", citations: [],
      })}\n\n`});
    }
    return route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=harness-provider-chat", "Workbench");
  await expect(page.getByText("Earlier harness context")).toBeVisible();
  await page.getByRole("button", {name: "Assistant settings", exact: true}).click();
  const settings = page.getByRole("dialog", {name: "Assistant settings"});
  const runtime = settings.getByRole("combobox", {name: "Chat runtime"});
  await expect(runtime).toHaveValue("harness");
  await runtime.selectOption("provider");
  expect(switched).toBe(false);
  await settings.getByRole("button", {name: "Save changes"}).click();
  await expect(settings.getByRole("alert")).toContainText("active response");
  await expect(runtime).toHaveValue("provider");
  expect(switched).toBe(false);
  blocked = false;
  await settings.getByRole("button", {name: "Save changes"}).click();
  await expect(settings.getByRole("status").filter({hasText: "Assistant settings saved"})).toBeVisible();
  await expect(runtime).toHaveValue("provider");
  expect(switched).toBe(true);
  expect((await new AxeBuilder({page}).include("#assistant-settings-popover").analyze()).violations).toEqual([]);
  await settings.getByRole("button", {name: "Close assistant settings"}).click();
  await page.getByRole("textbox", {name: "Message the analyst assistant"}).fill("Continue here");
  await page.getByRole("button", {name: "Send message", exact: true}).click();
  await expect(page.getByText("Provider turn saved.")).toBeVisible();
  expect(submitted).toMatchObject({backend: "provider", provider_id: provider.id, session_id: "harness-provider-chat"});
  await page.reload();
  await expect(page.getByText("Earlier harness context")).toBeVisible();
  await page.getByRole("button", {name: "Assistant settings", exact: true}).click();
  await expect(page.getByRole("combobox", {name: "Chat runtime"})).toHaveValue("provider");
  expect(await page.locator("body").evaluate(body => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

test("assistant upgrade provider model switch keeps the saved model until compaction is confirmed", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent provider-switch matrix.");
  const pageErrors: Error[] = [];
  page.on("pageerror", error => pageErrors.push(error));
  const provider = {
    ...entity,
    id: "provider-switch",
    name: "Switch provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["large-model", "small-model"],
    capabilities: { streaming: true },
    capability_verifications: {},
    privacy: { local_only: true, permits_sensitive_data: true, residency: [] },
    metadata: {
      default_model: "large-model",
      model_catalog_revision: "catalog-switch-1",
      model_descriptors: [
        { id: "large-model", name: "Large model", context_window: 128000, max_output_tokens: 8000 },
        { id: "small-model", name: "Small model", context_window: 8000, max_output_tokens: 2000 },
      ],
    },
  };
  let switched = false;
  let submitted: Record<string, unknown> | undefined;
  let applied: Record<string, unknown> | undefined;
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    const savedSession = {
      ...entity,
      revision: switched ? 2 : 1,
      id: "switch-chat",
      engagement_id: "scratch-project",
      title: "Model switch review",
      backend: "provider",
      provider_profile_id: provider.id,
      model: switched ? "small-model" : "large-model",
      metadata: {},
    };
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [savedSession]});
    if (path.endsWith("/chat-sessions/switch-chat") && request.method() === "GET") return route.fulfill({json: savedSession});
    if (path.endsWith("/chat/sessions/switch-chat/messages")) return route.fulfill({ json: [] });
    if (path.endsWith("/chat/sessions/switch-chat/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith("/chat/sessions/switch-chat/goal")) return route.fulfill({ status: 404, json: { detail: "No goal" } });
    if (path.endsWith("/chat/sessions/switch-chat/context")) return route.fulfill({ json: {
      owner_type: "chat_session", owner_id: "switch-chat", status: "not_needed",
      context_window: 128000, max_output_tokens: 8000, target_input_tokens: 90000,
      compacted_input_target: 72000, capacity_source: "model_catalog", capacity_estimated: false,
      metadata_revision: "catalog-switch-1", route_limits_required: false,
      route_limits_verified: false, estimated_input_tokens: 12000, compacted_through: 0,
      source_references: [], compaction_usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
      compaction_cost_usd: 0,
    } });
    if (path.endsWith("/chat/sessions/switch-chat/runtime-switch/preflight")) return route.fulfill({ json: {
      session_id: "switch-chat", session_revision: 1,
      current_provider_id: provider.id, current_model: "large-model",
      target_provider_id: provider.id, target_model: "small-model", compatible: true,
      requires_compaction_confirmation: true, confirmation_token: "c".repeat(64),
      reason: "Switching requires compaction.", estimated_active_input_tokens: 12000,
      target_context_window: 8000, target_input_tokens: 4500, target_max_output_tokens: 2000,
      metadata_revision: "catalog-switch-1",
    } });
    if (path.endsWith("/chat-sessions/switch-chat/assistant-config") && request.method() === "PATCH") {
      applied = request.postDataJSON() as Record<string, unknown>;
      switched = true;
      return route.fulfill({json: {
        session_id: savedSession.id, revision: 2,
        session: {...savedSession, revision: 2, model: "small-model"},
        settings: {backend: "provider", profile_id: provider.id, model: "small-model"},
      }});
    }
    if (path.endsWith("/chat/completions") && request.method() === "POST") {
      submitted = request.postDataJSON() as Record<string, unknown>;
      return route.fulfill({ contentType: "text/event-stream", body: `event: done\ndata: ${JSON.stringify({
        type: "done", session_id: "switch-chat", turn_id: "switch-turn", provider_id: provider.id,
        model: "small-model", message: { id: "switch-answer", role: "assistant", content: "Switched safely." },
        usage: { input_tokens: 10, output_tokens: 3, total_tokens: 13 }, finish_reason: "stop", citations: [],
      })}\n\n` });
    }
    return route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=switch-chat", "Workbench");
  await page.waitForTimeout(1_000);
  expect(pageErrors).toEqual([]);
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const model = page.getByRole("combobox", { name: "Chat model" });
  await expect(model).toHaveValue("large-model");
  await model.selectOption("small-model");
  await page.getByRole("button", {name: "Save changes"}).click();
  const firstConfirmation = page.getByRole("dialog", { name: "Switch model and compact context?" });
  await expect(firstConfirmation).toContainText("12,000");
  await expect(firstConfirmation).toContainText("4,500");
  await firstConfirmation.getByRole("button", { name: "Cancel" }).click();
  if (await page.getByRole("dialog", { name: "Assistant settings" }).count() === 0) {
    await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  }
  await expect(model).toHaveValue("small-model");
  expect(applied).toBeUndefined();

  await page.getByRole("button", {name: "Save changes"}).click();
  const confirmation = page.getByRole("dialog", { name: "Switch model and compact context?" });
  expect((await new AxeBuilder({ page }).include(".confirmation-dialog").analyze()).violations).toEqual([]);
  await confirmation.getByRole("button", { name: "Switch and compact" }).click();
  if (await page.getByRole("dialog", { name: "Assistant settings" }).count() === 0) {
    await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  }
  await expect(page.getByRole("status").filter({hasText: "Assistant settings saved"})).toBeVisible();
  await expect(model).toHaveValue("small-model");
  await page.getByRole("button", { name: "Close assistant settings" }).click();
  await page.getByPlaceholder("Ask about this project…").fill("Continue with the smaller model.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Switched safely.")).toBeVisible();
  // The confirmed switch is saved on the conversation, so the next turn uses
  // it whoever starts that turn; the message just carries the saved model.
  expect(applied).toMatchObject({settings: {profile_id: provider.id, model: "small-model"}, expected_revision: 1, confirmation_token: "c".repeat(64)});
  expect(submitted?.runtime_switch_confirmation).toBeUndefined();
  expect(submitted?.model).toBe("small-model");
});

test("assistant upgrade switching to an unverified model verifies it instead of refusing", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent provider-switch matrix.");
  const provider = {
    ...entity,
    id: "provider-verify",
    name: "Verify provider",
    provider_type: "openrouter",
    endpoint: "https://openrouter.ai/api/v1",
    enabled: true,
    is_local: false,
    secret_ref: "env:OPENROUTER_API_KEY",
    model_allowlist: ["verified-model", "fresh-model"],
    capabilities: { streaming: true, tool_calling: true },
    capability_verifications: {
      "verified-model": { model: "verified-model", status: "verified", contract_version: "required-tool-v1", checked_at: "2026-09-20T00:00:00Z" },
    },
    privacy: { local_only: false, permits_sensitive_data: true, residency: [] },
    metadata: {
      default_model: "verified-model",
      model_catalog_revision: "catalog-verify-1",
      model_descriptors: [
        { id: "verified-model", name: "Verified model", context_window: 128000, max_output_tokens: 8000 },
        { id: "fresh-model", name: "Fresh model", context_window: 128000, max_output_tokens: 8000 },
      ],
    },
  };
  let verified = false;
  let verifyCalls = 0;
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    const verifiedProfile = () => ({
      ...provider,
      revision: (provider.revision ?? 1) + 1,
      capability_verifications: {
        ...provider.capability_verifications,
        "fresh-model": { model: "fresh-model", status: "verified", contract_version: "required-tool-v1", checked_at: "2026-09-20T01:00:00Z" },
      },
    });
    if (path.endsWith("/capabilities/verify") && request.method() === "POST") {
      verifyCalls += 1;
      verified = true;
      return route.fulfill({ json: { provider_id: provider.id, model: "fresh-model", status: "verified" } });
    }
    if (path.endsWith(`/providers/${provider.id}`) && request.method() === "GET") {
      return route.fulfill({ json: verified ? verifiedProfile() : provider });
    }
    const savedSession = {
      ...entity,
      revision: 1,
      id: "verify-chat",
      engagement_id: "scratch-project",
      title: "Unverified model switch",
      backend: "provider",
      provider_profile_id: provider.id,
      model: "verified-model",
      metadata: { tools_enabled: true },
    };
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({json: [savedSession]});
    if (path.endsWith("/chat-sessions/verify-chat") && request.method() === "GET") return route.fulfill({json: savedSession});
    if (path.endsWith("/chat/sessions/verify-chat/messages")) return route.fulfill({ json: [] });
    if (path.endsWith("/chat/sessions/verify-chat/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith("/chat/sessions/verify-chat/goal")) return route.fulfill({ status: 404, json: { detail: "No goal" } });
    if (path.endsWith("/chat/sessions/verify-chat/context")) return route.fulfill({ json: {
      owner_type: "chat_session", owner_id: "verify-chat", status: "not_needed",
      context_window: 128000, max_output_tokens: 8000, target_input_tokens: 90000,
      compacted_input_target: 72000, capacity_source: "model_catalog", capacity_estimated: false,
      metadata_revision: "catalog-verify-1", route_limits_required: false,
      route_limits_verified: false, estimated_input_tokens: 1200, compacted_through: 0,
      source_references: [], compaction_usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
      compaction_cost_usd: 0,
    } });
    if (path.endsWith("/chat/sessions/verify-chat/runtime-switch/preflight")) {
      // Core refuses a model nothing has run tools against, and names why.
      if (!verified) return route.fulfill({ json: {
        session_id: "verify-chat", session_revision: 1,
        current_provider_id: provider.id, current_model: "verified-model",
        target_provider_id: provider.id, target_model: "fresh-model", compatible: false,
        requires_compaction_confirmation: false,
        reason: "The selected model is not verified for the tools enabled in this conversation.",
        reason_code: "model_not_tool_verified", estimated_active_input_tokens: 1200,
      } });
      return route.fulfill({ json: {
        session_id: "verify-chat", session_revision: 1,
        current_provider_id: provider.id, current_model: "verified-model",
        target_provider_id: provider.id, target_model: "fresh-model", compatible: true,
        requires_compaction_confirmation: false, estimated_active_input_tokens: 1200,
        target_context_window: 128000, target_input_tokens: 90000, target_max_output_tokens: 8000,
        metadata_revision: "catalog-verify-1",
      } });
    }
    if (path.endsWith("/chat-sessions/verify-chat/assistant-config") && request.method() === "PATCH") return route.fulfill({json: {
      session_id: savedSession.id, revision: 2,
      session: {...savedSession, revision: 2, model: "fresh-model"},
      settings: {backend: "provider", profile_id: provider.id, model: "fresh-model", tools_enabled: true},
    }});
    return route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=verify-chat", "Workbench");
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const model = page.getByRole("combobox", { name: "Chat model" });
  await expect(model).toHaveValue("verified-model");
  await model.selectOption("fresh-model");
  await page.getByRole("button", {name: "Save changes"}).click();
  // The switch lands rather than snapping back to the conversation's model.
  await expect(model).toHaveValue("fresh-model");
  await expect(page.getByRole("status").filter({ hasText: "Applies to your next message" })).toBeVisible();
  expect(verifyCalls).toBe(1);
});

test("assistant upgrade model and effort stay editable while a response runs", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent provider-switch matrix.");
  const pageErrors: Error[] = [];
  page.on("pageerror", error => pageErrors.push(error));
  const provider = {
    ...entity,
    id: "provider-live",
    name: "Live provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["large-model", "small-model"],
    capabilities: { streaming: true },
    capability_verifications: {},
    privacy: { local_only: true, permits_sensitive_data: true, residency: [] },
    metadata: { default_model: "large-model" },
  };
  let revision = 1;
  let model = "large-model";
  let effort: string | null = null;
  const session = () => ({
    ...entity, revision, id: "live-chat", engagement_id: "scratch-project",
    title: "Goal still running", backend: "provider", provider_profile_id: provider.id,
    model, metadata: { reasoning_effort: effort },
  });
  const preflights: Record<string, unknown>[] = [];
  const applies: Record<string, unknown>[] = [];
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") return route.fulfill({ json: [provider] });
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: [session()] });
    if (path.endsWith("/chat-sessions/live-chat") && request.method() === "GET") return route.fulfill({ json: session() });
    if (path.endsWith("/chat/sessions/live-chat/messages")) return route.fulfill({ json: [] });
    if (path.endsWith("/chat/sessions/live-chat/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith("/chat/sessions/live-chat/goal")) return route.fulfill({ status: 404, json: { detail: "No goal" } });
    if (path.endsWith("/chat/sessions/live-chat/state")) return route.fulfill({ json: {
      schema: "nebula.session-state/v1", session_id: "live-chat", revision: 1,
      turn_id: "live-turn", harness_turn_id: null, execution: "running", busy: true,
      detail: "Working on the goal.", connection: "connected", actions: ["check_status", "stop"],
      pending: [], decisions: [],
    } });
    if (path.endsWith("/chat/sessions/live-chat/runtime-switch/preflight")) {
      const body = request.postDataJSON() as Record<string, unknown>;
      preflights.push(body);
      if (body.expected_session_revision !== revision) return route.fulfill({ status: 409, json: { detail: "conversation changed; reload it before changing provider or model" } });
      return route.fulfill({ json: {
        session_id: "live-chat", session_revision: revision,
        current_provider_id: provider.id, current_model: model,
        target_provider_id: provider.id, target_model: "small-model", compatible: true,
        requires_compaction_confirmation: false, estimated_active_input_tokens: 900,
        target_context_window: 8000, target_input_tokens: 4500, target_max_output_tokens: 2000,
      } });
    }
    if (path.endsWith("/chat-sessions/live-chat/assistant-config") && request.method() === "PATCH") {
      const body = request.postDataJSON();
      applies.push(body);
      model = String(body.settings.model);
      effort = body.settings.reasoning_effort;
      revision += 1;
      return route.fulfill({json: {
        session_id: session().id, revision, session: session(),
        settings: {backend: "provider", profile_id: provider.id, ...body.settings},
      }});
    }
    return route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=live-chat", "Workbench");
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings" });
  await expect(settings).toContainText("The current response keeps its settings.");
  // The save reads the revision Core bumped when its next turn started.
  revision = 2;
  const modelPicker = page.getByRole("combobox", {name: "Chat model"});
  const effortPicker = page.getByRole("combobox", {name: "Reasoning effort"});
  await modelPicker.selectOption("small-model");
  await effortPicker.selectOption("high");
  expect(preflights).toHaveLength(0);
  expect(applies).toHaveLength(0);
  await settings.getByRole("button", {name: "Save changes"}).click();
  await expect(settings.getByRole("status").filter({hasText: "Assistant settings saved"})).toBeVisible();
  expect(preflights.map(body => body.expected_session_revision)).toEqual([2]);
  expect(applies).toEqual([expect.objectContaining({
    expected_revision: 2, settings: {profile_id: provider.id, model: "small-model", reasoning_effort: "high"},
  })]);
  await expect(modelPicker).toHaveValue("small-model");
  await expect(effortPicker).toHaveValue("high");
  expect(pageErrors).toEqual([]);
});

test("AI writing submits the visible supported model", async ({ page }, testInfo) => {
  const report = {
    ...entity,
    id: "report-ai-model",
    engagement_id: "scratch-project",
    title: "Tested report",
    status: "draft",
    executive_summary: "",
    finding_ids: [],
    observation_ids: [],
    note_transforms: [],
    artifact_ids: [],
    executive_summary_provenance: null,
    signed_off_by: null,
    signed_off_at: null,
    metadata: {},
  };
  const grokHarness = {
    ...entity,
    id: "harness-grok-writing",
    name: "grok",
    kind: "grok_acp",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "grok",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "grok-4.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
    capabilities: { models: ["grok-4.6"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0.5" },
  };
  let submittedModel = "";
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/reports") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([report]) });
      return;
    }
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([grokHarness]) });
      return;
    }
    if (path.endsWith("/writing/transform") && request.method() === "POST") {
      submittedModel = (request.postDataJSON() as { model: string }).model;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        content: "Generated executive summary.",
        provenance: {
          backend_kind: "harness",
          provider_profile_id: grokHarness.id,
          harness_profile_id: grokHarness.id,
          model: submittedModel,
          prompt_version: "writing-transform/v1",
          source_sha256: "a".repeat(64),
          instruction: "Draft a concise executive summary.",
          generated_at: entity.updated_at,
          provider_request_id: "turn-writing-model",
        },
        usage: { input_tokens: 20, output_tokens: 8, total_tokens: 28 },
      }) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/reports", "Reports");
  await page.getByRole("button", { name: "Draft executive summary with AI" }).click();
  const dialog = page.getByRole("dialog", { name: "Draft executive summary with AI" });
  await expect(dialog).toBeVisible();
  const model = dialog.getByRole("combobox", { name: "AI writing model" });
  await expect(model).toHaveValue("grok-4.6");
  await dialog.getByRole("button", { name: "Generate draft" }).click();
  await expect(dialog.getByRole("textbox", { name: "AI writing draft" })).toHaveValue("Generated executive summary.");
  expect(submittedModel).toBe(await model.inputValue());
  expect(submittedModel).toBe("grok-4.6");

  const geometry = await dialog.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    const actions = [...element.querySelectorAll<HTMLElement>("button")].filter((button) => getComputedStyle(button).display !== "none").map((button) => button.getBoundingClientRect().height);
    return { left: bounds.left, right: bounds.right, scrollWidth: element.scrollWidth, clientWidth: element.clientWidth, viewportWidth: innerWidth, actionHeights: actions };
  });
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  if (testInfo.project.name.startsWith("mobile-")) expect(geometry.actionHeights.every((height) => height >= 44)).toBe(true);
  const accessibility = await new AxeBuilder({ page }).include(".ai-writing-dialog").analyze();
  expect(accessibility.violations.filter((violation) => violation.id !== "aria-allowed-role")).toEqual([]);
});

test("oversized harness activity fails compactly without blocking mobile chat", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop" && !testInfo.project.name.startsWith("mobile-"), "Covered by permanent desktop and mobile browser projects.");
  const detail = [{
    type: "string_too_long",
    loc: ["response", "summary"],
    msg: "String should have at most 4000 characters",
    input: `chat · MCP grok/${"x".repeat(8_000)}`,
  }];
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "chat-verbose-activity",
        engagement_id: "scratch-project",
        title: "Verbose Grok activity",
        backend: "harness",
        harness_profile_id: "harness-verbose",
        harness_session_id: "session-verbose",
        model: "grok-build",
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-verbose-activity/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "assistant-verbose",
        engagement_id: "scratch-project",
        session_id: "chat-verbose-activity",
        sequence: 1,
        role: "assistant",
        content: "Earlier Grok response",
        citations: [],
        metadata: { harness_turn_id: "turn-verbose" },
      }]) });
      return;
    }
    if (path.endsWith("/harness-turns/turn-verbose/events")) {
      await route.fulfill({ status: 422, contentType: "application/json", headers: { "x-request-id": "req_verbose" }, body: JSON.stringify({ detail }) });
      return;
    }
    if (path.endsWith("/harness-turns/turn-verbose/interactions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-verbose-activity/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    if (path.endsWith("/harness-sessions/session-verbose/activity")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: "session-verbose",
        session_status: "idle",
        busy: false,
        live: true,
        turn_id: null,
        turn_status: null,
        turn_origin: null,
        started_at: null,
        last_activity_at: entity.updated_at,
        detail: "This harness session is idle.",
      }) });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=chat-verbose-activity", "Workbench");
  const notice = page.locator(".chat-panel .diagnostic-error-notice.compact");
  await expect(notice).toBeVisible();
  await expect(notice.locator("strong")).toHaveText("The supplied summary exceeded its validated length limit.");
  await expect(notice).not.toContainText("x".repeat(100));
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  const geometry = await notice.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    return {
      left: bounds.left,
      right: bounds.right,
      width: bounds.width,
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
      viewportWidth: innerWidth,
    };
  });
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  const accessibility = await new AxeBuilder({ page }).include(".diagnostic-error-notice.compact").analyze();
  expect(accessibility.violations).toEqual([]);
  const dismiss = notice.getByRole("button", { name: "Dismiss error" });
  const dismissBounds = await dismiss.boundingBox();
  expect(dismissBounds?.width).toBeGreaterThanOrEqual(44);
  expect(dismissBounds?.height).toBeGreaterThanOrEqual(44);
  await notice.locator("strong").click();
  await expect(notice).toBeHidden();
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
});

test("stabilization studio conversation keeps context and thinking readable", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium-small", "mobile-webkit-small"].includes(testInfo.project.name), "Focused Studio desktop and 320 px mobile checks.");
  const sessionId = "studio-preview";
  const turnId = "studio-turn";
  const objective = "Review completed tasks and prepare the next sprint with evidence from the release checklist, the tagged build, the open findings, and every outstanding handoff before deciding what can ship.";
  const startedAt = new Date(Date.now() - 90_000).toISOString();
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/harnesses")) return route.fulfill({ json: [{
      ...entity, id: "studio-harness", name: "Codex", kind: "codex_app_server",
      connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session",
      enabled: true, default_model: "gpt-6-sol", privacy: { local_only: true, permits_sensitive_data: true },
      capabilities: { models: ["gpt-6-sol"], checked_at: entity.updated_at, authentication_state: "verified" },
    }] });
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{
      ...entity, id: sessionId, engagement_id: "scratch-project", title: "Review the rollout plan",
      backend: "harness", harness_profile_id: "studio-harness", harness_session_id: "studio-harness-session",
      model: "gpt-6-sol", metadata: {},
    }] });
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) return route.fulfill({ json: [
      { ...entity, id: "studio-prompt", engagement_id: "scratch-project", session_id: sessionId,
        sequence: 1, role: "user", content: "Review completed tasks and prepare the next sprint.", citations: [], metadata: {} },
      { ...entity, id: "studio-reply", engagement_id: "scratch-project", session_id: sessionId,
        sequence: 2, role: "assistant", content: "The release plan is ready. I am checking the remaining tasks.",
        citations: [], metadata: { harness_turn_id: turnId } },
    ] });
    if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) return route.fulfill({ json: null });
    if (path.endsWith(`/chat/sessions/${sessionId}/state`)) return route.fulfill({ json: {
      schema: "nebula.session-state/v1", session_id: sessionId, revision: 1, turn_id: turnId,
      harness_turn_id: turnId, execution: "completed", busy: false, detail: "Response completed.",
      connection: "connected", actions: ["check_status"], pending: [], decisions: [],
    } });
    if (path.endsWith(`/chat/sessions/${sessionId}/subagents`)) return route.fulfill({ json: { session_id: sessionId, subagents: [
      { id: "studio-agent-1", name: "Check release notes", task: "Confirm the tagged version and changelog", status: "running",
        parent_session_id: sessionId, parent_turn_id: turnId, child_session_id: "studio-child-1", step_count: 4,
        recent_steps: [], approval: null, usage: { input_tokens: 1500, output_tokens: 300, total_tokens: 1800 },
        started_at: entity.created_at, finished_at: null, elapsed_seconds: 42, result: "", error: null, result_message_id: null },
      { id: "studio-agent-2", name: "Review task list", task: "Verify completed items", status: "completed",
        parent_session_id: sessionId, parent_turn_id: turnId, child_session_id: "studio-child-2", step_count: 6,
        recent_steps: [], approval: null, usage: { input_tokens: 2000, output_tokens: 500, total_tokens: 2500 },
        started_at: entity.created_at, finished_at: entity.updated_at, elapsed_seconds: 73, result: "Tasks reviewed.", error: null, result_message_id: null },
    ] } });
    if (path.endsWith("/harness-sessions/studio-harness-session/activity")) return route.fulfill({ json: {
      session_id: "studio-harness-session", session_status: "idle", busy: false, live: true,
      turn_id: turnId, turn_status: "complete", turn_origin: "chat", started_at: startedAt,
      last_activity_at: new Date().toISOString(), detail: "Harness is ready.",
      goal: { objective, status: "running",
        current_step: "Verify the release checklist", child_agents: 2 },
    } });
    if (path.endsWith(`/harness-turns/${turnId}/events`)) return route.fulfill({ json: {
      events: [
        ...Array.from({ length: 12 }, (_, index) => ({
          id: `studio-thinking-${index + 1}`, type: "item_upsert", schema_version: "nebula.harness-activity/v2",
          sequence: index + 1, vendor: "codex_app_server", harness_session_id: "studio-harness-session",
          harness_turn_id: turnId, item_id: `thinking-${index + 1}`, item_kind: "reasoning", item_status: "completed",
          title: "Reasoning", payload: { reasoning_summary_state: "available", reasoning_summary_text: `Reviewing checklist item ${index + 1}` },
          artifact_ids: [],
        })),
        { id: "studio-wait", type: "tool_started", schema_version: "nebula.harness-activity/v2", sequence: 13,
          vendor: "codex_app_server", harness_session_id: "studio-harness-session", harness_turn_id: turnId,
          item_id: "wait-tool", item_kind: "tool", item_status: "running", title: "chat · MCP nebula/subagent.wait tool started",
          artifact_ids: [], payload: {} },
      ], next_sequence: 13,
    } });
    if (path.endsWith(`/harness-turns/${turnId}/interactions`)) return route.fulfill({ json: [] });
    await route.fallback();
  });

  await openWorkspace(page, `/?view=chat&session=${sessionId}`, "Workbench");
  await expect(page.getByText("Review the rollout plan", { exact: true }).first()).toBeVisible();
  await setTheme(page, "studio-dark");
  const thinking = page.locator(".chat-message.assistant").last().getByRole("region", { name: "Work summary" });
  await expect(thinking.locator(".work-header")).toContainText("12 thoughts");
  if (testInfo.project.name === "desktop") {
    await expect(page.locator(".chat-studio-rail")).toBeVisible();
    const goalCard = page.getByRole("region", { name: "Goal" });
    await expect(goalCard).toContainText("Review completed tasks");
    expect(await goalCard.locator(".chat-studio-goal-summary").evaluate(element => ({
      clamp: getComputedStyle(element).webkitLineClamp,
      height: element.getBoundingClientRect().height,
    }))).toEqual({ clamp: "2", height: expect.any(Number) });
    expect(await goalCard.locator(".chat-studio-goal-summary").evaluate(element => element.getBoundingClientRect().height)).toBeLessThan(40);
    await goalCard.locator("summary", { hasText: "View full goal" }).click();
    await expect(goalCard.locator(".chat-studio-goal-details p").first()).toHaveText(objective);
    await expect(goalCard).toContainText("Current step: Verify the release checklist");
    await goalCard.locator("summary", { hasText: "View full goal" }).click();
    await expect(page.getByRole("region", { name: "Subagents" }).last()).toContainText("Check release notes");
  } else await expect(page.locator(".chat-studio-rail")).toBeHidden();
  await page.screenshot({ path: testInfo.outputPath("studio-conversation.png") });
  await thinking.locator(".work-header").click();
  // Every saved thought is kept in order; a long turn can be filtered to its thoughts.
  await expect(thinking.locator(".work-row.work-thought")).toHaveCount(12);
  await expect(thinking.locator(".work-row.work-thought").first()).toContainText("Reviewing checklist item 1");
  await expect(thinking.getByText("Reviewing checklist item 12", { exact: true })).toBeVisible();
  const thoughtsFilter = thinking.getByRole("group", { name: "Show" }).getByRole("button", { name: "Thoughts 12" });
  await thoughtsFilter.click();
  await expect(thoughtsFilter).toHaveAttribute("aria-pressed", "true");
  await expect(thinking.locator(".work-row.work-action")).toHaveCount(0);
  await expect(thinking.locator(".work-row.work-thought")).toHaveCount(12);
  await expect.poll(() => thinking.locator(".work-header").evaluate(element => {
    const viewport = element.closest(".chat-scroll")?.getBoundingClientRect();
    const summary = element.getBoundingClientRect();
    return Boolean(viewport && summary.top >= viewport.top - 1 && summary.bottom <= viewport.bottom + 1);
  })).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("studio-thinking.png") });
  for (const [theme, canvas] of [["zero-dark", "#0b111a"], ["dark", "#0b111a"]] as const) {
    await setTheme(page, theme);
    const colors = await page.evaluate(() => {
      const style = getComputedStyle(document.documentElement);
      return [style.getPropertyValue("--canvas").trim(), style.getPropertyValue("--text").trim()];
    });
    expect(colors[0]).toBe(canvas);
    expect(colors[1]).not.toBe("");
    await expect.poll(() => page.locator(".chat-composer").evaluate(element => getComputedStyle(element).backgroundColor))
      .toBe("rgb(28, 42, 57)");
    await page.screenshot({ path: testInfo.outputPath(`studio-${theme}.png`) });
  }
  await setTheme(page, "zero-dark");
  if (testInfo.project.name === "desktop") await page.getByRole("button", { name: "Enter focus mode" }).click();
  else {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
  }
  await expect(page.locator(".sessions-page.chat-focus")).toBeVisible();
  await expect(page.locator(".chat-studio-rail")).toBeHidden();
  await expect(page.locator(".app-shell > .side-nav, .app-shell > .mobile-companion-nav")).toBeHidden();
  await expect(page.locator(".sessions-page.chat-focus > .session-toolbar")).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Exit focus mode" })).toBeFocused();
  const focusBounds = await page.locator(".sessions-page.chat-focus").evaluate(element => {
    const rect = element.getBoundingClientRect();
    return { left: rect.left, right: innerWidth - rect.right, top: rect.top, bottom: innerHeight - rect.bottom };
  });
  expect(Object.values(focusBounds).every(value => Math.abs(value) <= 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("studio-focus.png") });
  await page.getByRole("button", { name: "Exit focus mode" }).click();
  await expect(page.locator(".sessions-page.chat-focus")).toHaveCount(0);
  if (testInfo.project.name === "desktop") await expect(page.locator(".chat-studio-rail")).toBeVisible();
  await expect(page.getByRole("button", { name: testInfo.project.name === "desktop" ? "Enter focus mode" : "More workbench views" })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".chat-studio").analyze()).violations).toEqual([]);
});

test("activity ledger groups repeated work into a compact operator receipt", async ({ page }, testInfo) => {
  test.skip(!["desktop", "compact", "narrow"].includes(testInfo.project.name) && !testInfo.project.name.startsWith("mobile-"), "Covered by permanent desktop and mobile browser projects.");
  const turnId = "turn-activity-ledger";
  let activityLoads = 0;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "chat-activity-ledger",
        engagement_id: "scratch-project",
        title: "Activity ledger",
        backend: "harness",
        harness_profile_id: "harness-activity-ledger",
        harness_session_id: "session-activity-ledger",
        model: "security-model",
        metadata: {},
      }]) });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-activity-ledger/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "assistant-activity-ledger",
        engagement_id: "scratch-project",
        session_id: "chat-activity-ledger",
        sequence: 1,
        role: "assistant",
        content: "All bounded records were saved.",
        citations: [],
        metadata: { harness_turn_id: turnId },
      }]) });
      return;
    }
    if (path.endsWith(`/harness-turns/${turnId}/events`)) {
      activityLoads += 1;
      const events = Array.from({ length: 36 }, (_, index) => ({
        id: `activity-${index + 1}`,
        type: "item_upsert",
        schema_version: "nebula.harness-activity/v2",
        sequence: index + 1,
        vendor: "codex_app_server",
        harness_session_id: "session-activity-ledger",
        harness_turn_id: turnId,
        item_id: `tool-${index + 1}`,
        item_kind: "tool",
        item_status: "completed",
        title: "item upsert",
        summary: `Saved bounded record ${index + 1}.`,
        occurred_at: new Date(Date.UTC(2026, 7, 26, 12, 0, index)).toISOString(),
        artifact_ids: [],
        payload: { record: index + 1 },
      }));
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ events, next_sequence: 36 }) });
      return;
    }
    if (path.endsWith(`/harness-turns/${turnId}/interactions`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    if (path.endsWith("/harness-sessions/session-activity-ledger/activity")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: "session-activity-ledger",
        session_status: "idle",
        busy: false,
        live: true,
        turn_id: turnId,
        turn_status: "complete",
        turn_origin: "chat",
        started_at: "2026-08-26T12:00:00Z",
        last_activity_at: "2026-08-26T12:00:35Z",
        detail: "Harness is ready.",
      }) });
      return;
    }
    if (path.endsWith("/chat/sessions/chat-activity-ledger/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=chat-activity-ledger", "Workbench");
  const ledger = page.getByRole("region", { name: "Work summary" });
  await expect(ledger.getByText(/36 actions/).first()).toBeVisible();
  expect(activityLoads).toBe(1);
  // A finished turn settles into a one-line receipt: no live peek, counts line or body.
  await expect(ledger.locator(".work-peek, .work-counts-line, .work-body")).toHaveCount(0);
  const showActivity = ledger.locator(".work-header");
  await expect(showActivity).toHaveAttribute("aria-expanded", "false");
  if (testInfo.project.name.startsWith("mobile-") || testInfo.project.name === "narrow") {
    const bounds = await showActivity.boundingBox();
    expectTouchTarget(bounds?.height);
  }
  const geometry = await ledger.evaluate((element) => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    viewportWidth: innerWidth,
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
    footerPaddingInline: Number.parseFloat(getComputedStyle(element.querySelector(".work-header")!).paddingLeft),
  }));
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewportWidth + 1);
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  expect(geometry.footerPaddingInline).toBeGreaterThanOrEqual(12);
  const accessibility = await new AxeBuilder({ page }).include(".work-block").analyze();
  expect(accessibility.violations).toEqual([]);
  await showActivity.scrollIntoViewIfNeeded();
  const chatScrollBefore = await page.locator(".chat-scroll").evaluate(element => element.scrollTop);
  await showActivity.click();
  await expect(ledger.getByText(/36 actions/).first()).toBeVisible();
  await expect(ledger).not.toContainText("item upsert");
  await expect(showActivity).toHaveAttribute("aria-expanded", "true");
  const audit = ledger.getByRole("list", { name: "Work, oldest first" });
  await expect(audit.locator(":scope > li")).toHaveCount(36);
  // A finished turn's timeline is part of the one transcript scroll, not a nested scroller.
  const auditGeometry = await audit.evaluate(element => ({ height: element.clientHeight, scrollHeight: element.scrollHeight, overflow: getComputedStyle(element).overflowY }));
  expect(auditGeometry.scrollHeight).toBe(auditGeometry.height);
  expect(auditGeometry.overflow).toBe("visible");
  expect(await page.locator(".chat-scroll").evaluate(element => element.scrollTop)).toBeGreaterThanOrEqual(chatScrollBefore - 2);
  const firstAction = audit.locator(":scope > li").first();
  const latestAction = audit.locator(":scope > li").last();
  expect(await firstAction.innerText()).toContain("Saved bounded record 1.");
  expect(await latestAction.innerText()).toContain("Saved bounded record 36.");
  await firstAction.scrollIntoViewIfNeeded();
  await expect(firstAction).toBeInViewport();
  await latestAction.scrollIntoViewIfNeeded();
  await expect(latestAction).toBeInViewport();
  const bodyPadding = await ledger.locator(".work-body").evaluate(element => [getComputedStyle(element).paddingLeft, getComputedStyle(element).paddingRight].map(Number.parseFloat));
  expect(Math.min(...bodyPadding)).toBeGreaterThanOrEqual(12);
  expect(activityLoads).toBe(1);
});

test("native assistant tools use the shared activity ledger", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "One desktop stream proves the native-provider adapter; responsive ledger behavior is covered separately.");
  const provider = {
    ...entity,
    id: "provider-native-ledger",
    name: "Native ledger provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["native-ledger-model"],
    capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true },
    metadata: { default_model: "native-ledger-model" },
  };
  let replayDurableReceipt = false;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([provider]) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(replayDurableReceipt ? [{
        ...entity,
        id: "native-ledger-session",
        engagement_id: "scratch-project",
        title: "Review the saved evidence.",
        backend: "provider",
        provider_profile_id: provider.id,
        model: "native-ledger-model",
        metadata: {},
      }] : []) });
      return;
    }
    if (path.endsWith("/chat/sessions/native-ledger-session/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([
        { ...entity, id: "native-ledger-user", engagement_id: "scratch-project", session_id: "native-ledger-session", sequence: 1, role: "user", content: "Review the saved evidence.", citations: [], metadata: {} },
        { ...entity, id: "native-ledger-assistant", engagement_id: "scratch-project", session_id: "native-ledger-session", sequence: 2, role: "assistant", content: "Evidence review complete.", citations: [], metadata: { tool_results: [{ tool_call_id: "native-tool-1", capability: "Search evidence", status: "complete", summary: "Found two relevant evidence records.", evidence_ids: ["evidence-ledger"], result_artifact_id: null }] } },
      ]) });
      return;
    }
    if (path.endsWith("/chat/sessions/native-ledger-session/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const frames = [
        { type: "started", provider_id: "provider-native-ledger", model: "native-ledger-model", session_id: "native-ledger-session", turn_id: "native-ledger-turn" },
        { type: "tool_started", turn_id: "native-ledger-turn", tool_call_id: "native-tool-1", capability: "Search evidence", arguments: { query: "TLS" }, step: 1 },
        { type: "tool_completed", turn_id: "native-ledger-turn", tool_call_id: "native-tool-1", capability: "Search evidence", status: "complete", summary: "Found two relevant evidence records.", evidence_ids: ["evidence-ledger"], artifacts: [], receipt: { matches: 2 }, step: 1 },
        { type: "done", provider_id: "provider-native-ledger", model: "native-ledger-model", session_id: "native-ledger-session", turn_id: "native-ledger-turn", message: { id: "native-ledger-assistant", role: "assistant", content: "Evidence review complete." }, usage: { input_tokens: 4, output_tokens: 5, total_tokens: 9 }, finish_reason: "stop", citations: [] },
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          frames.slice(0, 2).forEach((frame) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`)));
          (globalThis as typeof globalThis & { __finishNativeTool?: () => void }).__finishNativeTool = () => {
            frames.slice(2).forEach((frame) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`)));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          };
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Review the saved evidence.");
  await page.getByRole("button", { name: "Send message" }).click();
  const ledger = page.getByRole("region", { name: "Work summary" });
  await expect(ledger.locator(".work-header")).toContainText("Running");
  await expect(ledger.locator(".work-now")).toContainText("Search evidence");
  await ledger.locator(".work-header").click();
  const liveRow = ledger.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li.work-action");
  const liveTool = liveRow.locator("details.work-action-details");
  await expect(liveRow).toHaveClass(/status-active/);
  await expect(liveTool.locator(":scope > summary")).toContainText("running");
  await liveTool.locator(":scope > summary").click();
  await expect(liveTool).toContainText('"query": "TLS"');
  await page.evaluate(() => (globalThis as typeof globalThis & { __finishNativeTool?: () => void }).__finishNativeTool?.());
  await expect(ledger.getByText(/1 action/).first()).toBeVisible();
  await expect(ledger.locator(".work-header")).toContainText("Worked");
  await expect(liveRow).toHaveClass(/status-complete/);
  await expect(liveTool.locator(":scope > summary")).not.toContainText("running");
  await expect(ledger.getByText("Found two relevant evidence records.")).toBeVisible();
  await expect(ledger.getByRole("link", { name: /Evidence evidence/ })).toHaveAttribute("href", "/evidence?id=evidence-ledger");

  replayDurableReceipt = true;
  await page.goto("/?view=chat&session=native-ledger-session");
  const restoredLedger = page.getByRole("region", { name: "Work summary" });
  await expect(restoredLedger.getByText(/1 action/).first()).toBeVisible();
  await expect(restoredLedger).not.toContainText("item upsert");
  await restoredLedger.locator(".work-header").click();
  await expect(restoredLedger.getByText("Search evidence", { exact: true })).toBeVisible();
});

test("GUI parity subagent Stop follows Core's stoppable flag", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium-small", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent desktop and mobile parity projects.");
  const turnId = "turn-subagent-stop";
  const stops: string[] = [];
  const task = (sequence: number, itemId: string, title: string, status: string, payload: Record<string, unknown>) => ({
    id: `subagent-${sequence}`, type: "item_upsert", schema_version: "nebula.harness-activity/v2", sequence,
    vendor: "claude_agent_sdk", harness_session_id: "session-subagent-stop", harness_turn_id: turnId,
    item_id: itemId, item_kind: "subagent", item_status: status, title,
    occurred_at: new Date(Date.UTC(2026, 10, 15, 12, 0, sequence)).toISOString(), artifact_ids: [], payload,
  });
  // Core's events (harnesses._claude_task_event and the stop route's record).
  const events = [
    task(1, "t-stream", "Scan hosts", "running", { task_id: "t-stream", stoppable: true }),
    task(2, "t-stream", "Scan hosts", "streaming", { task_id: "t-stream", last_tool_name: "Bash", stoppable: true }),
    task(3, "t-queued", "Queued helper", "queued", { task_id: "t-queued", patch: { status: "pending" }, stoppable: true }),
    task(4, "t-stopped", "Stopped helper", "running", { task_id: "t-stopped", stoppable: true }),
    task(5, "t-stopped", "Stopped helper", "cancelled", { task_id: "t-stopped" }),
    task(6, "t-done", "Finished helper", "completed", { task_id: "t-done", stoppable: false }),
  ];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/harnesses") && request.method() === "GET") return route.fulfill({ json: [{
      ...entity, id: "harness-subagent-stop", name: "Claude harness", kind: "claude_agent_sdk", connection_mode: "spawn",
      transport: "stdio", executable: "claude", endpoint: null, auth_mode: "existing_session", secret_ref: null,
      default_model: "claude-model", enabled: true, privacy: { local_only: true, permits_sensitive_data: true },
      native_capabilities: { workspace_access: "write", shell: true, subagents: true },
      capabilities: { models: ["claude-model"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0", subagent_activity: true, subagent_control: true },
    }] });
    if (path.endsWith("/chat-sessions")) return route.fulfill({ json: [{
      ...entity, id: "chat-subagent-stop", engagement_id: "scratch-project", title: "Subagent stop",
      backend: "harness", harness_profile_id: "harness-subagent-stop", harness_session_id: "session-subagent-stop",
      model: "claude-model", metadata: {},
    }] });
    if (path.endsWith("/chat/sessions/chat-subagent-stop/messages")) return route.fulfill({ json: [{
      ...entity, id: "assistant-subagent-stop", engagement_id: "scratch-project", session_id: "chat-subagent-stop",
      sequence: 1, role: "assistant", content: "Delegated the scan.", citations: [], metadata: { harness_turn_id: turnId },
    }] });
    if (path.endsWith("/chat/sessions/chat-subagent-stop/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith(`/harness-turns/${turnId}/events`)) return route.fulfill({ json: { events, next_sequence: events.length } });
    if (path.endsWith(`/harness-turns/${turnId}/interactions`)) return route.fulfill({ json: [] });
    if (path.endsWith("/harness-sessions/session-subagent-stop/activity")) return route.fulfill({ json: {
      session_id: "session-subagent-stop", session_status: "running", busy: true, live: true, turn_id: turnId,
      turn_status: "running", turn_origin: "chat", started_at: entity.updated_at, last_activity_at: entity.updated_at,
      detail: "The harness is working.",
    } });
    if (path.endsWith(`/harness-turns/${turnId}/tasks/t-stream/stop`) && request.method() === "POST") {
      stops.push(path);
      return route.fulfill({ json: { status: "stopping" } });
    }
    if (path.includes(`/harness-turns/${turnId}/tasks/`)) {
      stops.push(path);
      return route.fulfill({ status: 409, json: { detail: "unexpected stop" } });
    }
    return route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=chat-subagent-stop", "Workbench");
  const ledger = page.getByRole("region", { name: "Work summary" }).first();
  await ledger.locator(".work-header").click();
  const entry = (title: string) => ledger.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li details").filter({ has: page.locator("summary", { hasText: title }) });
  for (const title of ["Scan hosts", "Queued helper", "Stopped helper", "Finished helper"]) {
    await entry(title).locator(":scope > summary").click();
  }
  // Streaming and queued tasks are stoppable in Core; stopped and finished ones are not.
  await expect(entry("Scan hosts").getByRole("button", { name: "Stop subagent" })).toBeVisible();
  await expect(entry("Queued helper").getByRole("button", { name: "Stop subagent" })).toBeVisible();
  await expect(entry("Stopped helper").getByRole("button", { name: "Stop subagent" })).toHaveCount(0);
  await expect(entry("Finished helper").getByRole("button", { name: "Stop subagent" })).toHaveCount(0);
  const stop = entry("Scan hosts").getByRole("button", { name: "Stop subagent" });
  if (testInfo.project.name.startsWith("mobile-")) expectTouchTarget((await stop.boundingBox())?.height, "Stop subagent height");
  await stop.click();
  await expect.poll(() => stops).toEqual([`/api/v1/harness-turns/${turnId}/tasks/t-stream/stop`]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("subagent-stop.png") });
});

test("GUI parity artifact inspector pages search matches and long-line reads with Core's cursors", async ({ page }, testInfo) => {
  test.skip(!["desktop", "mobile-chromium-small", "mobile-webkit"].includes(testInfo.project.name), "Covered by the permanent desktop and mobile parity projects.");
  const searches: unknown[] = [];
  const reads: unknown[] = [];
  const match = (line: number) => ({ artifact_id: "artifact-scan", filename: "scan.txt", line, context: [{ line, text: `open ${line}/tcp` }] });
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/chat-sessions") && request.method() === "GET") return route.fulfill({ json: [{
      ...entity, id: "chat-artifact-cursors", engagement_id: "scratch-project", title: "Artifact cursors",
      backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {},
    }] });
    if (path.endsWith("/chat/sessions/chat-artifact-cursors/messages")) return route.fulfill({ json: [
      { ...entity, id: "artifact-user", engagement_id: "scratch-project", session_id: "chat-artifact-cursors", sequence: 1, role: "user", content: "Scan the lab.", citations: [], metadata: {} },
      { ...entity, id: "artifact-assistant", engagement_id: "scratch-project", session_id: "chat-artifact-cursors", sequence: 2, role: "assistant", content: "Scan saved.", citations: [], metadata: { tool_results: [{ tool_call_id: "tool-scan", capability: "Run scan", status: "complete", summary: "Saved the scan output.", evidence_ids: [], result_artifact_id: "artifact-scan" }] } },
    ] });
    if (path.endsWith("/chat/sessions/chat-artifact-cursors/pending-turn")) return route.fulfill({ json: null });
    if (path.endsWith("/tool-calls/tool-scan/artifacts")) return route.fulfill({ json: [{
      id: "artifact-scan", sha256: "d".repeat(64), size: 90_000, filename: "scan.txt", media_type: "text/plain",
      metadata: { searchable: true },
    }] });
    if (path.endsWith("/tool-calls/tool-scan/output/search")) {
      const body = request.postDataJSON() as { query: string; cursor: string | null };
      searches.push(body);
      return route.fulfill({ json: body.cursor === "SEARCH-2"
        ? { matches: [match(41)], skipped: [], truncated: false, continuation_cursor: null }
        : { matches: [match(1), match(2)], skipped: [], truncated: true, continuation_cursor: "SEARCH-2" } });
    }
    if (path.endsWith("/artifacts/artifact-scan/output/read")) {
      const body = request.postDataJSON() as { starting_line?: number; continuation_cursor?: string };
      reads.push(body);
      // Core's _read_page: a page split inside line 2 names only a cursor.
      if (!body.continuation_cursor) return route.fulfill({ json: {
        artifact_id: "artifact-scan", filename: "scan.txt", searchable: true, starting_line: 1,
        lines: [{ line: 1, text: "head" }, { line: 2, text: "a".repeat(120), line_truncated: true }],
        truncated: true, continuation: { continuation_cursor: "READ-2" }, continuation_cursor: "READ-2",
      } });
      return route.fulfill({ json: {
        artifact_id: "artifact-scan", filename: "scan.txt", searchable: true, starting_line: 2,
        lines: [{ line: 2, text: "the rest of the long line" }, { line: 3, text: "tail" }],
        truncated: false, continuation: null, continuation_cursor: null,
      } });
    }
    return route.fallback();
  });

  await openWorkspace(page, "/?view=chat&session=chat-artifact-cursors", "Workbench");
  const ledger = page.getByRole("region", { name: "Work summary" }).first();
  await ledger.locator(".work-header").click();
  await ledger.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li details > summary", { hasText: "Run scan" }).click();
  await ledger.getByRole("button", { name: "Artifacts" }).click();
  const inspector = page.getByRole("dialog", { name: "Run scan artifacts" });
  await expect(inspector.getByText("scan.txt").first()).toBeVisible();

  await inspector.getByRole("textbox", { name: "Search all searchable artifacts" }).fill("open");
  await inspector.getByRole("button", { name: "Search", exact: true }).click();
  await expect(inspector.getByRole("button", { name: /^Read around line/ })).toHaveCount(2);
  // A changed input does not change the query a further page continues.
  await inspector.getByRole("textbox", { name: "Search all searchable artifacts" }).fill("closed");
  await inspector.getByRole("button", { name: "More matches" }).click();
  await expect(inspector.getByRole("button", { name: /^Read around line/ })).toHaveCount(3);
  await expect(inspector.getByRole("button", { name: "Read around line 41" })).toBeVisible();
  await expect(inspector.getByRole("button", { name: "More matches" })).toHaveCount(0);
  expect(searches).toEqual([
    expect.objectContaining({ query: "open", cursor: null }),
    expect.objectContaining({ query: "open", cursor: "SEARCH-2" }),
  ]);

  await inspector.getByRole("button", { name: "Read excerpt" }).click();
  const next = inspector.getByRole("button", { name: "Continue line 2" });
  await expect(next).toBeVisible();
  if (testInfo.project.name.startsWith("mobile-")) expectTouchTarget((await next.boundingBox())?.height, "Continue line height");
  await next.click();
  await expect(inspector.getByText("the rest of the long line", { exact: false })).toBeVisible();
  await expect(inspector.getByRole("button", { name: /^Continue line|^Read next lines/ })).toHaveCount(0);
  expect(reads).toEqual([{ starting_line: 1, line_count: 100 }, { line_count: 100, continuation_cursor: "READ-2" }]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".resource-dialog").analyze()).violations).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath("artifact-cursors.png") });
});

test("stabilization completed harness output keeps one continuous transcript scroll", async ({ page }, testInfo) => {
  test.skip(!["desktop", "compact"].includes(testInfo.project.name) && !testInfo.project.name.startsWith("mobile-"), "Covered by the permanent desktop and mobile harness projects.");
  const harnessSessionId = "c9745e80-3333-4444-8555-666677778888";
  const harnessTurnId = "c9745e80-4444-4555-8666-777788889999";
  const harnessCompleted = () => page.evaluate(() => (globalThis as typeof globalThis & {__harnessCompletionDone?: boolean}).__harnessCompletionDone === true);
  let finalHistoryReads = 0;
  let finalHistoryResponses = 0;
  let releaseFinalHistory!: () => void;
  const finalHistoryGate = new Promise<void>(resolve => { releaseFinalHistory = resolve; });
  let steeringBody: unknown;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat/sessions/chat-harness-completion/state")) {
      const completed = await harnessCompleted();
      await route.fulfill({json: {
        schema: "nebula.session-state/v1", session_id: "chat-harness-completion", revision: completed ? 2 : 1,
        turn_id: "chat-turn-completion", harness_turn_id: harnessTurnId, execution: completed ? "idle" : "running", busy: !completed,
        detail: completed ? "Verification completed successfully." : "A harness turn is currently running.",
        connection: "connected", actions: completed ? [] : ["stop", "steer"], pending: [], decisions: [],
      }});
      return;
    }
    if (path.endsWith(`/harness-turns/${harnessTurnId}/steer`)) {
      steeringBody = route.request().postDataJSON();
      await route.fulfill({ status: 204, body: "" });
      return;
    }
    if (path.endsWith("/harnesses/harness-completion/skills")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        name: "review",
        path: "/workspace/.agents/skills/review/SKILL.md",
        source: "project",
      }]) });
      return;
    }
    if (path.endsWith("/harnesses")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "harness-completion",
        name: "Codex harness",
        kind: "codex_app_server",
        connection_mode: "spawn",
        transport: "stdio",
        executable: "codex",
        endpoint: null,
        auth_mode: "existing_session",
        secret_ref: null,
        default_model: "gpt-5-codex",
        enabled: true,
        privacy: { local_only: true, permits_sensitive_data: true },
        native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
        capabilities: { models: ["gpt-5-codex"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0", live_command_output: true, planning_mode: true, goal_monitoring: true, skill_invocation: true, steering: true, interruption: true, modes: ["default", "plan"] },
      }]) });
      return;
    }
    if (path.endsWith(`/harness-sessions/${harnessSessionId}/activity`)) {
      const completed = await harnessCompleted();
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: harnessSessionId,
        session_status: completed ? "idle" : "running",
        busy: !completed,
        live: true,
        turn_id: harnessTurnId,
        turn_status: completed ? "complete" : "running",
        turn_origin: "chat",
        last_turn_id: completed ? harnessTurnId : null,
        last_turn_status: completed ? "complete" : null,
        last_turn_origin: completed ? "chat" : null,
        started_at: entity.created_at,
        last_activity_at: entity.updated_at,
        detail: completed ? "The harness turn completed." : "A harness turn is currently running.",
        plan: [
          { id: "inspect", title: "Inspect the current operator workflow", status: "completed" },
          { id: "implement", title: "Implement the expandable status rail", status: "in_progress" },
          { id: "verify", title: "Verify a deliberately long plan step remains readable without horizontal clipping on compact screens", status: "pending" },
        ],
      }) });
      return;
    }
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    // After the stream completes, Workbench reloads the durable transcript and turn activity.
    if (path.endsWith("/chat/sessions/chat-harness-completion/messages")) {
      const finalRead = await harnessCompleted();
      if (finalRead) { finalHistoryReads += 1; await finalHistoryGate; }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([
        { ...entity, id: "user-harness-completion", engagement_id: "scratch-project", session_id: "chat-harness-completion", sequence: 1, role: "user", content: "$review Run the verification.", citations: [], metadata: {} },
        { ...entity, id: "assistant-harness-completion", engagement_id: "scratch-project", session_id: "chat-harness-completion", sequence: 2, role: "assistant", content: "**Verification completed successfully.** The operator remains in control of the next action.\n\n".repeat(30), citations: [], metadata: { harness_turn_id: harnessTurnId } },
      ]) });
      if (finalRead) finalHistoryResponses += 1;
      return;
    }
    if (path.endsWith(`/harness-turns/${harnessTurnId}/events`)) {
      const base = { schema_version: "nebula.harness-activity/v1", vendor: "codex_app_server", harness_session_id: harnessSessionId, harness_turn_id: harnessTurnId, artifact_ids: [] };
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        events: [
          { ...base, id: "event-commentary", sequence: 1, type: "output_delta", item_id: "commentary-1", item_kind: "reasoning", item_status: "streaming", title: "Commentary", stream: "commentary", delta: "I found the verification path. I’m checking the production behavior before changing anything.", payload: {} },
          { ...base, id: "event-command-start", sequence: 2, type: "item_upsert", item_id: "command-1", item_kind: "command", item_status: "running", title: "Run verification", payload: { command: "npm test" } },
          { ...base, id: "event-command-output", sequence: 3, type: "output_delta", item_id: "command-1", item_kind: "command", item_status: "streaming", title: "Run verification", stream: "stdout", delta: "Completed command output stays available behind its disclosure without creating a second transcript scroll.\n".repeat(80), payload: {} },
          { ...base, id: "event-command-done", sequence: 4, type: "item_upsert", item_id: "command-1", item_kind: "command", item_status: "completed", title: "Run verification", summary: "Verification passed.", payload: { command: "npm test", exit_code: 0 } },
          { ...base, id: "event-thinking", sequence: 5, type: "item_upsert", item_id: "thinking-1", item_kind: "reasoning", item_status: "completed", title: "Reasoning", payload: {reasoning_summary_state: "available", reasoning_summary_text: "Retained thinking during an unchanged history refresh."} },
        ],
        next_sequence: 5,
      }) });
      return;
    }
    if (path.endsWith(`/harness-turns/${harnessTurnId}/interactions`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(({ harnessSessionId: session, harnessTurnId: turn }) => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      (globalThis as typeof globalThis & { __harnessTurnRequest?: unknown }).__harnessTurnRequest = JSON.parse(String(init?.body ?? "{}"));
      (globalThis as typeof globalThis & {__harnessCompletionDone?: boolean}).__harnessCompletionDone = false;
      const encoder = new TextEncoder();
      const output = "Completed command output stays available behind its disclosure without creating a second transcript scroll.\n".repeat(80);
      const streamingAnswer = "**Streaming Markdown is visible.** Inline `memcpy` is formatted before completion.\n\n```python\nprint('waiting for completion')\n";
      const answer = "**Verification completed successfully.** The operator remains in control of the next action.\n\n".repeat(30);
      const frames: unknown[] = [
        { type: "started", harness_profile_id: "harness-completion", harness_session_id: session, harness_turn_id: turn, model: "gpt-5-codex", session_id: "chat-harness-completion", turn_id: "chat-turn-completion" },
        { type: "status", harness_session_id: session, harness_turn_id: turn, payload: { phase: "command_runtime_session_created", detail: "The command runtime changed, so Nebula preserved the prior session and continued in a new session with the current runtime.", previous_session_id: "prior-runtime-session" } },
        { type: "message_delta", harness_session_id: session, harness_turn_id: turn, delta: streamingAnswer },
        { type: "output_delta", schema_version: "nebula.harness-activity/v1", sequence: 1, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "commentary-1", item_kind: "reasoning", item_status: "streaming", title: "Commentary", stream: "commentary", delta: "I found the verification path. I’m checking the production behavior before changing anything.", artifact_ids: [], payload: {} },
        { type: "item_upsert", schema_version: "nebula.harness-activity/v1", sequence: 2, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "command-1", item_kind: "command", item_status: "running", title: "Run verification", artifact_ids: [], payload: { command: "npm test" } },
        { type: "output_delta", schema_version: "nebula.harness-activity/v1", sequence: 3, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "command-1", item_kind: "command", item_status: "streaming", title: "Run verification", stream: "stdout", delta: output, artifact_ids: [], payload: {} },
        { type: "item_upsert", schema_version: "nebula.harness-activity/v1", sequence: 4, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "command-1", item_kind: "command", item_status: "completed", title: "Run verification", summary: "Verification passed.", artifact_ids: [], payload: { command: "npm test", exit_code: 0 } },
        { type: "item_upsert", schema_version: "nebula.harness-activity/v2", sequence: 5, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "thinking-1", item_kind: "reasoning", item_status: "completed", title: "Reasoning", artifact_ids: [], payload: {reasoning_summary_state: "available", reasoning_summary_text: "Retained thinking during an unchanged history refresh."} },
        { type: "completed", harness_session_id: session, harness_turn_id: turn, payload: {} },
        { type: "done", session_id: "chat-harness-completion", harness_profile_id: "harness-completion", harness_session_id: session, harness_turn_id: turn, model: "gpt-5-codex", message: { id: "assistant-harness-completion", role: "assistant", content: answer }, usage: { input_tokens: 4, output_tokens: 8, total_tokens: 12 }, finish_reason: "stop", citations: [] },
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          let index = 0;
          const enqueue = () => {
            const frame = frames[index++];
            if ((frame as {type?: string})?.type === "done") (globalThis as typeof globalThis & {__harnessCompletionDone?: boolean}).__harnessCompletionDone = true;
            if (frame) controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
            if (index >= frames.length) {
              controller.enqueue(encoder.encode("data: [DONE]\n\n"));
              controller.close();
              return;
            }
            if (index === 4) {
              const waitForStreamingAssertions = () => {
                if ((globalThis as typeof globalThis & {__releaseHarnessCompletion?: boolean}).__releaseHarnessCompletion) enqueue();
                else globalThis.setTimeout(waitForStreamingAssertions, 50);
              };
              waitForStreamingAssertions();
            } else globalThis.setTimeout(enqueue, index === 2 ? 800 : 80);
          };
          enqueue();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  }, { harnessSessionId, harnessTurnId });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await page.getByLabel("Chat harness mode", { exact: true }).selectOption("plan");
  const composer = page.getByPlaceholder("Ask about this project…");
  await expect(composer).toBeEnabled();
  await composer.fill("$rev");
  await expect(page.getByRole("listbox", { name: "Available skills" })).toBeVisible();
  await expect(page.getByRole("option", { name: /\$review/ })).toBeVisible();
  const autocompleteAccessibility = await new AxeBuilder({ page }).include(".chat-composer").analyze();
  expect(autocompleteAccessibility.violations).toEqual([]);
  await page.getByRole("option", { name: /\$review/ }).click();
  await expect(composer).toHaveValue("$review");
  await composer.fill("$review Run the verification.");
  await page.getByRole("button", { name: "Send message" }).click();
  const runtimeRollover = page.getByRole("status").filter({ hasText: "Command runtime updated" });
  await expect(runtimeRollover).toContainText("Harness is working");
  await expect(runtimeRollover).toContainText("preserved the prior session");
  await expect(runtimeRollover).toContainText("current command runtime");
  const streamingWork = page.getByRole("region", {name: "Work summary"});
  await expect(streamingWork).toContainText("I found the verification path.");
  await expect(streamingWork.locator(".work-header")).toContainText(/Running|Writing answer/);
  await streamingWork.locator(".work-header").click();
  const commentary = streamingWork.locator(".work-row.work-update").first();
  await expect(commentary).toContainText("I found the verification path. I’m checking the production behavior before changing anything.");
  await expect(commentary).toBeVisible();
  await streamingWork.locator(".work-header").click();
  await expect(streamingWork.locator(".work-header")).toHaveAttribute("aria-expanded", "false");
  const streamingMessage = page.locator(".chat-message.assistant").last();
  await expect(streamingMessage.locator(".assistant-markdown strong")).toHaveText("Streaming Markdown is visible.");
  await expect(streamingMessage.locator(".assistant-markdown code")).toHaveText("memcpy");
  await expect(streamingMessage.locator(".assistant-inert-fence")).toContainText("print('waiting for completion')");
  await expect(streamingMessage.getByRole("button", { name: /Review and run/ })).toHaveCount(0);
  await expect(page.getByText("Tool started", { exact: true })).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (globalThis as typeof globalThis & { __harnessTurnRequest?: { harness_mode?: string } }).__harnessTurnRequest?.harness_mode)).toBe("plan");
  expect(await page.evaluate(() => (globalThis as typeof globalThis & { __harnessTurnRequest?: { harness_skill?: unknown } }).__harnessTurnRequest?.harness_skill)).toEqual({
    name: "review",
    path: "/workspace/.agents/skills/review/SKILL.md",
  });
  const guidanceComposer = page.getByPlaceholder("Add guidance while the harness works…");
  await guidanceComposer.fill("Prioritize the TLS boundary and preserve exact output.");
  await page.getByRole("button", { name: "Guide current turn" }).click();
  await expect.poll(() => steeringBody).toEqual({ text: "Prioritize the TLS boundary and preserve exact output." });
  await expect(guidanceComposer).toHaveValue("");
  await expect(page.getByText("Guidance sent to the active harness turn.")).toBeVisible();
  const planToggle = page.getByRole("button", { name: "Expand plan steps, 1 of 3 completed" });
  await expect(planToggle).toBeVisible();
  await planToggle.click();
  const collapsePlan = page.getByRole("button", { name: "Collapse plan steps, 1 of 3 completed" });
  await expect(collapsePlan).toHaveAttribute("aria-expanded", "true");
  const planSteps = page.getByRole("list", { name: "Plan steps" });
  await expect(planSteps).toBeVisible();
  await expect(planSteps.getByText("Implement the expandable status rail")).toBeVisible();
  await expect(planSteps.getByText("In progress")).toBeVisible();
  const planGeometry = await page.locator(".harness-status-rail").evaluate((element) => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    width: element.getBoundingClientRect().width,
    viewportWidth: innerWidth,
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
    overflow: [...element.querySelectorAll<HTMLElement>("*")].filter(child => child.getBoundingClientRect().right > element.getBoundingClientRect().right + 1).map(child => ({tag: child.tagName, className: child.className, width: child.getBoundingClientRect().width, right: child.getBoundingClientRect().right, margin: getComputedStyle(child).margin, padding: getComputedStyle(child).padding})),
  }));
  expect(planGeometry.left).toBeGreaterThanOrEqual(0);
  expect(planGeometry.right).toBeLessThanOrEqual(planGeometry.viewportWidth + 1);
  expect(planGeometry.scrollWidth, JSON.stringify(planGeometry)).toBeLessThanOrEqual(planGeometry.clientWidth + 1);
  if ((page.viewportSize()?.width ?? 0) >= 1024) expect(planGeometry.width).toBeLessThanOrEqual(841);
  if (testInfo.project.name.startsWith("mobile-")) {
    const planToggleBounds = await collapsePlan.boundingBox();
    expectTouchTarget(planToggleBounds?.height);
  }
  const planAccessibility = await new AxeBuilder({ page }).include(".harness-status-rail").analyze();
  expect(planAccessibility.violations).toEqual([]);
  await planSteps.focus();
  await expect(planSteps).toBeFocused();
  await collapsePlan.click();
  await expect(page.getByRole("list", { name: "Plan steps" })).toHaveCount(0);
  await page.evaluate(() => {(globalThis as typeof globalThis & {__releaseHarnessCompletion?: boolean}).__releaseHarnessCompletion = true;});
  const ledger = page.getByRole("region", { name: "Work summary" });
  await expect(ledger.locator(".work-header")).toContainText("Worked", { timeout: 5_000 });
  try {
    await expect.poll(() => finalHistoryReads).toBe(2);
    await ledger.locator(".work-header").click();
    const thinking = ledger.locator(".work-row.work-thought").filter({hasText: "Retained thinking during an unchanged history refresh."});
    await expect(thinking).toContainText("Retained thinking during an unchanged history refresh.");
    await expect(thinking).toBeVisible();
    await ledger.evaluate(element => { (globalThis as typeof globalThis & {__expandedHarnessRow?: Element}).__expandedHarnessRow = element.closest(".chat-message")!; });
    releaseFinalHistory();
    await expect.poll(() => finalHistoryResponses).toBe(2);
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    expect(await ledger.evaluate(element => element.closest(".chat-message") === (globalThis as typeof globalThis & {__expandedHarnessRow?: Element}).__expandedHarnessRow)).toBe(true);
    await expect(ledger.locator(".work-header")).toHaveAttribute("aria-expanded", "true");
    await expect(ledger.locator(".work-toggle")).toHaveText("Hide work");
    await expect(thinking).toBeVisible();
    await expect(thinking).toContainText("Retained thinking during an unchanged history refresh.");
  } finally {
    releaseFinalHistory();
  }
  const activity = ledger.locator("details.work-action-details", { hasText: "Run verification" });
  await expect(activity).not.toHaveAttribute("open", "");
  await expect(ledger.locator(".work-row.work-action", { hasText: "Run verification" })).toHaveClass(/status-complete/);
  await expect(page.getByRole("button", { name: "Stop response" })).toHaveCount(0, { timeout: 5_000 });
  await expect(runtimeRollover).toHaveCount(0);
  await expect(page.getByText("Harness is working", {exact: true})).toHaveCount(0);
  const transcriptGeometry = await page.locator(".chat-message.assistant").last().evaluate((element) => {
    const markdown = element.querySelector<HTMLElement>(".assistant-markdown");
    return {
      width: element.getBoundingClientRect().width,
      marginBottom: Number.parseFloat(getComputedStyle(element).marginBottom),
      lineHeight: markdown ? Number.parseFloat(getComputedStyle(markdown).lineHeight) : 0,
    };
  });
  if ((page.viewportSize()?.width ?? 0) >= 1024) expect(transcriptGeometry.width).toBeGreaterThanOrEqual(800);
  // The Studio transcript uses 25px spacing, and 18px on phones.
  expect(transcriptGeometry.marginBottom).toBeGreaterThanOrEqual((page.viewportSize()?.width ?? 1440) <= 760 ? 18 : 25);
  expect(transcriptGeometry.lineHeight).toBeGreaterThanOrEqual(21);
  await activity.locator(":scope > summary").click();
  await expect(activity).toHaveAttribute("open", "");
  const chatScroll = page.locator(".chat-scroll");
  const commandOutput = activity.locator(".harness-output pre");
  await expect.poll(() => commandOutput.evaluate((element) => element.scrollHeight - element.clientHeight)).toBeLessThanOrEqual(2);
  await commandOutput.evaluate(element => element.scrollIntoView({block: "start"}));
  const visibleOutput = await commandOutput.evaluate(element => {
    const box = element.getBoundingClientRect(); const viewport = element.closest(".chat-scroll")!.getBoundingClientRect();
    return {x: Math.max(box.left, viewport.left) + 12, y: Math.max(box.top, viewport.top) + 12};
  });
  await page.mouse.move(visibleOutput.x, visibleOutput.y);
  const outerBefore = await chatScroll.evaluate((element) => element.scrollTop);
  if (!testInfo.project.name.startsWith("mobile-webkit")) {
    await page.mouse.wheel(0, 500);
    await expect.poll(() => chatScroll.evaluate((element) => element.scrollTop)).toBeGreaterThan(outerBefore + 2);
  }
  const completedMessage = page.locator(".chat-message.assistant").filter({ hasText: "Verification completed successfully" });
  await expect(completedMessage.locator(".assistant-markdown strong").first()).toHaveText("Verification completed successfully.");
  const forkAction = completedMessage.getByRole("button", { name: "Fork conversation here" });
  await expect(completedMessage.locator("header").getByRole("button", { name: "Fork conversation here" })).toHaveCount(0);
  await expect(forkAction.locator("xpath=..")).toHaveClass(/chat-message-actions/);
  // Saved messages keep Bookmark; operator context is no longer offered here.
  await expect(completedMessage.getByRole("button", { name: "Bookmark" })).toBeAttached();
  await expect(completedMessage.getByRole("button", { name: "Save as decision" })).toHaveCount(0);
  // A long article's center can lie behind fixed chrome even after scrolling.
  // Exercise the visible end of the answer where the operator reaches actions.
  await completedMessage.locator(".assistant-markdown p", { hasText: "Verification completed successfully" }).last().hover();
  await expect(completedMessage.locator(".chat-message-actions")).toHaveCSS("opacity", "1");
  await forkAction.scrollIntoViewIfNeeded();
  await expect(forkAction).toBeInViewport();
  if (testInfo.project.name.startsWith("mobile-")) {
    const bounds = await forkAction.boundingBox();
    expectTouchTarget(bounds?.width);
    expectTouchTarget(bounds?.height);
  } else {
    const actionWidths = await completedMessage.locator(".chat-message-actions > button").evaluateAll(buttons => buttons.map(button => button.getBoundingClientRect().width));
    expect(actionWidths.every(width => width <= 32)).toBe(true);
  }
});

test("completed harness output keeps live commentary in expandable work detail", async ({ page }, testInfo) => {
  const sessionId = "codex-commentary-session";
  const turnId = "codex-commentary-turn";
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/harnesses")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
        ...entity,
        id: "harness-codex-commentary",
        name: "Codex",
        kind: "codex_app_server",
        connection_mode: "spawn",
        transport: "stdio",
        executable: "codex",
        endpoint: null,
        auth_mode: "existing_session",
        secret_ref: null,
        default_model: "gpt-6-sol",
        enabled: true,
        privacy: { local_only: true, permits_sensitive_data: true },
        native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: false },
        capabilities: { models: ["gpt-6-sol"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "0.160.0", interruption: true },
      }]) });
      return;
    }
    if (path.endsWith(`/harness-sessions/${sessionId}/activity`)) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
        session_id: sessionId,
        session_status: "running",
        busy: true,
        live: true,
        turn_id: turnId,
        turn_status: "running",
        turn_origin: "chat",
        started_at: entity.created_at,
        last_activity_at: entity.updated_at,
        detail: "Codex is working.",
      }) });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript(({ session, turn }) => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const frames = [
        { type: "started", harness_profile_id: "harness-codex-commentary", harness_session_id: session, harness_turn_id: turn, model: "gpt-6-sol", session_id: "chat-codex-commentary", turn_id: "chat-turn-codex-commentary" },
        { type: "output_delta", schema_version: "nebula.harness-activity/v1", sequence: 1, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "commentary", item_kind: "reasoning", item_status: "streaming", title: "Commentary", stream: "commentary", delta: "I checked the adapter on `host.example.test`. The next step is to verify replay.\n\nThe remaining details are available in activity.", artifact_ids: [], payload: {} },
        { type: "item_upsert", schema_version: "nebula.harness-activity/v1", sequence: 2, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "private-reasoning", item_kind: "reasoning", item_status: "completed", title: "Reasoning", artifact_ids: [], payload: { reasoning_summary_state: "not_provided" } },
        { type: "tool_started", schema_version: "nebula.harness-activity/v1", sequence: 3, vendor: "codex_app_server", harness_session_id: session, harness_turn_id: turn, item_id: "tool-1", item_kind: "tool", item_status: "running", title: "Inspect workspace", artifact_ids: [], payload: {} },
        { type: "completed", harness_session_id: session, harness_turn_id: turn, payload: {} },
        { type: "done", session_id: "chat-codex-commentary", harness_profile_id: "harness-codex-commentary", harness_session_id: session, harness_turn_id: turn, model: "gpt-6-sol", message: { id: "assistant-codex-commentary", role: "assistant", content: "The workspace validation is complete." }, usage: { input_tokens: 4, output_tokens: 8, total_tokens: 12 }, finish_reason: "stop", citations: [] },
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          frames.slice(0, 3).forEach((frame) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`)));
          globalThis.setTimeout(() => {
            frames.slice(3).forEach((frame) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`)));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          }, 30_000);
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  }, { session: sessionId, turn: turnId });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("harness");
  await page.keyboard.press("Escape");
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Inspect the workspace and explain what you are doing");
  await page.getByRole("button", { name: "Send message" }).click();

  const ledger = page.getByRole("region", { name: "Work summary" });
  await expect(ledger).toBeVisible();
  const header = ledger.locator(".work-header");
  await expect(header).toContainText("Running");
  await ledger.scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath("current-run-hierarchy.png") });
  // Collapsed, the live turn says what it is doing now and previews its newest update paragraph.
  await expect(ledger.locator(".work-now")).toContainText("Writing an update");
  const peek = ledger.locator(".work-peek");
  await expect(peek.locator("small")).toHaveText("Update");
  await expect(peek).toContainText("The remaining details are available in activity.");
  await expect(peek).not.toContainText("I checked the adapter");
  await expect(ledger.locator(".work-counts-line")).toContainText("1 thought · 1 update");
  await expect(ledger.locator(".work-body")).toHaveCount(0);
  await header.click();
  await expect(header).toHaveAttribute("aria-expanded", "true");
  const rows = ledger.getByRole("list", { name: "Work, oldest first" }).locator(":scope > li");
  expect(await rows.evaluateAll(items => items.map(item => item.classList.contains("work-thought") ? "thought" : item.classList.contains("work-update") ? "update" : "action"))).toEqual(["update", "thought"]);
  // Codex kept this reasoning episode private; the row says so instead of hiding it.
  const privateThought = ledger.locator(".work-row.work-thought");
  await expect(privateThought.locator(".work-tag")).toHaveText("hidden");
  await expect(privateThought).toContainText("The model did not share its thinking text for this step.");
  const commentary = ledger.locator(".work-row.work-update");
  await expect(commentary).toContainText("I checked the adapter on host.example.test. The next step is to verify replay.");
  await expect(commentary.locator("code")).toHaveText("host.example.test");
  await expect(commentary).toContainText("The remaining details are available in activity.");
  await expect(commentary).toBeVisible();
  await expect(page.getByText("Tool started", { exact: true })).toHaveCount(0);
  const commentaryGeometry = await commentary.evaluate((element) => ({
    left: element.getBoundingClientRect().left,
    right: element.getBoundingClientRect().right,
    viewportWidth: innerWidth,
    scrollWidth: element.scrollWidth,
    clientWidth: element.clientWidth,
  }));
  expect(commentaryGeometry.left).toBeGreaterThanOrEqual(0);
  expect(commentaryGeometry.right).toBeLessThanOrEqual(commentaryGeometry.viewportWidth + 1);
  expect(commentaryGeometry.scrollWidth).toBeLessThanOrEqual(commentaryGeometry.clientWidth + 1);
  expect((await new AxeBuilder({ page }).include(".work-block").analyze()).violations).toEqual([]);
});

test("the workbench expands to the full viewport with compact chrome and completed harness output geometry", async ({ page }) => {
  await setInitialZeroDark(page);
  await openWorkspace(page, "/?view=chat", "Workbench");

  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  if (mobile) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
  } else {
    await page.getByRole("button", { name: "Enter focus mode" }).click();
  }
  const workbench = page.locator(".sessions-page.full-screen");
  await expect(workbench).toBeVisible();
  const geometry = await workbench.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return {
      position: getComputedStyle(element).position,
      top: rect.top,
      left: rect.left,
      right: window.innerWidth - rect.right,
      bottom: window.innerHeight - rect.bottom,
    };
  });
  expect(geometry.position).toBe("fixed");
  expect(Math.abs(geometry.top)).toBeLessThanOrEqual(1);
  expect(Math.abs(geometry.left)).toBeLessThanOrEqual(1);
  expect(Math.abs(geometry.right)).toBeLessThanOrEqual(1);
  expect(Math.abs(geometry.bottom)).toBeLessThanOrEqual(1);
  await expect(page.getByRole("heading", { name: "Workbench" })).toBeHidden();

  const focusToolbar = page.locator(".sessions-page.full-screen > .session-toolbar");
  await expect(focusToolbar).toBeVisible();
  expect((await focusToolbar.boundingBox())?.height).toBeLessThanOrEqual(57);
  await expect(page.locator(".session-workspace > .chat-empty-state")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator(".sessions-page")).not.toHaveClass(/full-screen/);
  if (mobile) return;

  await page.getByRole("tab", { name: "Terminal", exact: true }).click();
  await page.getByRole("button", { name: "Enter focus mode" }).click();
  const focusToolbarHeight = await focusToolbar.evaluate((element) => element.getBoundingClientRect().height);
  // Other workbench views retain their compact tab toolbar in full screen.
  expect(focusToolbarHeight).toBeLessThanOrEqual(57);

  const fullScreenViews = [
    ["Terminal", ".persistent-terminal"],
    ["Project notes", ".notes-panel"],
    ["Autonomous missions", ".agents-page"],
    ["Activity history", ".workbench-activity-stack"],
  ] as const;
  for (const [tabName, contentSelector] of fullScreenViews) {
    await page.getByRole("tab", { name: tabName, exact: true }).click();
    const content = page.locator(contentSelector);
    await expect(content).toBeVisible();
    const bounds = await content.evaluate((element) => {
      const root = element.getBoundingClientRect();
      const container = element.closest(".session-workspace")!;
      const workspace = container.getBoundingClientRect();
      // The chat view keeps its conversation toolbar above the content.
      const toolbar = container.querySelector(":scope > .conversation-toolbar")?.getBoundingClientRect().height ?? 0;
      return {
        contentWidth: root.width,
        contentHeight: root.height,
        workspaceWidth: workspace.width,
        workspaceHeight: workspace.height - toolbar,
      };
    });
    expect(bounds.contentWidth, tabName).toBeGreaterThanOrEqual(bounds.workspaceWidth - 26);
    expect(bounds.contentHeight, tabName).toBeGreaterThanOrEqual(bounds.workspaceHeight - 26);
  }

  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Enter focus mode" })).toBeVisible();
  await expect(page.locator(".sessions-page")).not.toHaveClass(/full-screen/);
});

test("phone shell Code Browser and Files focus leaves only the work surface and exit control", async ({ page }, testInfo) => {
  await setInitialZeroDark(page);
  await page.route("**/api/v1/engagements/scratch-project/browser-companion", route => route.fulfill({ json: {
    session_id: "focus-browser", active_tab_id: null, tabs: [], page_state_reset: false,
  } }));
  await page.route("**/api/v1/browser-companion/focus-browser/**", route => {
    const path = new URL(route.request().url()).pathname;
    return route.fulfill({ json: path.endsWith("/control") ? { paused: true, approval_policy: "on_boundary" }
      : path.endsWith("/operations") ? { tabs: [] } : [] });
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const views = [
    { label: "Code", tab: "Workspace code editor", content: ".persistent-code-editor", control: ".code-editor-panel" },
    { label: "Browser", tab: "Project browser", content: ".persistent-browser", control: ".persistent-browser > .integrated-browser-page > .browser-workspace-toolbar" },
    { label: "Files", tab: "Workspace files", content: ".workspace-browser", control: ".workspace-browser-toolbar" },
  ] as const;
  for (const { label, tab, content, control } of views) {
    if (mobile) {
      await page.getByRole("button", { name: "More workbench views" }).click();
      await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: label, exact: true }).click();
      await page.getByRole("button", { name: "More workbench views" }).click();
      await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
    } else {
      await page.getByRole("tab", { name: tab, exact: true }).click();
      await page.getByRole("button", { name: "Enter focus mode" }).click();
    }
    const focused = page.locator(".sessions-page.workbench-focus.full-screen");
    await expect(focused).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("data-nebula-workbench-focus", "true");
    await expect.poll(() => page.locator(".app-shell > .top-bar, .app-shell > .side-nav, .app-shell > .mobile-companion-nav").evaluateAll(elements =>
      elements.every(element => getComputedStyle(element).display === "none"))).toBe(true);
    await expect(focused.locator(".workbench-view-tabs")).toHaveCount(0);
    await expect(focused.locator(".focused-workbench-title")).toHaveText(label);
    await expect(focused.locator(control)).toBeVisible();
    await expect(focused.locator(content)).toBeVisible();
    const exit = focused.getByRole("button", { name: "Exit focus mode" });
    await expect(exit).toBeFocused();
    const bounds = await focused.evaluate(element => {
      const rect = element.getBoundingClientRect();
      const workspace = element.querySelector(".session-workspace")!.getBoundingClientRect();
      const toolbar = element.querySelector(".focused-workbench-toolbar")!.getBoundingClientRect();
      return { left: rect.left, top: rect.top, right: innerWidth - rect.right, bottom: innerHeight - rect.bottom,
        workspaceWidth: workspace.width, workspaceHeight: workspace.height, toolbarHeight: toolbar.height };
    });
    expect(Math.max(...[bounds.left, bounds.top, bounds.right, bounds.bottom].map(Math.abs)), label).toBeLessThanOrEqual(1);
    expect(bounds.workspaceWidth, label).toBeGreaterThanOrEqual((page.viewportSize()?.width ?? 1440) - 2);
    expect(bounds.workspaceHeight, label).toBeGreaterThan(300);
    expect(bounds.toolbarHeight, label).toBeLessThanOrEqual(56);
    if (mobile) {
      const target = await exit.boundingBox();
      expectTouchTarget(target?.width, `${label} exit width`);
      expectTouchTarget(target?.height, `${label} exit height`);
    }
    await exit.evaluate(button => button.blur());
    await page.mouse.move(10, 10);
    await page.screenshot({ path: testInfo.outputPath(`focus-${label.toLowerCase()}.png`) });
    if (label === "Browser") await page.keyboard.press("Escape");
    else await exit.click();
    await expect(focused).toHaveCount(0);
    await expect(page.locator("html")).not.toHaveAttribute("data-nebula-workbench-focus", "true");
    await expect(page.getByRole("button", { name: mobile ? "More workbench views" : "Enter focus mode" })).toBeFocused();
    await expect(page.locator(content)).toBeVisible();
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
});

test("phone shell conversation search has one field across dark themes", async ({ page }, testInfo) => {
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  if (mobile) await page.getByRole("button", { name: "Open conversations" }).click();
  else if (!(await page.getByRole("complementary", { name: "Conversations" }).isVisible())) {
    await page.getByRole("button", { name: "Show conversations" }).click();
  }
  const sidebar = page.getByRole("complementary", { name: "Conversations" });
  const search = sidebar.getByRole("searchbox", { name: "Search conversations" });
  for (const theme of ["dark", "zero-dark"] as const) {
    await setTheme(page, theme);
    await search.focus();
    const field = await search.evaluate(element => {
      const input = getComputedStyle(element);
      const outer = getComputedStyle(element.closest(".session-list-search")!);
      return { innerFill: input.backgroundColor, innerBorder: input.borderTopWidth, innerRadius: input.borderTopLeftRadius,
        innerShadow: input.boxShadow, outerRadius: outer.borderTopLeftRadius, outerShadow: outer.boxShadow };
    });
    expect(field.innerFill, theme).toBe("rgba(0, 0, 0, 0)");
    expect(field.innerBorder, theme).toBe("0px");
    expect(field.innerRadius, theme).toBe("0px");
    expect(field.innerShadow, theme).toBe("none");
    expect(Number.parseFloat(field.outerRadius), theme).toBeGreaterThan(0);
    expect(field.outerShadow, theme).not.toBe("none");
    await search.fill("no matching conversation");
    await expect(sidebar.getByText(/No conversations match/)).toBeVisible();
    await sidebar.getByRole("button", { name: "Clear conversation search" }).click();
    await expect(search).toHaveValue("");
    await page.screenshot({ path: testInfo.outputPath(`conversation-search-${theme}.png`) });
    await sidebar.locator(".session-list-search").screenshot({ path: testInfo.outputPath(`conversation-search-field-${theme}.png`) });
  }
});

test("all three themes snap primary workbench surfaces to the available screen", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) <= 760, "phone layouts use the mobile workbench navigation");

  await openWorkspace(page, "/", "Workbench");
  const surfaces = [
    ["Terminal", ".persistent-terminal"],
    ["Workspace code editor", ".persistent-code-editor"],
    ["Workspace files", ".workspace-browser"],
  ] as const;

  for (const theme of ["light", "dark", "zero-dark"] as const) {
    await setTheme(page, theme);
    for (const [tabName, surfaceSelector] of surfaces) {
      await page.getByRole("tab", { name: tabName, exact: true }).click();
      const workbench = page.locator(".sessions-page.screen-fit");
      const surface = page.locator(surfaceSelector);
      await expect(workbench).toBeVisible();
      await expect(surface).toBeVisible();
      const geometry = await surface.evaluate((element) => {
        const surface = element.getBoundingClientRect();
        const workspace = element.closest(".session-workspace")!.getBoundingClientRect();
        const main = element.closest(".main-content")!;
        const mainBounds = main.getBoundingClientRect();
        const workbench = element.closest(".sessions-page")!.getBoundingClientRect();
        return {
          mainOverflow: main.scrollHeight - main.clientHeight,
          workbenchBottomGap: mainBounds.bottom - workbench.bottom,
          surfaceBottomGap: workspace.bottom - surface.bottom,
          surfaceHeight: surface.height,
          workspaceHeight: workspace.height,
        };
      });
      expect(geometry.mainOverflow, `${theme} ${tabName} should not make the Workbench page scroll`).toBeLessThanOrEqual(1);
      expect(geometry.workbenchBottomGap, `${theme} ${tabName} should end at the viewport edge`).toBeLessThanOrEqual(1);
      expect(Math.abs(geometry.surfaceBottomGap), `${theme} ${tabName} should fill its workspace`).toBeLessThanOrEqual(1);
      expect(geometry.surfaceHeight, `${theme} ${tabName} should use the available workspace height`).toBeGreaterThanOrEqual(geometry.workspaceHeight - 16);
    }
  }
});

test("the code editor keeps its caret and syntax layers aligned while typing", async ({ page }, testInfo) => {
  test.slow();
  await setInitialZeroDark(page);
  await page.goto("/?view=code");
  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await expect(page.getByRole("navigation", { name: "Mobile operator navigation" })).toBeVisible({ timeout: 15_000 });
    await expect(page.locator(".code-editor-panel")).toBeVisible({ timeout: 15_000 });
  } else {
    await expect(page.getByRole("tab", { name: "Workspace code editor", exact: true })).toBeVisible({ timeout: 15_000 });
  }
  const editorNav = page.getByRole("navigation", { name: "Code workspace views" });
  if (await editorNav.isVisible()) await editorNav.getByRole("button", { name: "Changes" }).click();
  else await page.getByRole("tab", { name: "Changes" }).click();
  const sourceDiff = page.getByRole("region", { name: "Workspace changes" });
  await expect(sourceDiff.getByText("research/mock", { exact: true })).toBeVisible();
  await expect(sourceDiff.getByLabel("Diff contents")).toContainText("return 'changed'");
  if (await editorNav.isVisible()) await editorNav.getByRole("button", { name: "Files" }).click();
  else await page.locator(".code-change-navigation").getByRole("button", { name: "Files" }).click();
  await page.evaluate(() => document.fonts.ready);
  await page.getByRole("button", { name: "New file", exact: true }).first().click();
  const filePath = page.getByRole("textbox", { name: "File path" });
  await filePath.evaluate((input: HTMLInputElement) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "example.c");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await expect(filePath).toHaveValue("example.c");
  await expect(page.locator(".code-mirror-host")).toHaveAttribute("data-language-ready", "example.c");

  const toolbarControls = await page.locator(".code-editor-file-row > label:visible, .code-editor-toolbar button:visible, .code-editor-toolbar .code-editor-dirty:visible").evaluateAll((elements) => elements.map((element) => {
    const box = element.getBoundingClientRect();
    const clip = element.closest(".code-editor-secondary-actions")?.getBoundingClientRect();
    return { label: element.getAttribute("aria-label") || element.textContent?.trim() || element.tagName, left: Math.max(box.left, clip?.left ?? box.left), right: Math.min(box.right, clip?.right ?? box.right), top: box.top, bottom: box.bottom };
  }).filter((box) => box.right - box.left > 1));
  for (let left = 0; left < toolbarControls.length; left += 1) {
    for (let right = left + 1; right < toolbarControls.length; right += 1) {
      const a = toolbarControls[left];
      const b = toolbarControls[right];
      const intersects = a.left < b.right - 1 && a.right > b.left + 1 && a.top < b.bottom - 1 && a.bottom > b.top + 1;
      expect(intersects, `${a.label} overlaps ${b.label}`).toBe(false);
    }
  }

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.keyboard.press("Control+Shift+P");
    const palette = page.getByRole("dialog", { name: "Command palette" });
    await palette.getByRole("textbox", { name: "Search pages, actions, and settings" }).fill("Editor: Workspace Environment");
    await palette.getByRole("option").filter({ hasText: /^Editor: Workspace Environment/ }).click();
  } else {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("button", { name: "Environment", exact: true }).click();
  }
  const environment = page.getByRole("dialog", { name: "Workspace environment" });
  await expect(environment.getByText("Nebula-managed project workspace")).toBeVisible();
  await expect(environment.getByText("Kali runtime ready")).toBeVisible();
  await expect(environment).toContainText("/workspace");
  const environmentAccessibility = await new AxeBuilder({ page }).include(".editor-environment-dialog").analyze();
  expect(environmentAccessibility.violations).toEqual([]);
  await environment.getByRole("button", { name: "Close", exact: true }).click();

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "More editor actions" }).click();
    const editorOptions = page.getByRole("group", { name: "Editor actions", exact: true });
    const optionBounds = await editorOptions.locator("label, button").evaluateAll((elements) => elements.map((element) => {
      const bounds = element.getBoundingClientRect();
      return { bottom: bounds.bottom, height: bounds.height, left: bounds.left, right: bounds.right, top: bounds.top };
    }));
    optionBounds.forEach((bounds) => expectTouchTarget(bounds.height));
    for (let first = 0; first < optionBounds.length; first += 1) {
      for (let second = first + 1; second < optionBounds.length; second += 1) {
        const left = optionBounds[first];
        const right = optionBounds[second];
        expect(left.left < right.right - 1 && left.right > right.left + 1 && left.top < right.bottom - 1 && left.bottom > right.top + 1).toBe(false);
      }
    }
    await editorOptions.getByRole("button", { name: /Find in file/ }).click();
  } else {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("button", { name: /Find in file/ }).click();
  }
  const findInput = page.getByRole("textbox", { name: "Find", exact: true });
  await expect(findInput).toBeVisible();
  await findInput.press("Escape");
  await expect(findInput).toBeHidden();

  await page.keyboard.press("Control+Shift+B");
  const compatibleTasks = page.getByRole("dialog", { name: "Project tasks and tests" });
  await expect(compatibleTasks.getByRole("option", { name: /Inspect Python/ })).toBeEnabled();
  await expect(compatibleTasks.getByRole("option", { name: /Extension-owned task/ })).toBeDisabled();
  await expect(compatibleTasks).toContainText("requires a VS Code extension");
  await compatibleTasks.getByRole("button", { name: "Close project tasks" }).click();
  await expect(compatibleTasks).toBeHidden();

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    const panel = page.locator(".code-editor-panel");
    await expect(panel).toHaveClass(/has-buffer/);
    await expect(page.getByRole("complementary", { name: "Editor files" })).toBeHidden();
    await expect(page.locator(".code-phone-editor-title")).toContainText("example.c");
    for (const name of ["More editor actions", "Show editor files", "Save"]) {
      const control = page.getByRole("button", { name, exact: true });
      await expect(control).toBeVisible();
      const box = await control.boundingBox();
      expectTouchTarget(box?.height, name);
    }
    const controls = await page.locator(".code-editor-toolbar input:visible, .code-editor-toolbar button:visible, .code-editor-toolbar .code-editor-dirty:visible").evaluateAll((elements) => elements.map((element) => {
      const box = element.getBoundingClientRect();
      return { label: element.getAttribute("aria-label") || element.textContent?.trim() || element.tagName, left: box.left, right: box.right, top: box.top, bottom: box.bottom };
    }));
    for (let left = 0; left < controls.length; left += 1) {
      for (let right = left + 1; right < controls.length; right += 1) {
        const a = controls[left];
        const b = controls[right];
        const intersects = a.left < b.right - 1 && a.right > b.left + 1 && a.top < b.bottom - 1 && a.bottom > b.top + 1;
        expect(intersects, `${a.label} overlaps ${b.label}`).toBe(false);
      }
    }
    const viewport = await page.evaluate(() => ({ client: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
    expect(viewport.scroll).toBeLessThanOrEqual(viewport.client);

    await page.getByRole("button", { name: "More editor actions" }).click();
    await expect(page.getByRole("group", { name: "Editor actions", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Show editor files" }).click();
    await expect(page.getByRole("complementary", { name: "Editor files" })).toBeVisible();
    await editorNav.getByRole("button", { name: "Editor" }).click();
    await expect(page.getByRole("complementary", { name: "Editor files" })).toBeHidden();
    await page.screenshot({ path: testInfo.outputPath("mobile-code-editor.png"), fullPage: true });
  }

  const inputSurface = page.getByRole("textbox", { name: "Code editor" });
  // Click the editor centre like an operator; on short phones that point sits under the
  // fixed bottom navigation, so focus and jump to the document end instead.
  const focusEditorEnd = async () => {
    const box = await inputSurface.boundingBox();
    const hidden = await page.evaluate(([x, y]) => {
      const hit = document.elementFromPoint(x, y);
      return Boolean(hit && !hit.closest(".code-mirror-host, .code-editor-surfaces"));
    }, [box!.x + box!.width / 2, box!.y + box!.height / 2]);
    if (!hidden) return inputSurface.click({ force: true });
    await inputSurface.focus();
    await page.keyboard.press("Control+End");
  };
  await focusEditorEnd();
  const editor = inputSurface.locator("..").locator("..");
  const enterText = (text: string) => page.keyboard.insertText(text);
  await enterText("#include <stdio.h>");
  await page.keyboard.press("Enter");
  await expect(page.locator(".cm-line")).toHaveCount(2);
  await focusEditorEnd();
  await page.keyboard.press("End");
  await page.keyboard.press("Enter");
  await expect(page.locator(".cm-line")).toHaveCount(3);
  await enterText("int main(void) ");
  await page.keyboard.insertText("{");
  await page.keyboard.press("Enter");
  await expect(page.locator(".cm-line")).toHaveCount(5);
  await page.locator(".cm-line").nth(3).click({ force: true });
  await page.keyboard.press("End");
  await inputSurface.focus();
  await expect(inputSurface).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(page.locator(".cm-activeLine")).toHaveText("");
  await inputSurface.focus();
  await expect(inputSurface).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.locator(".cm-activeLine")).toHaveText("  ");
  await inputSurface.focus();
  await enterText("return 0;");
  await expect(page.locator(".cm-activeLine")).toHaveText("  return 0;");
  await expect(page.locator(".cm-line")).toHaveText(["#include <stdio.h>", "", "int main(void) {", "  return 0;", "}"]);
  // Assert the typing caret before Escape, which may change selection on mobile Chromium.
  await expect(page.getByText(/Ln 4, Col 12/, { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByText("C", { exact: true })).toBeVisible();

  await expect(page.locator(".cm-line")).toHaveCount(5);
  expect(await page.locator(".cm-line").nth(3).textContent()).toBe("  return 0;");
  expect(await page.locator(".cm-line").nth(4).textContent()).toBe("}");
  const syntaxColors = await page.locator(".cm-line").nth(3).evaluate((line) => ({
    line: getComputedStyle(line).color,
    tokens: [...line.querySelectorAll("span")].map((token) => getComputedStyle(token).color),
  }));
  expect(syntaxColors.tokens.some((color) => color !== syntaxColors.line)).toBe(true);
  const geometry = await page.locator(".code-mirror-host").evaluate((host) => {
    const root = host.shadowRoot!;
    const lines = [...root.querySelectorAll<HTMLElement>(".cm-line")].map((line) => line.getBoundingClientRect());
    const numbers = [...root.querySelectorAll<HTMLElement>(".cm-lineNumbers .cm-gutterElement")]
      .filter((element) => Number(element.textContent) > 0 && getComputedStyle(element).visibility !== "hidden")
      .map((number) => number.getBoundingClientRect());
    return {
      hasShadowBoundary: Boolean(root),
      hostHeight: host.getBoundingClientRect().height,
      lineTops: lines.map((line) => line.top),
      numberTops: numbers.map((number) => number.top),
    };
  });
  expect(geometry.hasShadowBoundary).toBe(true);
  const compactEditor = testInfo.project.name === "compact" || (page.viewportSize()?.width ?? 1_000) <= 760;
  // A 700px-tall window keeps 44px touch targets in the header, tabs and action rail.
  // Responsive action rows consume different heights; the sample and a 44px
  // interaction margin must fit while the caret/gutter alignment remains exact.
  expect(geometry.hostHeight).toBeGreaterThan(compactEditor ? geometry.lineTops.at(-1)! - geometry.lineTops[0] + 44 : 400);
  expect(geometry.lineTops).toHaveLength(5);
  expect(geometry.numberTops).toHaveLength(5);
  geometry.lineTops.forEach((lineTop, index) => expect(Math.abs(lineTop - geometry.numberTops[index])).toBeLessThan(2));
  await expect(editor).toHaveCSS("outline-style", "none");
  await expect(editor).toHaveCSS("border-top-width", "0px");
  await expect(editor).toHaveCSS("box-shadow", "none");
  await expect(inputSurface).toHaveCSS("outline-style", "none");
  await expect(inputSurface).toHaveCSS("box-shadow", "none");
  await expect(inputSurface).not.toHaveCSS("caret-color", "rgba(0, 0, 0, 0)");
  await expect(editor.locator(".cm-cursor-primary")).toHaveCount(0);

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("button", { name: "Editor settings" }).click();
  } else {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("button", { name: "Editor settings" }).click();
  }
  const editorSettings = page.getByRole("dialog", { name: "Editor settings and keybindings" });
  await editorSettings.getByLabel("Font size").selectOption("16");
  await editorSettings.getByLabel("Tab size").selectOption("4");
  await editorSettings.getByRole("checkbox", { name: /Word wrap/ }).check();
  await editorSettings.getByRole("button", { name: "Apply settings" }).click();
  await expect.poll(() => page.locator(".code-mirror-host").evaluate((host) => getComputedStyle(host.shadowRoot!.querySelector(".cm-editor")!).fontSize)).toBe("16px");

  await page.keyboard.press("Control+Shift+P");
  const editorPalette = page.getByRole("dialog", { name: "Command palette" });
  await expect(editorPalette).toBeVisible();
    await editorPalette.getByRole("textbox", { name: "Search pages, actions, and settings" }).fill("Editor: Debug Saved Python");
  const unavailableDebugger = editorPalette.getByRole("option").filter({ hasText: /^Editor: Debug Saved Python/ });
  await expect(unavailableDebugger).toBeDisabled();
  await expect(unavailableDebugger).toContainText("Debugging requires an open Python file");
  await expect(unavailableDebugger).toContainText("F5");
  await page.keyboard.press("Escape");
  await expect(editorPalette).toBeHidden();

  if (await editorNav.isVisible()) {
    await editorNav.getByRole("button", { name: "Files" }).click();
    await page.getByRole("button", { name: "New editor draft" }).click();
  } else {
    await page.getByRole("button", { name: "New editor file" }).click();
  }
  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("group", { name: "Editor actions" }).getByRole("button", { name: "Split", exact: true }).click();
  } else {
    await page.getByRole("button", { name: "More editor actions" }).click();
    await page.getByRole("group", { name: "Editor actions" }).getByRole("button", { name: "Split", exact: true }).click();
  }
  await expect(page.getByRole("textbox", { name: "Primary code editor: untitled.txt" })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Secondary code editor: example.c" })).toBeVisible();
  await page.getByRole("button", { name: "Focus example.c editor" }).click();
  await expect(page.getByRole("textbox", { name: "File path" })).toHaveValue("example.c");
  await page.getByRole("button", { name: "Close split editor" }).click();
  await expect(page.getByRole("textbox", { name: "Code editor" })).toBeVisible();
});

test("settings shows the live Kali preparation stage instead of a passive runtime check", async ({ page }) => {
  await page.route("**/api/v1/setup/status", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        core: { status: "ready", detail: null },
        scratch_project_id: "scratch-project",
        terminal: {
          status: "preparing_image",
          runner_profile_id: "local",
          candidates: [],
          image_preparation: {
            phase: "preparing_image",
            operation_id: "00000000-0000-4000-8000-000000000001",
            project_id: "scratch-project",
            progress_percent: null,
            progress_indeterminate: true,
            can_cancel: true,
            can_retry: false,
            detail: "Downloading the official Kali base image.",
          },
          detail: "Downloading the official Kali base image.",
        },
        assistant: { status: "needs_model", provider_profile_id: null, detail: null },
      }),
    });
  });

  await page.goto("/settings#setup-settings");
  await expect(page.getByRole("heading", { name: "Preparing Kali runtime…" })).toBeVisible();
  await expect(page.locator("#setup-settings").getByText("Downloading the official Kali base image.")).toBeVisible();
  await expect(page.getByRole("progressbar", { name: "Kali runtime preparation progress" })).toHaveAttribute(
    "aria-valuetext",
    "Downloading the official Kali base image.",
  );
  await expect(page.getByRole("button", { name: "Cancel", exact: true })).toBeVisible();
  await expect(page.getByText("Downloading and installing the pinned Kali toolset", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Preparing Kali…" })).toBeDisabled();
});

test("remote Core mode keeps the native Browser and command worker on this desktop", async ({ browser }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Desktop Core selection is a native-shell capability.");
  const context = await browser.newContext({ viewport: { width: 1024, height: 900 }, colorScheme: "dark" });
  const page = await context.newPage();
  await installTruthfulCore(page);
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme", "zero-dark");
    const calls: string[] = [];
    Object.assign(window, { __NEBULA_REMOTE_CORE_CALLS__: calls });
    Object.assign(window, {
      __TAURI_INTERNALS__: {
        invoke: async (command: string) => {
          calls.push(command);
          if (command === "resolve_backend_connection") return { endpoint: `${location.origin}/api/v1`, token: "", protocol: "nebula-remote-core-v1", source: "remote" };
          if (command === "desktop_core_connection") return { mode: "remote", endpoint: `${location.origin}/api/v1`, tokenAvailable: true, deviceId: "desktop-remote-test" };
          if (command === "desktop_device_id") return "desktop-remote-test";
          if (command === "browser_capabilities") return {
            engine: "Remote-Core local native mock",
            projectStorage: "persistent",
            identityPartitions: true,
            devtools: true,
            interceptionProxy: true,
            http2Capture: true,
            websocketCapture: true,
            autonomousCommands: true,
          };
          if (command === "browser_proxy_ca_status") return {
            certificatePath: "/protected/project-ca.pem",
            fingerprint: "aa:bb:cc:dd",
            state: "generated",
            trustInstructions: "Trust this Project CA on the desktop before intercepting HTTPS.",
          };
          return undefined;
        },
        transformCallback: () => 1,
        unregisterCallback: () => undefined,
        convertFileSrc: (value: string) => value,
      },
    });
  });

  await openWorkspace(page, "/settings", "Settings");
  const card = page.locator(".core-connection-settings");
  await expect(card.getByRole("heading", { name: "Remote Core selected" })).toBeVisible();
  await expect(card.getByText(/Native execution stays on this desktop/)).toBeVisible();
  const geometry = await card.evaluate((element) => {
    const cardRect = element.getBoundingClientRect();
    const controls = [...element.querySelectorAll<HTMLElement>("input, button")].map((control) => control.getBoundingClientRect());
    return {
      card: { left: cardRect.left, right: cardRect.right, width: cardRect.width },
      scrollWidth: element.scrollWidth,
      clientWidth: element.clientWidth,
      controls: controls.map((rect) => ({ left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom })),
    };
  });
  expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
  for (const control of geometry.controls) {
    expect(control.left).toBeGreaterThanOrEqual(geometry.card.left - 1);
    expect(control.right).toBeLessThanOrEqual(geometry.card.right + 1);
  }
  for (let index = 1; index < geometry.controls.length; index += 1) {
    const previous = geometry.controls[index - 1];
    const current = geometry.controls[index];
    expect(current.top >= previous.bottom - 1 || current.left >= previous.right - 1).toBe(true);
  }
  await expect.poll(() => page.evaluate(() => (window as Window & { __NEBULA_REMOTE_CORE_CALLS__?: string[] }).__NEBULA_REMOTE_CORE_CALLS__?.includes("desktop_device_id"))).toBe(true);

  await page.goto("/");
  const ownershipRequest = page.waitForRequest((request) => request.method() === "PUT" && request.url().includes("/browser-sessions/browser-session-preview/tabs"));
  await page.getByRole("tab", { name: "Project browser", exact: true }).click();
  await page.getByLabel("Browser engine").selectOption("native");
  await expect(page.getByRole("tablist", { name: "Browser tabs" })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Start browsing" })).toBeEnabled();
  expect((await ownershipRequest).postDataJSON()).toMatchObject({ device_owner: "desktop-remote-test" });
  const nativeCalls = await page.evaluate(() => (window as Window & { __NEBULA_REMOTE_CORE_CALLS__?: string[] }).__NEBULA_REMOTE_CORE_CALLS__ ?? []);
  expect(nativeCalls).toContain("browser_capabilities");
  expect(nativeCalls).toContain("desktop_device_id");
  await context.close();
});

test("phone shell project notes fill the Workbench writing area", async ({ page }, testInfo) => {
  await setInitialZeroDark(page);
  await openWorkspace(page, "/", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  if (mobile) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Notes", exact: true }).click();
  } else await page.getByRole("tab", { name: "Project notes", exact: true }).click();

  const assertGeometry = async () => {
    const bounds = await page.locator(".notes-panel").evaluate((panel) => {
      const page = panel.closest(".sessions-page")!.getBoundingClientRect();
      const layout = panel.closest(".session-layout")!.getBoundingClientRect();
      const workspace = panel.closest(".session-workspace")!.getBoundingClientRect();
      const note = panel.getBoundingClientRect();
      const editor = panel.querySelector(".note-editor")!.getBoundingClientRect();
      const empty = panel.querySelector(".note-initial-state")!.getBoundingClientRect();
      return {
        pageGap: page.bottom - layout.bottom,
        panelGap: workspace.bottom - note.bottom,
        emptyOffset: empty.top + empty.height / 2 - (editor.top + editor.height / 2),
        overflow: document.documentElement.scrollWidth - innerWidth,
      };
    });
    expect(bounds.pageGap).toBeLessThanOrEqual(40);
    expect(bounds.panelGap).toBeLessThanOrEqual(13);
    expect(Math.abs(bounds.emptyOffset)).toBeLessThanOrEqual(1);
    expect(bounds.overflow).toBeLessThanOrEqual(1);
  };
  await expect(page.getByText("Start a project note", { exact: true })).toBeVisible();
  if (!mobile) {
    await expect(page.locator(".sessions-page")).toHaveClass(/screen-fit/);
    await assertGeometry();
    if (testInfo.project.name === "desktop") {
      await page.setViewportSize({ width: 2880, height: 1552 });
      await assertGeometry();
    }
  } else expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("notes-workbench.png") });

  await page.getByRole("button", { name: "New note", exact: true }).click();
  const body = page.getByRole("textbox", { name: "Note body" });
  await body.scrollIntoViewIfNeeded();
  await body.fill("A working observation with enough detail to edit.");
  await body.pressSequentially(" Latest text stays at the caret.");
  await expect(body).toHaveValue("A working observation with enough detail to edit. Latest text stays at the caret.");
  await expect(body).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1);
  expect((await new AxeBuilder({ page }).include(".notes-panel").analyze()).violations).toEqual([]);
});

test("terminal and notes keep a visible focused caret", async ({ page }, testInfo) => {
  test.setTimeout(60_000);
  await setInitialZeroDark(page);
  await openWorkspace(page, "/", "Workbench");

  const terminalSurface = page.locator(".xterm-shell").first();
  await terminalSurface.click({ force: true });
  await expect(page.locator(".xterm").first()).toHaveCSS("cursor", "text");
  const terminalInput = page.getByRole("textbox", { name: "Terminal input" }).first();
  await terminalInput.click({ force: true });
  await expect(terminalInput).toBeFocused();

  if ((page.viewportSize()?.width ?? 1_000) <= 760) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Notes", exact: true }).click();
  } else {
    await page.getByRole("tab", { name: "Project notes", exact: true }).click();
  }
  await page.getByRole("button", { name: "New note", exact: true }).click();
  const noteBody = page.getByRole("textbox", { name: "Note body" });
  await noteBody.click();
  await expect(noteBody).toBeFocused();
  const caretColor = await noteBody.evaluate((element) => getComputedStyle(element).caretColor);
  expect(caretColor).not.toBe("auto");
  expect(caretColor).not.toBe("rgba(0, 0, 0, 0)");
});

test("Assistant opens the live terminal beside the chat and runs commands there", async ({ page }) => {
  const sent: string[] = [];
  await page.routeWebSocket("**/container-terminals/terminal-preview/ws**", (socket) => {
    socket.send(JSON.stringify({ type: "ready", reconnect_grace_seconds: 600, replay_max_bytes: 1_048_576 }));
    socket.onMessage((message) => { sent.push(String(message)); });
  });
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "side-terminal-chat", engagement_id: "scratch-project", title: "Side terminal", backend: "provider", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/side-terminal-chat/messages")) {
      await route.fulfill({ json: [{ ...entity, id: "side-terminal-message", engagement_id: "scratch-project", session_id: "side-terminal-chat", sequence: 1, role: "assistant", content: "Scan first:\n\n```bash\nnmap -sV --top-ports 200 staging.example.test\n```", citations: [], metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/side-terminal-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=side-terminal-chat", "Workbench");
  const pane = page.getByRole("region", { name: "Terminal beside chat" });
  await expect(pane).toHaveCount(0);

  await page.getByRole("button", { name: "Run bash code in terminal" }).click();
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    // A phone gives the shell its own tab instead of splitting the chat.
    await expect(page).toHaveURL(/view=terminal/);
    await expect(pane).toHaveCount(0);
    await expect.poll(() => sent.some((frame) => frame.includes("nmap -sV --top-ports 200 staging.example.test\\r"))).toBe(true);
    await expect(page.locator(".container-terminal-live")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    return;
  }
  await expect(pane).toBeVisible();
  await expect(page).toHaveURL(/view=chat/);
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  await expect.poll(() => sent.some((frame) => frame.includes("nmap -sV --top-ports 200 staging.example.test\\r"))).toBe(true);

  const viewport = page.viewportSize()!;
  const bounds = (await pane.boundingBox())!;
  expect(bounds.x).toBeGreaterThanOrEqual(0);
  expect(bounds.x + bounds.width).toBeLessThanOrEqual(viewport.width + 1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const resizeHandle = pane.getByRole("separator", { name: "Resize terminal" });
  if (viewport.width > 760) {
    const composer = (await page.locator(".chat-composer").boundingBox())!;
    expect(composer.x + composer.width).toBeLessThanOrEqual(bounds.x + 1);
    const initialWidth = bounds.width;
    await resizeHandle.focus();
    await page.keyboard.press("ArrowLeft");
    await expect.poll(async () => (await pane.boundingBox())!.width).toBeGreaterThan(initialWidth);
  } else {
    await expect(resizeHandle).toHaveCount(0);
  }

  await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.chat-terminal.open"))).toBe("true");
  await openWorkspace(page, "/?view=chat&session=side-terminal-chat", "Workbench");
  await expect(page.getByRole("region", { name: "Terminal beside chat" })).toBeVisible();
  await page.getByRole("region", { name: "Terminal beside chat" }).getByRole("button", { name: "Hide terminal" }).click();
  await expect(page.getByRole("region", { name: "Terminal beside chat" })).toHaveCount(0);
  await page.getByRole("button", { name: "Chat tools" }).click();
  await page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: /Terminal/ }).click();
  const terminalTab = page.getByRole("region", { name: "Terminal 1 beside chat" });
  await expect(terminalTab).toBeVisible();
  await terminalTab.getByRole("button", { name: "Close Terminal 1 tab" }).click();
  await page.getByRole("tab", { name: "Terminal", exact: true }).click();
  await expect(page).toHaveURL(/view=terminal/);
});

test("Terminal opens Assistant beside the live shell", async ({ page }) => {
  await openWorkspace(page, "/", "Workbench");
  // Phones label the toggle as a visible "Ask" pill.
  const toggle = page.getByRole("button", { name: (page.viewportSize()?.width ?? 1440) <= 760 ? "Ask Assistant" : "Assistant", exact: true });
  await expect(toggle).toHaveAttribute("aria-controls", "terminal-assistant-panel");
  await toggle.click();
  const assistant = page.getByRole("complementary", { name: "Terminal Assistant" });
  await expect(assistant).toBeVisible();
  await expect(page.locator(".container-terminal-live")).toBeVisible();
  await expect(assistant.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  const bounds = await assistant.evaluate((element) => {
    const rect = element.getBoundingClientRect();
    return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
  });
  const viewport = page.viewportSize()!;
  expect(bounds.left).toBeGreaterThanOrEqual(0);
  expect(bounds.right).toBeLessThanOrEqual(viewport.width + 1);
  expect(bounds.top).toBeGreaterThanOrEqual(0);
  expect(bounds.bottom).toBeLessThanOrEqual(viewport.height + 1);
  const resizeHandle = assistant.getByRole("separator", { name: "Resize Terminal Assistant" });
  if (viewport.width > 760) {
    await expect(resizeHandle).toBeVisible();
    const initialWidth = (await assistant.boundingBox())!.width;
    await resizeHandle.focus();
    await page.keyboard.press("ArrowLeft");
    await expect.poll(async () => (await assistant.boundingBox())!.width).toBeGreaterThan(initialWidth);
    await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.terminal-assistant-panel.width"))).not.toBeNull();
  } else {
    await expect(resizeHandle).toHaveCount(0);
  }
  await assistant.getByRole("button", { name: "Collapse terminal Assistant" }).click();
  await expect(assistant).toBeHidden();
});

test("the populated finding editor stays contained and accessible", async ({ page }) => {
  const finding = {
    ...entity,
    id: "finding-editor",
    engagement_id: "scratch-project",
    title: "Externally reachable script injection",
    description: "Untrusted search input is reflected into an executable response context.",
    severity: "high",
    severity_rationale: "An unauthenticated remote user can execute script in another user's session.",
    status: "validated",
    asset_ids: ["asset-editor"],
    evidence_ids: ["evidence-editor"],
    cve_ids: ["CVE-2026-1234"],
    cwe_ids: ["CWE-79"],
    verifier_id: null,
    verified_at: null,
  };
  await page.route("**/api/v1/findings**", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([finding]) });
  });
  await page.route("**/api/v1/assets**", async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
      ...entity,
      id: "asset-editor",
      engagement_id: "scratch-project",
      asset_type: "domain",
      name: "portal.example.test",
      address: null,
      hostname: "portal.example.test",
      criticality: "high",
      exposed: true,
      tags: [],
      metadata: {},
    }]) });
  });
  await page.route("**/api/v1/evidence**", async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{
      ...entity,
      id: "evidence-editor",
      engagement_id: "scratch-project",
      evidence_type: "operator_upload",
      title: "browser-response.html",
      description: "Captured response",
      artifact_id: null,
      finding_id: "finding-editor",
      asset_ids: ["asset-editor"],
      sha256: "a".repeat(64),
      captured_at: entity.updated_at,
      captured_by: null,
      source_version: null,
      metadata: {},
    }]) });
  });

  await openWorkspace(page, "/findings", "Findings");
  await page.getByRole("button", { name: "Edit Externally reachable script injection" }).click();
  const inspector = page.getByRole("complementary", { name: "Externally reachable script injection" });
  await expect(inspector).toBeVisible();
  await expect(inspector.getByLabel("Title")).toHaveValue("Externally reachable script injection");
  await expect(inspector.getByRole("button", { name: "Save finding" })).toBeDisabled();

  const containment = await inspector.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    const clipped = [...element.querySelectorAll<HTMLElement>("input, textarea, select, button, fieldset, footer")]
      .filter((control) => {
        const rect = control.getBoundingClientRect();
        return rect.width > 0 && (rect.left < bounds.left - 2 || rect.right > bounds.right + 2);
      })
      .map((control) => control.getAttribute("aria-label") || control.textContent?.trim().slice(0, 40) || control.tagName);
    return { horizontalOverflow: element.scrollWidth > element.clientWidth + 2, clipped };
  });
  expect(containment).toEqual({ horizontalOverflow: false, clipped: [] });
  const results = await new AxeBuilder({ page }).include(".finding-dialog").withTags(["wcag2a", "wcag2aa"]).analyze();
  expect(results.violations, results.violations.map((violation) => `${violation.id}: ${violation.help}`).join("\n")).toEqual([]);
});

test("Project Overview empty activity keeps its copy in a readable content track", async ({ page }) => {
  await openWorkspace(page, "/project", "Scratch Project");
  const emptyState = page.locator(".mission-events-empty");
  await expect(emptyState).toBeVisible();
  await expect(emptyState.getByText("No mission activity", { exact: true })).toBeVisible();
  await expect(emptyState.getByText("Events appear after Core records a transition.", { exact: true })).toBeVisible();
  const geometry = await emptyState.evaluate((element) => {
    const container = element.getBoundingClientRect();
    const copy = element.querySelector<HTMLElement>("div")!.getBoundingClientRect();
    const detailElement = element.querySelector<HTMLElement>("small")!;
    const detail = detailElement.getBoundingClientRect();
    const detailStyle = getComputedStyle(detailElement);
    const lineHeight = Number.parseFloat(detailStyle.lineHeight) || Number.parseFloat(detailStyle.fontSize) * 1.2;
    return {
      containerWidth: container.width,
      copyWidth: copy.width,
      detailWidth: detail.width,
      detailLines: detail.height / lineHeight,
      clipped: element.scrollWidth > element.clientWidth + 2,
      renderedInsideListGrid: element.closest("li") !== null,
    };
  });
  expect(geometry.containerWidth).toBeGreaterThan(250);
  expect(geometry.copyWidth).toBeGreaterThan(140);
  expect(geometry.detailWidth).toBeGreaterThan(140);
  expect(geometry.detailLines).toBeLessThanOrEqual(2.1);
  expect(geometry.clipped).toBe(false);
  expect(geometry.renderedInsideListGrid).toBe(false);
  expect(await findPathologicalText(page)).toEqual([]);
});

test("top toolbar controls do not collide at compact breakpoint edges", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Explicit breakpoint coverage only needs one browser project.");
  for (const width of [900, 768]) {
    await page.setViewportSize({ width, height: 800 });
    await openWorkspace(page, "/project", "Scratch Project");
    await expect(page.locator(".top-bar")).toBeVisible();
    const issues = await page.locator(".top-bar").evaluate((toolbar) => {
      const tolerance = 1;
      const toolbarRect = toolbar.getBoundingClientRect();
      const groups = [...toolbar.children]
        .filter((child): child is HTMLElement => child instanceof HTMLElement)
        .filter((child) => {
          const rect = child.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0 && getComputedStyle(child).visibility !== "hidden";
        });
      const controls = [...toolbar.querySelectorAll<HTMLElement>("button, a")]
        .filter((control) => {
          const rect = control.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0 && getComputedStyle(control).visibility !== "hidden";
        });
      const problems: string[] = [];
      for (const element of [...groups, ...controls]) {
        const rect = element.getBoundingClientRect();
        if (rect.left < toolbarRect.left - tolerance || rect.right > toolbarRect.right + tolerance
          || rect.top < toolbarRect.top - tolerance || rect.bottom > toolbarRect.bottom + tolerance) {
          problems.push(`${element.className || element.tagName} escapes toolbar bounds`);
        }
      }
      for (let index = 0; index < groups.length; index += 1) {
        const first = groups[index].getBoundingClientRect();
        for (let next = index + 1; next < groups.length; next += 1) {
          const second = groups[next].getBoundingClientRect();
          const overlapX = Math.min(first.right, second.right) - Math.max(first.left, second.left);
          const overlapY = Math.min(first.bottom, second.bottom) - Math.max(first.top, second.top);
          if (overlapX > tolerance && overlapY > tolerance) {
            problems.push(`${groups[index].className} overlaps ${groups[next].className} by ${Math.round(overlapX)}px`);
          }
        }
      }
      const actionHost = toolbar.querySelector<HTMLElement>(".top-bar-page-actions");
      if (actionHost) {
        const hostRect = actionHost.getBoundingClientRect();
        for (const control of actionHost.querySelectorAll<HTMLElement>("button, a")) {
          const rect = control.getBoundingClientRect();
          if (rect.width > 0 && (rect.left < hostRect.left - tolerance || rect.right > hostRect.right + tolerance)) {
            problems.push(`${control.textContent?.trim() || control.className} is clipped by the page-action track`);
          }
        }
      }
      return problems;
    });
    expect(issues, `${width}px toolbar has overlapping or clipped children`).toEqual([]);
  }
});

for (const theme of ["light", "dark", "zero-dark"] as const) {
  test(`critical workspaces meet automated accessibility checks in ${theme} mode`, async ({ page }) => {
    test.setTimeout(60_000);
    await openWorkspace(page, "/", "Workbench");
    await setTheme(page, theme);
    for (const [, route, heading] of workspaces) {
      await openWorkspace(page, route, heading);
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa"]).analyze();
      expect(results.violations, results.violations.map((violation) => `${violation.id}: ${violation.help}`).join("\n")).toEqual([]);
      const undersizedText = await page.locator("body").evaluate(() => [...document.querySelectorAll<HTMLElement>("body *")]
        .filter((element) => [...element.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && node.textContent?.trim()))
        .filter((element) => element.getClientRects().length > 0 && getComputedStyle(element).visibility !== "hidden")
        .filter((element) => Number.parseFloat(getComputedStyle(element).fontSize) < 11)
        .map((element) => `${element.tagName.toLowerCase()}.${element.className}:"${element.textContent?.trim().slice(0, 60)}":${getComputedStyle(element).fontSize}`));
      expect(undersizedText, `${theme} ${route} renders text below 11px`).toEqual([]);
      {
        const overflow = await page.locator("body").evaluate(() => {
          const selectors = [
            ".page",
            ".metric-grid",
            ".session-toolbar",
            ".session-workspace",
            ".project-tabs",
            ".settings-tabs",
            ".finding-summary-grid",
            ".summary-strip",
            ".data-toolbar",
            ".overview-grid",
          ].join(", ");
          const clipped = [...document.querySelectorAll<HTMLElement>(selectors)]
            .filter((element) => {
              const rect = element.getBoundingClientRect();
              const style = getComputedStyle(element);
              return rect.width > 0 && rect.height > 0 && style.display !== "none" && element.scrollWidth > element.clientWidth + 2;
            })
            .map((element) => `${element.tagName.toLowerCase()}.${element.className}: ${element.clientWidth}/${element.scrollWidth}`);
          if (document.documentElement.scrollWidth > window.innerWidth + 1) clipped.push(`document: ${window.innerWidth}/${document.documentElement.scrollWidth}`);
          return clipped;
        });
        expect(overflow, `${theme} ${route} contains unintended horizontal overflow`).toEqual([]);
      }
    }
  });
}

test("Zero keeps its themed shell without the removed context deck", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "The full shell contract only needs one desktop browser project.");
  await setInitialZeroDark(page);
  await openWorkspace(page, "/", "Workbench");

  await expect(page.locator(".app-shell.zero-layer-shell")).toHaveCount(1);
  await expect(page.locator(".zero-route-flare, .zero-anchor-dock, .zero-status-band")).toHaveCount(3);
  await expect(page.getByRole("region", { name: "Zero Layer context" })).toHaveCount(0);

  await page.getByRole("button", { name: "Search pages, actions, and settings" }).click();
  await expect(page.getByRole("dialog", { name: "Command palette" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Command palette" })).toBeHidden();
  await setTheme(page, "light");
  await expect(page.locator(".app-shell.zero-layer-shell")).toHaveCount(0);
  await expect(page.locator(".zero-route-flare, .zero-anchor-dock, .zero-status-band")).toHaveCount(0);
});

test("Zero keeps one navigable panoramic shell at every breakpoint", async ({ page }, testInfo) => {
  await setInitialZeroDark(page);
  await openWorkspace(page, "/", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;

  await expect(page.getByRole("region", { name: "Zero Layer context" })).toHaveCount(0);
  await expect(page.locator("main#main-content")).toHaveCount(1);
  if (mobile) {
    await expect(page.getByRole("complementary", { name: "Primary navigation" })).toBeHidden();
    const navigation = page.getByRole("navigation", { name: "Mobile operator navigation" });
    await expect(navigation).toBeVisible();
    for (const label of ["Chat", "Terminal", "Activity", "More workbench views"]) {
      await expect(navigation.getByRole("button", { name: label, exact: true })).toBeVisible();
    }
  } else {
    await expect(page.getByRole("complementary", { name: "Primary navigation" })).toHaveCount(1);
    for (const label of ["Workbench", "Findings", "Reports", "Projects", "Settings"]) {
      await expect(page.getByRole("complementary", { name: "Primary navigation" }).getByRole("link", { name: label, exact: true })).toBeVisible();
    }
  }

  const geometry = await page.locator(".app-shell").evaluate((shell, mobileView) => {
    const viewport = { width: window.innerWidth, height: window.innerHeight };
    const bounds = (selector: string) => {
      const rect = shell.querySelector<HTMLElement>(selector)!.getBoundingClientRect();
      return { top: rect.top, right: rect.right, bottom: rect.bottom, left: rect.left, width: rect.width, height: rect.height };
    };
    return {
      viewport,
      shellOverflow: document.documentElement.scrollWidth > viewport.width || document.documentElement.scrollHeight > viewport.height,
      status: bounds(".top-bar"),
      main: bounds(".main-content"),
      navigation: bounds(mobileView ? ".mobile-companion-nav" : ".side-nav"),
    };
  }, mobile);
  expect(geometry.shellOverflow).toBe(false);
  expect(geometry.main.top - geometry.status.bottom).toBeLessThanOrEqual(10);
  for (const surface of [geometry.main, geometry.navigation]) {
    expect(surface.left).toBeGreaterThanOrEqual(0);
    expect(surface.right).toBeLessThanOrEqual(geometry.viewport.width + 1);
    expect(surface.top).toBeGreaterThanOrEqual(0);
    expect(surface.bottom).toBeLessThanOrEqual(geometry.viewport.height + 1);
    expect(surface.width).toBeGreaterThan(0);
    expect(surface.height).toBeGreaterThan(0);
  }

  const workbenchLink = mobile
    ? page.getByRole("navigation", { name: "Mobile operator navigation" }).getByRole("button", { name: "Chat", exact: true })
    : page.getByRole("complementary", { name: "Primary navigation" }).getByRole("link", { name: "Workbench", exact: true });
  if (testInfo.project.name.startsWith("mobile-webkit")) {
    const touchBounds = await workbenchLink.evaluate((element) => {
      const bounds = element.getBoundingClientRect();
      return { width: bounds.width, height: bounds.height };
    });
    expectTouchTarget(touchBounds.width);
    expectTouchTarget(touchBounds.height);
  } else {
    await workbenchLink.focus();
    const focusStyle = await workbenchLink.evaluate((element) => {
      const style = getComputedStyle(element);
      return { style: style.outlineStyle, width: Number.parseFloat(style.outlineWidth), color: style.outlineColor };
    });
    expect(focusStyle.style).toBe("solid");
    expect(focusStyle.width).toBeGreaterThanOrEqual(2);
    expect(focusStyle.color).not.toBe("rgba(0, 0, 0, 0)");
    await workbenchLink.evaluate((element) => element.blur());
  }

  if (testInfo.project.name !== "desktop") {
    await expect(page.locator(".container-terminal-live")).toBeVisible();
    if (mobile) await expect(page.locator(".mobile-workbench-focus")).toContainText("Terminal");
    await page.screenshot({ path: testInfo.outputPath("workbench-zero-dark-responsive.png"), fullPage: true });
  }

  const persistentSurface = mobile ? page.locator(".sessions-page") : page.locator(".persistent-terminal");
  await expect(persistentSurface).toBeVisible();
  await persistentSurface.evaluate((element) => { (window as typeof window & { __zeroTerminal?: Element }).__zeroTerminal = element; });
  // Phones reach universal search from the More tab.
  if (mobile) await page.getByRole("button", { name: "More workbench views" }).click();
  await page.getByRole("button", { name: "Search pages, actions, and settings" }).click();
  await page.getByRole("textbox", { name: "Search pages, actions, and settings" }).fill("Light theme");
  await page.getByRole("option", { name: /Appearance and theme/ }).click();
  const appearanceLens = page.getByRole("dialog", { name: "Appearance and theme" });
  await appearanceLens.getByRole("button", { name: /^Light$/ }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  expect(await persistentSurface.evaluate((element) => (window as typeof window & { __zeroTerminal?: Element }).__zeroTerminal === element)).toBe(true);
});

async function expectZeroDarkBackground(page: Page, selector: string, token: string) {
  const colors = await page.locator(selector).first().evaluate((element, variable) => {
    const probe = document.createElement("span");
    probe.style.backgroundColor = `var(${variable})`;
    document.body.append(probe);
    const expected = getComputedStyle(probe).backgroundColor;
    probe.remove();
    return { actual: getComputedStyle(element).backgroundColor, expected };
  }, token);
  expect(colors.actual, `${selector} should use ${token}`).toBe(colors.expected);
}

async function expectZeroDarkShellMaterials(page: Page) {
  await expect(page.locator(".app-shell")).toHaveClass(/zero-layer-shell/);
  await expectZeroDarkBackground(page, ".zero-status-band", "--canvas");
  await expectZeroDarkBackground(page, ".side-nav.zero-anchor-dock", "--surface");
  await expectZeroDarkBackground(page, ".main-content", "--canvas");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
}

for (const [name, route, heading] of workspaces) {
  test(`Zero Dark preserves the ${name} desktop hierarchy`, async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== "desktop", "Capture the representative desktop surface at its reference size.");
    await page.addInitScript(() => {
      localStorage.setItem("nebula.theme.paletteVersion", "2");
      localStorage.setItem("nebula.theme", "zero-dark");
    });
    await openWorkspace(page, route, heading);
    await expect(page.locator("html")).toHaveAttribute("data-theme", "zero-dark");
    await expectZeroDarkShellMaterials(page);
    await testInfo.attach(`${name}-zero-dark.png`, { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  });
}

test("Zero Dark preserves representative desktop overlays", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Capture the representative desktop surface at its reference size.");
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme.paletteVersion", "2");
    localStorage.setItem("nebula.theme", "zero-dark");
  });
  await openWorkspace(page, "/", "Workbench");
  await expectZeroDarkShellMaterials(page);
  await page.getByRole("button", { name: "Search pages, actions, and settings" }).click();
  await expect(page.getByRole("dialog", { name: "Command palette" })).toBeVisible();
  await expectZeroDarkBackground(page, ".command-palette", "--surface-raised");
  await testInfo.attach("workbench-zero-dark-command-palette.png", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });

  await page.keyboard.press("Escape");
  await page.keyboard.press("Control+Alt+i");
  await expect(page.getByRole("complementary", { name: "Activity inspector" })).toBeVisible();
  await expectZeroDarkBackground(page, ".activity-center.open", "--surface-raised");
  await testInfo.attach("workbench-zero-dark-activity-drawer.png", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  await page.getByRole("button", { name: "Close activity center" }).click();
});

test("Zero Dark preserves a representative resource dialog", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Capture the representative desktop surface at its reference size.");
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme.paletteVersion", "2");
    localStorage.setItem("nebula.theme", "zero-dark");
  });
  await openWorkspace(page, "/findings", "Findings");
  await page.getByRole("button", { name: "New finding" }).click();
  await expect(page.getByRole("dialog", { name: "Create candidate finding" })).toBeVisible();
  await expectZeroDarkBackground(page, ".modal-surface", "--surface-raised");
  await testInfo.attach("findings-zero-dark-dialog.png", { body: await page.screenshot({ fullPage: true }), contentType: "image/png" });
  await page.getByRole("button", { name: "Close candidate finding dialog" }).click();
});

test("Zero Dark preserves the appearance selector", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop", "Capture the representative desktop surface at its reference size.");
  await page.addInitScript(() => {
    localStorage.setItem("nebula.theme.paletteVersion", "2");
    localStorage.setItem("nebula.theme", "zero-dark");
  });
  await openWorkspace(page, "/settings#appearance-settings", "Settings");
  await expect(page.getByRole("link", { name: "Advanced settings" })).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".appearance-panel")).toBeVisible();
  await expectZeroDarkBackground(page, ".theme-options button[aria-pressed='true']", "--blue-muted");
  await testInfo.attach("settings-zero-dark-appearance.png", { body: await page.locator(".appearance-panel").screenshot(), contentType: "image/png" });
});

test("appearance time zone defaults to Eastern and persists a change", async ({ page }, testInfo) => {
  await openWorkspace(page, "/settings#appearance-settings", "Settings");
  const zone = page.locator("#appearance-settings").getByRole("combobox", { name: "Time zone for timestamps" });
  await expect(zone).toHaveValue("America/New_York");
  await expect(page.locator("#appearance-settings")).toContainText(/E[SD]T/);
  await zone.selectOption("UTC");
  await expect(page.locator("#appearance-settings")).toContainText(/UTC\./);
  expect(await page.evaluate(() => localStorage.getItem("nebula.time-zone"))).toBe("UTC");
  await page.reload();
  await expect(page.locator("#appearance-settings").getByRole("combobox", { name: "Time zone for timestamps" })).toHaveValue("UTC");
  await testInfo.attach("settings-time-zone.png", { body: await page.locator(".appearance-panel").screenshot(), contentType: "image/png" });
});

test("advanced settings keeps the binary inventory collapsed until requested", async ({ page }) => {
  await page.route(/\/api\/v1\/automation\/runtime(?:\?|$)/, async (route) => route.fulfill({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      configured: true,
      ready: true,
      detail: "Prepared runtime is ready",
      digest: `sha256:${"a".repeat(64)}`,
      runner_profile_id: "local",
      inventory: [
        { name: "nmap", path: "/usr/bin/nmap", version: "7.95" },
        { name: "sqlmap", path: "/usr/bin/sqlmap", version: "1.8" },
      ],
    }),
  }));
  await openWorkspace(page, "/settings#automation-settings", "Settings");
  await expect(page.getByRole("link", { name: "Advanced settings", exact: true })).toHaveAttribute("aria-current", "page");

  const inventory = page.locator(".inventory-panel details.inventory-disclosure");
  await expect(inventory).toHaveJSProperty("open", false);
  await expect(inventory.getByText("2", { exact: true })).toBeVisible();
  await expect(inventory.getByText("nmap", { exact: true })).toBeHidden();
  await inventory.locator("summary").click();
  await expect(inventory).toHaveJSProperty("open", true);
  await expect(inventory.getByText("nmap", { exact: true })).toBeVisible();
});

test("tool follow-up runtime lives in Settings and its Workbench toggles persist", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name === "narrow", "Compact Workbench toolbar toggles are intentionally desktop-only.");
  let postToolConfig = {
    suggest_next_steps: false,
    take_notes: false,
    backend_kind: "harness",
    provider_id: null,
    harness_profile_id: "harness-1",
    model: "gpt-5-codex",
    cloud_confirmed: false,
  };
  const harness = {
    ...entity,
    id: "harness-1",
    name: "Codex harness",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "codex",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "gpt-5-codex",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true, web_search: true, skills: true },
    capabilities: { models: ["gpt-5-codex"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "1.0" },
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/harnesses")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([harness]) });
      return;
    }
    if (path.endsWith("/engagements/scratch-project/post-tool-assistant")) {
      if (request.method() === "PUT") postToolConfig = request.postDataJSON() as typeof postToolConfig;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(postToolConfig) });
      return;
    }
    if (path.endsWith("/engagements/scratch-project/post-tool-results")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/", "Workbench");
  await expect(page.getByRole("combobox", { name: "Post-tool analysis backend" })).toHaveCount(0);
  await page.getByRole("button", { name: "Tool assistance" }).click();
  const suggestions = page.getByRole("checkbox", { name: "Suggest next steps" });
  await suggestions.click();
  await expect(suggestions).toBeChecked();
  await expect.poll(() => postToolConfig.suggest_next_steps).toBe(true);
  const enabledFeedback = page.getByRole("status").filter({ hasText: "Next-step suggestions" });
  await expect(enabledFeedback).toContainText("Next-step suggestions enabled");
  await expect(enabledFeedback.getByRole("link", { name: "Open Settings" })).toHaveCount(0);
  if (testInfo.project.name === "desktop") await expect(page.locator(".session-toolbar")).toHaveScreenshot("tool-follow-up-workbench-toolbar.png");

  await openWorkspace(page, "/settings#post-tool-assistant-settings", "Settings");
  const panel = page.locator("#post-tool-assistant-settings");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("combobox", { name: "Tool follow-up runtime" })).toHaveValue("harness:harness-1");
  await expect(panel.getByLabel("Tool follow-up model")).toHaveValue("gpt-5-codex");
  expect(await findPathologicalText(page)).toEqual([]);
  if (testInfo.project.name === "desktop") await expect(panel).toHaveScreenshot("tool-follow-up-settings.png");
});

test("tool follow-up toggles explain missing runtime setup", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name === "narrow", "Compact Workbench toolbar toggles are intentionally desktop-only.");
  let postToolConfig = {
    suggest_next_steps: false,
    take_notes: false,
    backend_kind: "provider" as const,
    provider_id: null,
    harness_profile_id: null,
    model: null,
    cloud_confirmed: false,
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/engagements/scratch-project/post-tool-assistant")) {
      if (request.method() === "PUT") postToolConfig = request.postDataJSON() as typeof postToolConfig;
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(postToolConfig) });
      return;
    }
    if (path.endsWith("/engagements/scratch-project/post-tool-results")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "[]" });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/", "Workbench");
  await page.getByRole("button", { name: "Tool assistance" }).click();
  const notes = page.getByRole("checkbox", { name: "Take notes" });
  await notes.click();

  await expect(notes).not.toBeChecked();
  expect(postToolConfig.take_notes).toBe(false);
  const feedback = page.getByRole("alert");
  await expect(feedback).toContainText("Analysis runtime required");
  await expect(feedback).toContainText("Choose an enabled model provider or agent harness in Settings");
  await expect(feedback.getByRole("link", { name: "Open Settings" })).toBeVisible();
  await expect(feedback).toHaveScreenshot("tool-follow-up-runtime-required.png");
});

test("Light preserves each critical workspace hierarchy", async ({ page }) => {
  test.setTimeout(60_000);
  for (const theme of ["light"] as const) {
    await openWorkspace(page, "/", "Workbench");
    await setTheme(page, theme);
    for (const [name, route, heading] of workspaces) {
      await openWorkspace(page, route, heading);
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      await expect(page).toHaveScreenshot(`${name}-${theme}.png`, { fullPage: true });
    }
  }
});

test("stabilization audit every primary workspace view", async ({ page }, testInfo) => {
  // This journey renders 24 full-page captures; software WebKit needs a larger
  // total budget while each interaction and geometry assertion stays unchanged.
  test.setTimeout(testInfo.project.name.includes("webkit") ? 300_000 : 150_000);
  const capture = async (name: string) => {
    await page.waitForTimeout(120);
    const overflow = await page.locator("body").evaluate(() => {
      const selector = [
        ".page",
        ".session-toolbar",
        ".session-layout",
        ".chat-context-bar",
        ".execution-history",
        ".workspace-browser",
        ".notes-panel",
        ".artifact-grid",
        ".report-empty-state",
        ".project-tabs",
        ".settings-tabs",
      ].join(", ");
      return [...document.querySelectorAll<HTMLElement>(selector)]
        .filter((element) => {
          const rect = element.getBoundingClientRect();
          const style = getComputedStyle(element);
          return rect.width > 0
            && rect.height > 0
            && style.display !== "none"
            && element.scrollWidth > element.clientWidth + 2;
        })
        .map((element) => `${element.tagName.toLowerCase()}.${element.className}: ${element.clientWidth}/${element.scrollWidth}`);
    });
    expect(overflow, `${name} contains horizontally clipped UI`).toEqual([]);
    const croppedActions = await page.locator(".toolbar-page-actions .button.primary").evaluateAll(buttons => buttons.flatMap(button => {
      const bounds = button.getBoundingClientRect();
      if (!bounds.width || !bounds.height) return [];
      const label = button.getAttribute("aria-label") || button.textContent?.trim() || "unnamed";
      const issues: string[] = [];
      const host = button.closest(".top-bar-page-actions, .top-bar-trailing-actions")!.getBoundingClientRect();
      if (bounds.left < host.left - 1 || bounds.right > host.right + 1) issues.push(`${label}: cropped button ${bounds.left}..${bounds.right}, host ${host.left}..${host.right}`);
      const inside = (box: DOMRect) => box.left >= bounds.left - 1 && box.right <= bounds.right + 1 && box.top >= bounds.top - 1 && box.bottom <= bounds.bottom + 1;
      const icon = button.querySelector("svg")?.getBoundingClientRect();
      if (!icon || icon.width < 12 || icon.height < 12 || !inside(icon)) issues.push(`${label}: cropped icon`);
      if (bounds.width < 44 || bounds.height < 44) issues.push(`${label}: undersized target`);
      const walker = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        if (!walker.currentNode.textContent?.trim()) continue;
        const range = document.createRange(); range.selectNodeContents(walker.currentNode);
        for (const rect of range.getClientRects()) if (rect.width && rect.height && !inside(rect)) issues.push(`${label}: cropped label`);
      }
      return issues;
    }));
    expect(croppedActions, `${name} has incomplete primary toolbar actions`).toEqual([]);
    // Phones drop the shell status cluster from the Workbench header.
    if (name === "workbench-assistant" && (page.viewportSize()?.width ?? 1440) > 760) {
      const network = page.getByRole("button", {name: /Terminal container public IP.*Show details/});
      await network.click();
      const dialog = page.getByRole("dialog", {name: "Terminal network address"});
      await expect(dialog.getByRole("textbox", {name: "Public IP address"})).not.toHaveValue("");
      await dialog.getByRole("button", {name: "Copy address", exact: true}).click();
      await expect(dialog.locator('[role="status"], [role="alert"]')).toBeVisible();
      expect((await new AxeBuilder({page}).include('[role="dialog"]').analyze()).violations).toEqual([]);
      await page.keyboard.press("Escape");
      await expect(dialog).toHaveCount(0);
      await expect(network).toBeFocused();
    }
    expect(await findPathologicalText(page), `${name} renders prose in a pathologically narrow column`).toEqual([]);
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true });
    // Optional, inert design snapshots use fixture data and never ship in the app.
    if (process.env.NEBULA_DESIGN_EXPORT_DIR) {
      const { mkdir, writeFile } = await import("node:fs/promises");
      const { join } = await import("node:path");
      const markup = await page.evaluate(() => {
        const copy = document.documentElement.cloneNode(true) as HTMLElement;
        copy.querySelectorAll("script").forEach(node => node.remove());
        const liveInputs = document.querySelectorAll("input, textarea, select");
        copy.querySelectorAll<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>("input, textarea, select").forEach((node, index) => {
          const live = liveInputs[index] as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;
          if (node instanceof HTMLTextAreaElement) node.textContent = live.value;
          else if (node instanceof HTMLInputElement) { node.setAttribute("value", live.value); if (node.checked) node.setAttribute("checked", ""); }
          else for (const option of node.options) option.toggleAttribute("selected", option.value === live.value);
        });
        return "<!doctype html>" + copy.outerHTML;
      });
      await mkdir(process.env.NEBULA_DESIGN_EXPORT_DIR, { recursive: true });
      await writeFile(join(process.env.NEBULA_DESIGN_EXPORT_DIR, `${name}.html`), markup);
    }

  };

  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  await openWorkspace(page, "/", "Workbench");
  for (const [name, label, view] of [
    ["workbench-terminal", "Terminal", "terminal"],
    ["workbench-code", "Workspace code editor", "code"],
    ["workbench-browser", "Project browser", "browser"],
    ["workbench-assistant", "Analyst chat", "chat"],
    ["workbench-files", "Workspace files", "workspace"],
    ["workbench-notes", "Project notes", "notes"],
    ["workbench-missions", "Autonomous missions", "missions"],
    ["workbench-activity", "Activity history", "activity"],
  ] as const) {
    if (mobile) await openWorkspace(page, `/?view=${view}`, "Workbench");
    else await page.getByRole("tab", { name: label, exact: true }).click();
    await capture(name);
  }

  for (const [name, route, heading] of [
    ["findings", "/findings", "Findings"],
    ["reports", "/reports", "Reports"],
    ["library", "/library", "Library"],
  ] as const) {
    await openWorkspace(page, route, heading);
    await capture(name);
  }

  await openWorkspace(page, "/project", "Scratch Project");
  for (const [name, label] of [
    ["project-overview", "Overview"],
    ["project-assets", "Assets"],
    ["project-evidence", "Evidence"],
    ["project-sources", "Sources"],
  ] as const) {
    await page.getByRole("button", { name: label, exact: true }).click();
    await capture(name);
  }

  await openWorkspace(page, "/settings#setup-settings", "Settings");
  for (const [name, label] of [
    ["settings-setup", "Setup"],
    ["settings-advanced", "Advanced settings"],
    ["settings-diagnostics", "Diagnostics settings and recent errors"],
  ] as const) {
    await page.getByRole("link", { name: label, exact: true }).click();
    await capture(name);
  }

  await page.getByRole("link", { name: "Advanced settings", exact: true }).click();
  for (const [name, label] of [
    ["settings-models", "Models"],
    ["settings-automation", "Automation"],
    ["settings-project-policy", "Project Policy"],
    ["settings-identity-security", "Identity & Security"],
    ["settings-release", "Release"],
  ] as const) {
    await page.locator("details.settings-group > summary", { hasText: label }).click();
    await expect(page.locator("details.settings-group[open]")).toHaveCount(1);
    await capture(name);
  }

  await page.locator("details.settings-group > summary", { hasText: "Models" }).click();
  const addProvider = page.getByRole("button", { name: "Add provider" });
  if (await addProvider.isEnabled()) {
    await addProvider.click();
    await expect(page.getByRole("dialog", { name: "Add model provider" })).toBeVisible();
    await capture("dialog-provider");
  }
});

test("Phosphor icon pack renders across every primary workspace", async ({ page }, testInfo) => {
  test.setTimeout(90_000);
  for (const [name, route, heading] of workspaces) {
    await openWorkspace(page, route, heading);
    const result = await page.locator("svg.lucide:visible").evaluateAll((icons) => ({
      count: icons.length,
      invalid: icons.flatMap((icon) => {
        const bounds = icon.getBoundingClientRect();
        const family = icon.getAttribute("data-icon-family");
        const weight = icon.getAttribute("data-icon-weight");
        const hasArtwork = Boolean(icon.querySelector("path, circle, rect, line, polyline, polygon, ellipse"));
        return family === "phosphor" && ["regular", "light"].includes(weight ?? "") && hasArtwork && bounds.width > 0 && bounds.height > 0
          ? [] : [icon.outerHTML.slice(0, 240)];
      }),
      duplicateIds: (() => {
        const ids = icons.flatMap(icon => [...icon.querySelectorAll("[id]")].map(node => node.id));
        return ids.filter((id, index) => ids.indexOf(id) !== index);
      })(),
    }));
    expect(result.count, `${name} should expose mapped interface glyphs`).toBeGreaterThan(0);
    expect(result.invalid, `${name} contains an unmapped or empty glyph`).toEqual([]);
    expect(result.duplicateIds, `${name} contains colliding SVG definition ids`).toEqual([]);
    if (name === "workbench") {
      const screenshotPath = process.env.NEBULA_ICON_SCREENSHOT_DIR
        ? (await import("node:path")).join(process.env.NEBULA_ICON_SCREENSHOT_DIR, `phosphor-${testInfo.project.name}.png`)
        : testInfo.outputPath(`phosphor-${testInfo.project.name}.png`);
      if (process.env.NEBULA_ICON_SCREENSHOT_DIR) await (await import("node:fs/promises")).mkdir(process.env.NEBULA_ICON_SCREENSHOT_DIR, { recursive: true });
      await page.screenshot({ path: screenshotPath, fullPage: true });
    }
  }
});

test("mobile Workbench navigation has one authority and no duplicate tab strip", async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 1440) > 760, "Mobile navigation contract");
  await openWorkspace(page, "/?view=activity", "Workbench");

  await expect(page.locator(".session-tabs")).toBeHidden();
  const navigation = page.getByRole("navigation", { name: "Mobile operator navigation" });
  await expect(navigation.locator('[aria-current="page"]')).toHaveCount(1);
  await expect(navigation.getByRole("button", { name: "Activity" })).toHaveAttribute("aria-current", "page");

  await navigation.getByRole("button", { name: "More workbench views" }).click();
  await expect(navigation.locator('[aria-current="page"]')).toHaveCount(1);
  await expect(navigation.getByRole("button", { name: "More workbench views" })).toHaveAttribute("aria-current", "page");
  await expect(navigation.getByRole("button", { name: "Activity" })).not.toHaveAttribute("aria-current", "page");
  await expect(page.locator(".session-toolbar")).toBeHidden();
  const more = page.getByRole("dialog", { name: "More" });
  await expect(more.getByRole("button", { name: "Focus mode" })).toBeVisible();

  await navigation.getByRole("button", { name: "Terminal", exact: true }).click();
  await expect(page).toHaveURL(/view=terminal/);
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Screenshot" })).toBeVisible();
  await expect(page.getByText("Continue this view on desktop", { exact: true })).toHaveCount(0);
  await expect(navigation.locator('[aria-current="page"]')).toHaveCount(1);
  await expect(navigation.getByRole("button", { name: "Terminal", exact: true })).toHaveAttribute("aria-current", "page");

  await navigation.getByRole("button", { name: "More workbench views" }).click();
  await more.getByRole("button", { name: "Code", exact: true }).click();
  await expect(page).toHaveURL(/view=code/);
  await expect(page.locator(".code-editor-panel")).toBeVisible();
  await expect(navigation.getByRole("button", { name: "More workbench views" })).toHaveAttribute("aria-current", "page");

  await navigation.getByRole("button", { name: "More workbench views" }).click();
  // Act in the very commit that reveals Browser, before React runs deferred
  // router work. Controls visible in that commit must already agree with the
  // URL, or their writes restore the previous view.
  await page.locator(".persistent-browser").evaluate((pane: HTMLElement) => {
    const observer = new MutationObserver(() => {
      if (pane.hidden) return;
      observer.disconnect();
      const engine = pane.querySelector<HTMLSelectElement>('select[aria-label="Browser engine"]');
      if (!engine) throw new Error("Browser engine selector is missing");
      engine.value = "native";
      engine.dispatchEvent(new Event("change", { bubbles: true }));
    });
    observer.observe(pane, { attributes: true, attributeFilter: ["hidden"] });
  });
  await more.getByRole("button", { name: "Browser", exact: true }).click();
  await expect(page).toHaveURL(/view=browser&browserEngine=native|browserEngine=native&view=browser/);
  await expect(page.locator(".persistent-code-editor")).toBeHidden();
  await expect(page.getByLabel("Browser engine")).toHaveValue("native");
  await expect(page.getByText("Browse from this device", { exact: true })).toBeVisible();
  await expect(page.getByText(/No target · Open a page to compare it with Project scope/)).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Web address" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Add to Sources" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Ask Nebula about the live page" })).toHaveCount(0);

  // History entries and deep links that omit `view` keep the current view.
  await page.evaluate(() => {
    history.pushState(null, "", `${location.pathname}?browserEngine=native`);
    dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(page).not.toHaveURL(/view=/);
  await expect(page.getByText("Browse from this device", { exact: true })).toBeVisible();
  await expect(page.locator(".persistent-code-editor")).toBeHidden();
  await expect(navigation.getByRole("button", { name: "More workbench views" })).toHaveAttribute("aria-current", "page");
});

test("phone shell keeps the terminal in its own tab and the chat edge to edge", async ({ page }, testInfo) => {
  test.skip((page.viewportSize()?.width ?? 1440) > 760, "Phone shell contract");
  const sent: string[] = [];
  await page.routeWebSocket("**/container-terminals/terminal-preview/ws**", (socket) => {
    socket.send(JSON.stringify({ type: "ready", reconnect_grace_seconds: 600, replay_max_bytes: 1_048_576 }));
    socket.onMessage((message) => { sent.push(String(message)); });
  });
  const approval = {
    ...entity, id: "approval-phone", engagement_id: "scratch-project", run_id: "run-phone", origin: "mission", status: "pending",
    risk_class: "active", requested_by: "Test runner", requested_at: entity.created_at, policy_rationale: "Run the focused tests", target: "workspace",
    exact_request: { tool_name: "run_command", arguments: {}, argv: ["pytest", "tests/test_ssh_environments.py", "-q"] },
  };
  let decision: string | undefined;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "phone-chat", engagement_id: "scratch-project", title: "Release checklist", backend: "provider", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/phone-chat/messages")) {
      await route.fulfill({ json: [{ ...entity, id: "phone-message", engagement_id: "scratch-project", session_id: "phone-chat", sequence: 1, role: "assistant", content: "Build first:\n\n```bash\nnpm run build\n```", citations: [], metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/phone-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else if (path.endsWith("/approvals")) {
      await route.fulfill({ json: decision ? [] : [approval] });
    } else if (path.endsWith(`/approvals/${approval.id}/decision`)) {
      decision = route.request().postDataJSON().decision;
      await route.fulfill({ json: { ...approval, status: "approved" } });
    } else await route.fallback();
  });
  const noOverflow = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
  const viewport = page.viewportSize()!;

  await openWorkspace(page, "/?view=terminal", "Workbench");
  const navigation = page.getByRole("navigation", { name: "Mobile operator navigation" });
  await navigation.getByRole("button", { name: "Terminal", exact: true }).click();
  await expect(navigation.getByRole("button", { name: "Terminal", exact: true })).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".top-bar")).toBeHidden();
  const terminal = page.locator(".container-terminal-live");
  await expect(terminal).toBeVisible({ timeout: 20_000 });
  await expect(page.locator(".terminal-connection-status")).toHaveAttribute("title", "Connected");
  const terminalBefore = (await terminal.boundingBox())!;
  expect(terminalBefore.width).toBeGreaterThanOrEqual(viewport.width - 2);

  // The key row supplies keys a phone keyboard lacks, without leaving the shell.
  const keys = page.getByRole("toolbar", { name: "Terminal keys" });
  await expect(keys).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("phone-terminal.png") });
  await keys.getByRole("button", { name: "Up arrow" }).click();
  await expect.poll(() => sent.some((frame) => frame.includes("\\u001b[A"))).toBe(true);
  const control = keys.getByRole("button", { name: "Control" });
  await control.click();
  await expect(control).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("textbox", { name: "Terminal input" }).pressSequentially("c");
  await expect.poll(() => sent.some((frame) => frame.includes("\\u0003"))).toBe(true);
  await expect(control).toHaveAttribute("aria-pressed", "false");

  // Ask opens a sheet over the shell instead of resizing it.
  await page.getByRole("button", { name: "Ask Assistant" }).click();
  const assistant = page.getByRole("complementary", { name: "Terminal Assistant" });
  await expect(assistant).toBeVisible();
  expect((await terminal.boundingBox())!.height).toBeGreaterThanOrEqual(terminalBefore.height - 2);
  await page.screenshot({ path: testInfo.outputPath("phone-terminal-ask.png") });
  await assistant.getByRole("button", { name: "Collapse terminal Assistant" }).click();
  await expect(assistant).toHaveCount(0);

  // Run from chat switches tabs; a phone never splits the chat.
  await navigation.getByRole("button", { name: "Chat", exact: true }).click();
  await page.getByRole("button", { name: "Open conversations" }).click();
  const drawer = page.getByRole("complementary", { name: "Conversations" });
  await expect(drawer).toBeVisible();
  const drawerBox = (await drawer.boundingBox())!;
  expect(drawerBox.x).toBeLessThanOrEqual(0.5);
  expect(drawerBox.width).toBeLessThan(viewport.width);
  await expect(drawer.getByRole("button", { name: /Switch project/ })).toBeVisible();
  await expect(drawer.getByRole("status")).toContainText("Connected");
  await drawer.getByRole("button", { name: /Release checklist Saved conversation/ }).click();
  await expect(drawer).toHaveCount(0);
  await expect(page).toHaveURL(/session=phone-chat/);
  await expect(page.getByRole("button", { name: /^Release checklist/ })).toBeVisible();
  await page.getByRole("button", { name: "Run bash code in terminal" }).click();
  await expect(page).toHaveURL(/view=terminal/);
  await expect(page.getByRole("region", { name: "Terminal beside chat" })).toHaveCount(0);
  await expect.poll(() => sent.some((frame) => frame.includes("npm run build\\r"))).toBe(true);

  await navigation.getByRole("button", { name: "Chat", exact: true }).click();
  await page.getByRole("button", { name: "Conversation actions" }).click();
  const actions = page.getByRole("menu", { name: "Conversation actions" });
  await expect(actions.getByRole("menuitem", { name: /Chat details/ })).toBeVisible();
  await expect(actions.getByRole("menuitem", { name: /Search messages/ })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(actions).toHaveCount(0);
  expect(await noOverflow()).toBe(true);

  // Activity leads with what needs the operator.
  await navigation.getByRole("button", { name: "Activity", exact: true }).click();
  const needsYou = page.getByRole("region", { name: "Needs you" });
  await expect(needsYou).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("phone-activity.png") });
  const card = needsYou.getByRole("article", { name: "Approval for run_command" });
  await expect(card.getByLabel("Exact request")).toHaveText("pytest tests/test_ssh_environments.py -q");
  await card.getByRole("button", { name: "Approve once" }).click();
  await expect.poll(() => decision).toBe("approve");
  await expect(needsYou).toHaveCount(0);

  // More replaces the sidebar on phones.
  await navigation.getByRole("button", { name: "More workbench views" }).click();
  const more = page.getByRole("dialog", { name: "More" });
  await expect(more.getByRole("button", { name: "Switch project" })).toBeVisible();
  const accessibility = await new AxeBuilder({ page }).include(".mobile-more-panel").analyze();
  expect(accessibility.violations).toEqual([]);
  await more.getByRole("button", { name: "Files", exact: true }).click();
  await expect(page).toHaveURL(/view=workspace/);
  await expect(page.getByRole("heading", { name: "Files", level: 2 })).toBeVisible();
  expect(await noOverflow()).toBe(true);
});

test("phone shell opens the sidebar drawer above resource inspectors", async ({ page }, testInfo) => {
  test.skip((page.viewportSize()?.width ?? 1440) > 760, "Phone shell contract");
  test.setTimeout(120_000);
  const project = "scratch-project";
  const finding = {
    ...entity, id: "finding-phone", engagement_id: project, title: "Reflected script injection",
    description: "Untrusted search input is reflected into an executable response context.", severity: "high",
    severity_rationale: "An unauthenticated remote user can execute script in another user's session.", status: "validated",
    asset_ids: [], evidence_ids: [], cve_ids: [], cwe_ids: [], verifier_id: null, verified_at: null,
  };
  const asset = { ...entity, id: "asset-phone", engagement_id: project, asset_type: "host", name: "edge-gateway", address: "10.20.0.5", hostname: "edge.internal", criticality: "high", exposed: true, tags: [], metadata: {} };
  const evidence = { ...entity, id: "evidence-phone", engagement_id: project, evidence_type: "screenshot", title: "Login bypass capture", description: "", asset_ids: [], captured_at: entity.created_at, metadata: {} };
  const source = { ...entity, id: "source-phone", engagement_id: project, name: "Rules of engagement", source_type: "document", status: "indexed", document_count: 3, metadata: {} };
  const libraryItem = { ...entity, id: "library-phone", name: "Web testing playbook", source_type: "document", status: "indexed", document_count: 2, metadata: {} };
  const lists: Record<string, unknown[]> = { "/findings": [finding], "/assets": [asset], "/evidence": [evidence], "/knowledge": [source], "/library/items": [libraryItem] };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const list = Object.keys(lists).find((suffix) => path.endsWith(suffix));
    if (request.method() === "GET" && list) return route.fulfill({ json: lists[list] });
    return route.fallback();
  });
  const inspectors = [
    { surface: `/projects/${project}/findings`, open: `Edit ${finding.title}`, title: finding.title, id: finding.id },
    { surface: `/projects/${project}/assets`, open: "Inspect", title: asset.name, id: asset.id },
    { surface: `/projects/${project}/evidence`, open: "Inspect", title: evidence.title, id: evidence.id },
    { surface: `/projects/${project}/sources`, open: "Inspect", title: source.name, id: source.id },
    { surface: "/library", open: "Inspect", title: libraryItem.name, id: libraryItem.id },
  ];
  const visit = (pathname: string) => page.evaluate((next) => {
    history.pushState({}, "", next);
    dispatchEvent(new PopStateEvent("popstate"));
  }, pathname);
  const layerAt = (point: { x: number; y: number }) => page.evaluate(({ x, y }) => {
    const hit = document.elementFromPoint(x, y);
    if (hit?.closest(".side-nav")) return "drawer";
    if (hit?.closest(".sidebar-scrim")) return "scrim";
    if (hit?.closest(".resource-inspector")) return "inspector";
    return hit ? `${hit.tagName.toLowerCase()}.${hit.getAttribute("class")}` : "nothing";
  }, point);
  // Phone projects tap; the narrow desktop project has no touch input.
  const press = (target: Locator, position?: { x: number; y: number }) => testInfo.project.use.hasTouch ? target.tap({ position }) : target.click({ position });
  const viewport = page.viewportSize()!;
  const drawer = page.getByRole("complementary", { name: "Primary navigation" });
  const scrim = page.getByRole("button", { name: "Close sidebar" });

  await openWorkspace(page, "/findings", "Findings");
  if (viewport.width <= 360) {
    for (const theme of ["zero-dark", "dark"] as const) {
      if (theme === "dark") await setTheme(page, theme);
      for (const inspector of inspectors) {
        await visit(inspector.surface);
        await page.getByRole("button", { name: inspector.open, exact: true }).click();
        const detail = `${inspector.surface}/${inspector.id}`;
        await expect.poll(() => page.evaluate(() => location.pathname)).toBe(detail);
        const panel = page.getByRole("complementary", { name: inspector.title });
        await expect(panel).toBeVisible();
        const back = page.getByRole("button", { name: "Workbench", exact: true });
        const bounds = await back.boundingBox();
        expect(bounds).not.toBeNull();
        await expect.poll(() => page.evaluate(({ x, y }) =>
          document.elementFromPoint(x, y)?.closest("button")?.getAttribute("aria-label"),
        { x: bounds!.x + bounds!.width / 2, y: bounds!.y + bounds!.height / 2 })).toBe("Workbench");
        await press(back);
        await expect(page).toHaveURL(new RegExp(`/projects/${project}/workbench`));
        await expect(panel).toHaveCount(0);
      }
    }
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Findings" }).click();
    await expect(page).toHaveURL(new RegExp(`/projects/${project}/findings$`));
    return;
  }
  for (const theme of ["zero-dark", "dark"] as const) {
    if (theme === "dark") await setTheme(page, theme);
    await expect(page.locator(".zero-anchor-dock")).toHaveCount(theme === "dark" ? 0 : 1);
    for (const [index, inspector] of inspectors.entries()) {
      await visit(inspector.surface);
      await page.getByRole("button", { name: inspector.open, exact: true }).click();
      const detail = `${inspector.surface}/${inspector.id}`;
      await expect.poll(() => page.evaluate(() => location.pathname)).toBe(detail);
      const panel = page.getByRole("complementary", { name: inspector.title });
      await expect(panel).toBeVisible();

      await press(page.getByRole("button", { name: "Show sidebar" }));
      await expect(page.getByRole("button", { name: "Hide sidebar" })).toHaveAttribute("aria-expanded", "true");
      const findingsLink = drawer.getByRole("link", { name: "Findings", exact: true });
      await expect(findingsLink).toBeInViewport({ ratio: 1 });
      // The drawer and its scrim, not the full-width inspector, receive taps.
      const link = (await findingsLink.boundingBox())!;
      await expect.poll(() => layerAt({ x: link.x + link.width / 2, y: link.y + link.height / 2 })).toBe("drawer");
      const edge = (await drawer.boundingBox())!;
      const outside = { x: (edge.x + edge.width + viewport.width) / 2, y: viewport.height / 2 };
      expect(outside.x).toBeGreaterThan(edge.x + edge.width);
      await expect.poll(() => layerAt(outside)).toBe("scrim");
      if (index === 0) await page.screenshot({ path: testInfo.outputPath(`${theme}-drawer-over-inspector.png`) });

      if (index === inspectors.length - 1) {
        // Navigation from the drawer still works over an open inspector.
        await press(findingsLink);
        await expect.poll(() => page.evaluate(() => location.pathname)).toBe(`/projects/${project}/findings`);
        await expect(page.getByRole("button", { name: "Show sidebar" })).toHaveAttribute("aria-expanded", "false");
        continue;
      }
      const scrimBox = (await scrim.boundingBox())!;
      await press(scrim, { x: outside.x - scrimBox.x, y: outside.y - scrimBox.y });
      await expect(page.getByRole("button", { name: "Show sidebar" })).toHaveAttribute("aria-expanded", "false");
      await expect(findingsLink).not.toBeInViewport();
      // Dismissing the drawer leaves the inspector and its route untouched.
      await expect(panel).toBeVisible();
      expect(await page.evaluate(() => location.pathname)).toBe(detail);
    }
  }
});

test("stabilization manual request workspace preserves drafts and keeps responses visible", async ({ page }, testInfo) => {
  await openWorkspace(page, "/?view=browser&browserTool=repeater", "Workbench");
  await page.getByLabel("Browser engine").selectOption("native");
  await page.getByRole("button", { name: "Research workbench" }).click();
  await expect(page.getByRole("button", { name: "View desktop connection" })).toBeVisible();
  await page.getByText("Profile lookup", { exact: true }).click();
  await expect(page.getByRole("heading", { name: "Response", exact: true })).toBeVisible();
  await expect(page.getByText("128 bytes", { exact: true })).toBeVisible();
  await page.getByLabel("Body", { exact: true }).fill("unsaved manual draft");
  await page.getByRole("button", { name: "Traffic", exact: false }).click();
  const panel = page.getByRole("complementary", { name: "Security Browser workspace", exact: true });
  await expect(panel).toHaveClass(/manual-tools/);
  const layout = panel.locator(".security-browser-layout");
  const layoutStyle = await layout.evaluate((element) => ({ display: getComputedStyle(element).display, columns: getComputedStyle(element).gridTemplateColumns }));
  if (layoutStyle.display === "grid") expect(layoutStyle.columns.split(" ").length).toBe(1);
  else expect(layoutStyle.display).toBe("flex");
  const trafficWidth = await panel.locator(".browser-traffic-workbench").evaluate((element) => element.getBoundingClientRect().width);
  if (testInfo.project.name === "desktop") expect(trafficWidth).toBeGreaterThan(500);
  else expect(trafficWidth).toBeGreaterThan(250);
  await page.getByRole("button", { name: "Repeater", exact: true }).click();
  await expect(page.getByLabel("Body", { exact: true })).toHaveValue("unsaved manual draft");
  await expect(page.getByRole("button", { name: /GET Profile lookup/ })).toHaveAttribute("aria-pressed", "true");
  const suite = page.locator(".browser-suite");
  expect(await suite.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  for (const control of [page.getByRole("button", { name: "New Repeater request" }), page.getByRole("button", { name: /GET Profile lookup/ })]) {
    const rect = await control.boundingBox();
    expect(rect?.height).toBeGreaterThanOrEqual(43.5);
  }
  await page.getByLabel("Body", { exact: true }).focus();
  await expect(page.getByLabel("Body", { exact: true })).toBeFocused();
  const axe = await new AxeBuilder({ page }).include(".browser-suite").analyze();
  expect(axe.violations).toEqual([]);
  await page.locator(".browser-suite").evaluate((element) => { for (let parent: HTMLElement | null = element as HTMLElement; parent; parent = parent.parentElement) parent.scrollTop = 0; });
  await testInfo.attach("manual-workspace", { body: await page.screenshot({ path: testInfo.outputPath("manual-workspace.png") }), contentType: "image/png" });
});

test("browser research tools expose durable workflows on paired clients", async ({ page }) => {
  await openWorkspace(page, "/?view=browser&browserTool=repeater", "Workbench");
  await page.getByLabel("Browser engine").selectOption("native");
  await page.getByRole("button", { name: "Research workbench" }).click();
  await expect(page.getByRole("heading", { name: "Repeater" })).toBeVisible();
  await expect(page.getByText("Profile lookup", { exact: true })).toBeVisible();
  await page.getByText("Profile lookup", { exact: true }).click();
  await expect(page.getByLabel("Headers")).toHaveValue("Accept: application/json");
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Save draft" })).toBeEnabled();
  await expect(page.getByText(/Sends require the paired desktop/i)).toBeVisible();
  await page.getByText("Result history (1)").click();
  await expect(page.getByText("128 bytes", { exact: false })).toBeVisible();

  await page.getByRole("button", { name: "Target", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Target map" })).toBeVisible();
  await expect(page.getByRole("button", {name: /Intruder|Automate/})).toHaveCount(0);

  const suite = page.locator(".browser-suite");
  expect(await suite.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  const axe = await new AxeBuilder({ page }).include(".browser-suite").analyze();
  expect(axe.violations).toEqual([]);
});

test("conversation switching keeps side panels adjustable and mobile drawers intact", async ({ page }) => {
  await installDetailsConversation(page);
  await openWorkspace(page, "/?view=chat&session=details-chat", "Workbench");
  const viewportWidth = page.viewportSize()?.width ?? 1440;

  if (viewportWidth <= 760) {
    await expect(page.getByRole("separator", { name: /Resize (conversations|conversation details)/ })).toHaveCount(0);
    await page.getByRole("button", { name: "Open conversations", exact: true }).click();
    const conversations = page.getByRole("complementary", { name: "Conversations" });
    await expect(conversations).toBeVisible();
    await expect(conversations.getByRole("separator")).toHaveCount(0);
    await conversations.getByRole("button", { name: "Hide conversations" }).click();
    await openSessionDetails(page);
    const drawer = page.getByRole("dialog", { name: "Conversation details" });
    await expect(drawer).toBeVisible();
    await expect(drawer.getByRole("separator")).toHaveCount(0);
    expect((await new AxeBuilder({ page }).include(".session-inspector").analyze()).violations).toEqual([]);
    return;
  }

  const showConversations = page.getByRole("button", { name: "Show conversations", exact: true });
  if (await showConversations.isVisible()) await showConversations.click();
  const conversations = page.getByRole("complementary", { name: "Conversations" });
  const conversationResize = conversations.getByRole("separator", { name: "Resize conversations" });
  await expect(conversationResize).toBeVisible();
  const conversationWidth = await conversations.evaluate((element) => element.getBoundingClientRect().width);
  const conversationHandleBox = await conversationResize.boundingBox();
  expect(conversationHandleBox).not.toBeNull();
  await page.mouse.move(conversationHandleBox!.x + 10, conversationHandleBox!.y + conversationHandleBox!.height / 2);
  await page.mouse.down();
  await page.mouse.move(conversationHandleBox!.x + 42, conversationHandleBox!.y + conversationHandleBox!.height / 2);
  await page.mouse.up();
  await expect.poll(() => conversations.evaluate((element) => Math.round(element.getBoundingClientRect().width))).toBe(Math.round(conversationWidth + 32));
  await conversationResize.focus();
  await page.keyboard.press("ArrowRight");
  await expect.poll(() => conversations.evaluate((element) => Math.round(element.getBoundingClientRect().width))).toBe(Math.round(conversationWidth + 56));
  await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.conversations.width"))).toBe(String(Math.round(conversationWidth + 56)));

  await openSessionDetails(page);
  if (viewportWidth <= 1100) {
    const drawer = page.getByRole("dialog", { name: "Conversation details" });
    await expect(drawer).toBeVisible();
    await expect(drawer.getByRole("separator")).toHaveCount(0);
    const columns = await page.locator(".session-layout.chat").evaluate((element) => getComputedStyle(element).gridTemplateColumns.split(" ").length);
    expect(columns).toBe(2);
    return;
  }

  const details = page.getByRole("complementary", { name: "Session inspector" });
  const detailsResize = details.getByRole("separator", { name: "Resize conversation details" });
  await expect(detailsResize).toBeVisible();
  const detailsWidth = await details.evaluate((element) => element.getBoundingClientRect().width);
  await detailsResize.focus();
  await page.keyboard.press("ArrowLeft");
  await expect.poll(() => details.evaluate((element) => Math.round(element.getBoundingClientRect().width))).toBe(Math.round(detailsWidth + 24));
  await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.session-inspector.width"))).toBe(String(Math.round(detailsWidth + 24)));
  expect(Math.round((await page.locator(".session-workspace").boundingBox())?.width ?? 0)).toBeGreaterThanOrEqual(420);
  expect((await new AxeBuilder({ page }).include(".session-layout.chat").analyze()).violations).toEqual([]);

  await page.reload();
  const restoreConversations = page.getByRole("button", { name: "Show conversations", exact: true });
  if (await restoreConversations.isVisible()) await restoreConversations.click();
  await expect(page.getByRole("complementary", { name: "Conversations" }).getByRole("separator", { name: "Resize conversations" })).toHaveAttribute("aria-valuenow", String(Math.round(conversationWidth + 56)));
  await expect(page.getByRole("complementary", { name: "Session inspector" }).getByRole("separator", { name: "Resize conversation details" })).toHaveAttribute("aria-valuenow", String(Math.round(detailsWidth + 24)));
});

test("Assistant session details use reloadable drawer navigation", async ({ page }) => {
  await installDetailsConversation(page);
  await openWorkspace(page, "/?view=chat&session=details-chat", "Workbench");
  await openSessionDetails(page);
  const drawer = (page.viewportSize()?.width ?? 1440) <= 1100
    ? page.getByRole("dialog", {name: "Conversation details"})
    : page.getByRole("complementary", {name: "Session inspector"});
  await expect(drawer).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.get("drawer")).toBe("context");
  await page.reload();
  await expect(drawer).toBeVisible();
  await page.getByRole("button", {name: "Close details"}).click();
  await expect(drawer).toHaveCount(0);
  await expect.poll(() => new URL(page.url()).searchParams.get("drawer")).toBeNull();
});

test("provider options explain the working ceiling beside the context window", async ({ page }) => {
  await openWorkspace(page, "/settings#models-settings", "Settings");
  const opener = page.getByRole("button", { name: "Add provider" });
  await opener.scrollIntoViewIfNeeded();
  await opener.click();
  const dialog = page.getByRole("dialog", { name: "Add model provider", exact: true });
  await expect(dialog).toBeVisible();
  await dialog.getByText("Advanced provider options").click();
  const field = dialog.getByLabel("Context window (tokens)");
  await field.scrollIntoViewIfNeeded();
  // A window above 200,000 is the opt-in to a larger working context.
  await expect(field).toHaveAccessibleDescription(
    "Leave blank to use the model's published window. Conversations are compacted by about 200,000 tokens even on larger windows; a value above 200,000 opts into a larger working context. A value here also caps the window.",
  );
  await expect(dialog.locator("#provider-window-help")).toBeVisible();
  expect(await dialog.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
});

test("provider and harness usage separates vendor balances from recorded turns", async ({ page }, testInfo) => {
  let refreshes = 0;
  await page.route("**/api/v1/runtime-usage*", async (route) => {
    if (new URL(route.request().url()).searchParams.get("refresh") === "true") refreshes += 1;
    const recorded = (input_tokens: number, output_tokens: number, turns: number) => ({
      input_tokens, output_tokens, total_tokens: input_tokens + output_tokens, cached_input_tokens: 0, turns,
      scope: "Nebula turns",
    });
    const vendor = (source: string, detail: string, balances: unknown[], windows: unknown[] = []) => ({
      state: "available", source, detail, checked_at: "2026-10-12T12:00:00Z", balances, windows, ordinary_usage_allowed: true,
    });
    await route.fulfill({ json: {
      generated_at: "2026-10-12T12:00:00Z",
      items: [
        { kind: "provider", profile_id: "router", name: "OpenRouter Research", provider_type: "openrouter", enabled: true,
          recorded: recorded(83120, 10900, 42), vendor: vendor("OpenRouter key", "This is the API key allowance, not the account's total credits.", [
            { label: "Key allowance", currency: "USD", remaining: refreshes ? 70 : 74.5, used: refreshes ? 30 : 25.5, limit: 100, note: "Key cap only" },
          ]) },
        { kind: "provider", profile_id: "deepseek", name: "DeepSeek", provider_type: "deepseek", enabled: true,
          recorded: recorded(22000, 4100, 12), vendor: vendor("DeepSeek account", "Available account balance, including granted and topped-up funds.", [
            { label: "Account balance", currency: "USD", remaining: 12.4 },
          ]) },
        { kind: "harness", profile_id: "codex", name: "Codex Studio", provider_type: "codex_app_server", enabled: true,
          recorded: recorded(385000, 21100, 69), vendor: vendor("Codex account", "Account rate-limit windows and credits reported by Codex. Resets do not guarantee access.", [
            { label: "Codex credits", remaining: 7.25, note: "Vendor credit units" },
          ], [{ label: "Included usage · Short window", used_percent: 100, duration_minutes: 300, resets_at: "2026-10-12T17:00:00Z" }]) },
        { kind: "harness", profile_id: "grok", name: "Grok Build", provider_type: "grok_acp", enabled: true,
          recorded: recorded(14800, 2300, 8), vendor: vendor("Grok account", "Prepaid credits are separate from included usage.", [
            { label: "Grok prepaid credits", remaining: 3.75, note: "Vendor credit units" },
          ], [{ label: "Shared Grok credits · Weekly", used_percent: 100 }]) },
      ],
    } });
  });
  await openWorkspace(page, "/settings#usage-settings", "Settings");
  const usage = page.getByRole("region", { name: "Provider and harness usage" });
  await expect(usage.getByRole("heading", { name: "Balances & activity" })).toBeVisible();
  const router = usage.getByRole("article", { name: "OpenRouter Research usage" });
  await expect(router).toContainText("$74.50");
  await expect(router).toContainText("not the account's total credits");
  await expect(usage.getByRole("article", { name: "Grok Build usage" })).toContainText("3.75");
  await expect(usage.getByRole("article", { name: "Grok Build usage" })).toContainText("0% left");
  await expect(usage.getByRole("article", { name: "Codex Studio usage" })).toContainText("7.25");
  await expect(usage.getByRole("article", { name: "Codex Studio usage" })).toContainText("0% left");
  const refresh = usage.getByRole("button", { name: "Refresh provider and harness usage" });
  const box = await refresh.boundingBox();
  expectTouchTarget(box?.width, "Usage refresh width");
  expectTouchTarget(box?.height, "Usage refresh height");
  expect(await usage.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("runtime-usage.png"), fullPage: true });
  await usage.getByRole("article", { name: "Codex Studio usage" }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath("runtime-usage-harnesses.png"), fullPage: false });
  await refresh.click();
  await expect(router).toContainText("$70.00");
  const accessibility = await new AxeBuilder({ page }).include("#runtime-usage").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("OpenRouter profile policy offers ZDR and allowed upstreams", async ({ page }) => {
  await page.route("**/api/v1/provider-catalog", route => route.fulfill({ json: [{
    flavor: "openrouter", adapter: "openai_compatible", display_name: "OpenRouter",
    local: false, default_base_url: "https://openrouter.ai/api/v1",
    suggested_key_env: "OPENROUTER_API_KEY", support_tier: "native",
  }] }));
  await page.route("**/api/v1/providers/openrouter/upstream-providers", route => route.fulfill({ json: [
    { name: "Relace", slug: "relace" }, { name: "Wafer", slug: "wafer" },
  ] }));
  await openWorkspace(page, "/settings#models-settings", "Settings");
  await page.getByRole("button", { name: "Add provider" }).click();
  const dialog = page.getByRole("dialog", { name: "Add model provider" });
  const zdr = dialog.getByRole("checkbox", { name: /Require zero data retention/ });
  await expect(zdr).not.toBeChecked();
  await zdr.check();
  await dialog.locator(".upstream-providers > summary").click();
  await dialog.getByRole("checkbox", { name: "Relace" }).check();
  await expect(dialog.getByRole("checkbox", { name: "Wafer" })).not.toBeChecked();
  await expect(dialog.getByLabel("Allowed upstream providers")).toContainText("Relace");
  expect(await dialog.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
});

test("knowledge model banner follows the relevance model download and explains its failure", async ({ page }, testInfo) => {
  const MiB = 1024 * 1024;
  let reranker: Record<string, unknown> = {
    state: "downloading",
    model: "mixedbread-ai/mxbai-rerank-xsmall-v1",
    revision: "b5c6e9da73abc3711f593f705371cdbe9e0fe422",
    downloaded_bytes: 24 * MiB,
    total_bytes: 96 * MiB,
    detail: null,
  };
  let statusReads = 0;
  await page.route("**/api/v1/knowledge/index-status", async (route) => {
    statusReads += 1;
    await route.fulfill({ json: {
      backend: "chromadb",
      state: "ready",
      model: "all-MiniLM-L6-v2",
      downloaded_bytes: 80 * MiB,
      total_bytes: 80 * MiB,
      detail: null,
      reranker,
    } });
  });
  await openWorkspace(page, "/project?view=sources", "Knowledge");
  const banner = page.locator(".knowledge-model-status");
  await expect(banner).toHaveAttribute("role", "status");
  await expect(banner).toContainText("Downloading the local relevance model");
  await expect(banner).toContainText("24.0 MiB of 96.0 MiB downloaded · 25%");
  const progress = banner.getByRole("progressbar", { name: "Relevance model download" });
  await expect(progress).toHaveAttribute("aria-valuenow", String(24 * MiB));
  const filled = () => progress.evaluate((track) => (track.firstElementChild as HTMLElement).getBoundingClientRect().width / track.getBoundingClientRect().width);
  await expect.poll(filled).toBeCloseTo(0.25, 2);
  const fits = () => page.evaluate(() => {
    const element = document.querySelector(".knowledge-model-status");
    const rect = element?.getBoundingClientRect();
    return Boolean(rect && rect.left >= 0 && rect.right <= innerWidth + 1)
      && document.documentElement.scrollWidth <= innerWidth + 1;
  });
  expect(await fits()).toBe(true);

  // No upload is running: the page follows the background download itself.
  reranker = { ...reranker, downloaded_bytes: 72 * MiB };
  await expect(banner).toContainText("72.0 MiB of 96.0 MiB downloaded · 75%");
  await expect.poll(filled).toBeCloseTo(0.75, 2);
  reranker = { ...reranker, state: "error", detail: "the relevance model download failed" };
  await expect(banner).toContainText("Relevance check unavailable");
  await expect(banner).toContainText("The relevance model download failed. Knowledge still works: chats attach the nearest sources without the relevance check. Nebula tries again when knowledge is next used, 10 minutes after this failure.");
  await expect(banner.getByRole("progressbar")).toHaveCount(0);
  expect(await fits()).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("knowledge-relevance-model-failure.png") });

  // A failed model is not polled; once both models are ready the banner is gone.
  const readsAfterFailure = statusReads;
  await page.waitForTimeout(1_500);
  expect(statusReads).toBe(readsAfterFailure);
  reranker = { ...reranker, state: "ready", downloaded_bytes: 96 * MiB, detail: null };
  await openWorkspace(page, "/findings", "Findings");
  await openWorkspace(page, "/project?view=sources", "Knowledge");
  await expect.poll(() => statusReads).toBeGreaterThan(readsAfterFailure);
  await expect(banner).toHaveCount(0);
});

test("stabilization audit primary mutation dialogs through the shared dialog contract", async ({ page }, testInfo) => {
  test.setTimeout(120_000);
  const captureDialog = async (name: string, opener: ReturnType<Page["getByRole"]>, dialogName: string) => {
    await opener.scrollIntoViewIfNeeded();
    await opener.click();
    const dialog = page.getByRole("dialog", { name: dialogName, exact: true });
    await expect(dialog).toBeVisible();
    await expect.poll(() => dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);
    const bounds = await dialog.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      return { top: rect.top, left: rect.left, right: rect.right, bottom: rect.bottom, viewportWidth: innerWidth, viewportHeight: innerHeight };
    });
    expect(bounds.left).toBeGreaterThanOrEqual(0);
    expect(bounds.top).toBeGreaterThanOrEqual(0);
    expect(bounds.right).toBeLessThanOrEqual(bounds.viewportWidth + 1);
    expect(bounds.bottom).toBeLessThanOrEqual(bounds.viewportHeight + 1);
    await page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true });
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect.poll(() => opener.evaluate((element) => element === document.activeElement)).toBe(true);
  };

  await openWorkspace(page, "/findings", "Findings");
  await captureDialog("dialog-finding", page.getByRole("button", { name: "New finding" }), "Create candidate finding");

  await openWorkspace(page, "/reports", "Reports");
  await captureDialog("dialog-report", page.getByRole("button", { name: "New report" }), "New report");

  await openWorkspace(page, "/project?view=assets", "Assets");
  await captureDialog("dialog-asset", page.getByRole("button", { name: "Add asset" }), "Add asset");

  await openWorkspace(page, "/project?view=evidence", "Evidence");
  await captureDialog("dialog-evidence", page.getByRole("button", { name: "Add evidence" }), "Add evidence");

  await openWorkspace(page, "/project?view=sources", "Knowledge");
  await captureDialog("dialog-source-url", page.getByRole("button", { name: "Add URL" }), "Add source from URL");

  await openWorkspace(page, "/settings#models-settings", "Settings");
  await captureDialog("dialog-provider", page.getByRole("button", { name: "Add provider" }), "Add model provider");

  await openWorkspace(page, "/settings#automation-settings", "Settings");
  await captureDialog("dialog-claude", page.getByRole("button", { name: "Add Claude" }), "Add Claude");
  await captureDialog("dialog-grok", page.getByRole("button", { name: "Add Grok" }), "Add Grok ACP");
  await captureDialog("dialog-codex", page.getByRole("button", { name: "Add Codex" }), "Add Codex");
  await captureDialog("dialog-mcp", page.getByRole("button", { name: "Add MCP server" }), "Add MCP server");

  await openWorkspace(page, "/settings#identity-security-settings", "Settings");
  await captureDialog("dialog-operator", page.getByRole("button", { name: "Add operator" }), "Add operator");
});

test("stabilization audit primary mutation dialogs keep their buttons clear of the selected-text toolbar", async ({ page }) => {
  await openWorkspace(page, "/project?view=assets", "Assets");
  await page.getByRole("button", { name: "Add asset" }).click();
  const dialog = page.getByRole("dialog", { name: "Add asset", exact: true });
  await expect(dialog).toBeVisible();
  await dialog.getByLabel("Name", { exact: true }).fill("web-frontend-01");
  // The last field sits directly above the footer, where the toolbar used to land.
  const tags = dialog.getByLabel("Tags", { exact: true });
  await tags.fill("production, api");
  await tags.dblclick();
  const toolbar = page.getByRole("toolbar", { name: "Selected text actions" });
  await expect(toolbar).toBeVisible();
  const viewport = page.viewportSize()!;
  const bar = (await toolbar.boundingBox())!;
  expect(bar.x).toBeGreaterThanOrEqual(0);
  expect(bar.y).toBeGreaterThanOrEqual(0);
  expect(bar.x + bar.width).toBeLessThanOrEqual(viewport.width);
  expect(bar.y + bar.height).toBeLessThanOrEqual(viewport.height);
  // Every dialog command is still the element drawn at its centre.
  for (const label of ["Cancel", "Add asset", "Close asset dialog"]) {
    const bounds = (await dialog.getByRole("button", { name: label, exact: true }).boundingBox())!;
    const hit = await page.evaluate(({ x, y }) => {
      const button = document.elementFromPoint(x, y)?.closest("button");
      return button?.getAttribute("aria-label") || button?.textContent?.trim();
    }, { x: bounds.x + bounds.width / 2, y: bounds.y + bounds.height / 2 });
    expect(hit).toBe(label);
  }
  // A press where Cancel is drawn reaches Cancel, not a toolbar action such as Take note.
  const cancel = (await dialog.getByRole("button", { name: "Cancel", exact: true }).boundingBox())!;
  const assetsUrl = page.url();
  await page.mouse.click(cancel.x + cancel.width / 2, cancel.y + cancel.height / 2);
  await expect(dialog).toBeHidden();
  await expect(page).toHaveURL(assetsUrl);
});

test("product typography and touch contracts hold on primary surfaces", async ({ page }) => {
  for (const [, route, heading] of workspaces) {
    await openWorkspace(page, route, heading);
    await expect.poll(() => page.evaluate(async () => {
      const [uiFaces, monoFaces] = await Promise.all([
        document.fonts.load('13px "Geist Variable"', "Nebula interface"),
        document.fonts.load('12px "Geist Mono Variable"', "sha256:0123456789abcdef"),
      ]);
      await document.fonts.ready;
      return uiFaces.length > 0 && monoFaces.length > 0;
    })).toBe(true);
    const typography = await page.locator("body").evaluate((body) => {
      const visible = (element: HTMLElement) => {
        const rect = element.getBoundingClientRect();
        const style = getComputedStyle(element);
        return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
      };
      const checks: Array<[string, number]> = [
        ["small, .eyebrow, .section-kicker, .count-badge, .status-badge, .data-table th", 11],
        [".panel-header p, .section-heading p, .empty-state p, .provider-message", 12],
        ["button, input, textarea, select, .text-link", 13],
      ];
      const scaleViolations = checks.flatMap(([selector, minimum]) => [...document.querySelectorAll<HTMLElement>(selector)]
        .filter(visible)
        .filter((element) => Number.parseFloat(getComputedStyle(element).fontSize) + .01 < minimum)
        .map((element) => `${selector}: ${element.className || element.tagName}=${getComputedStyle(element).fontSize}`));
      const weightViolations = [...document.querySelectorAll<HTMLElement>("body *")]
        .filter(visible)
        .filter((element) => ![400, 500, 600, 700].includes(Number.parseInt(getComputedStyle(element).fontWeight, 10)))
        .map((element) => `${element.className || element.tagName}=${getComputedStyle(element).fontWeight}`);
      const uiFamily = getComputedStyle(body).fontFamily;
      const monoProbe = document.createElement("code");
      monoProbe.textContent = "font-probe";
      body.append(monoProbe);
      const monoFamily = getComputedStyle(monoProbe).fontFamily;
      monoProbe.remove();
      return { scaleViolations, weightViolations, uiFamily, monoFamily };
    });
    expect(typography.scaleViolations, `${route} violates the semantic type scale`).toEqual([]);
    expect(typography.weightViolations, `${route} uses a weight outside the four-role typography contract`).toEqual([]);
    expect(typography.uiFamily).toContain("Geist Variable");
    expect(typography.monoFamily).toContain("Geist Mono Variable");
  }

  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    await openWorkspace(page, "/?view=activity", "Workbench");
    const undersized = await page.locator(".mobile-companion-nav button, .settings-tabs a, .page .icon-button").evaluateAll((elements) => elements
      .filter((element) => {
        const rect = element.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && getComputedStyle(element).display !== "none";
      })
      .filter((element) => element.getBoundingClientRect().width < 43.5 || element.getBoundingClientRect().height < 43.5)
      .map((element) => `${element.tagName.toLowerCase()}.${(element as HTMLElement).className}`));
    expect(undersized, "Mobile primary controls must provide 44px touch targets").toEqual([]);
  }
});

test("shared actions keep sleek geometry without weakening touch targets", async ({ page }) => {
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  for (const [route, name] of [["/findings", "New finding"], ["/?view=chat", "New chat"]] as const) {
    await openWorkspace(page, route, route === "/findings" ? "Findings" : "Workbench");
    // Phones keep status in the conversation drawer and drop the shell status cluster.
    if (!mobile) {
      const connection = page.getByRole("button", { name: "Nebula Core ready" });
      const publicIp = page.getByRole("button", { name: /Terminal container public IP 203\.0\.113\.42/ });
      await expect(publicIp).toBeVisible();
      expect(await connection.evaluate((element) => element.nextElementSibling?.getAttribute("aria-label"))).toContain("203.0.113.42");
    }
    const action = page.getByRole("button", { name, exact: true }).first();
    await expect(action).toBeVisible();
    const resting = await action.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      const style = getComputedStyle(element);
      return {
        width: rect.width,
        height: rect.height,
        radius: Number.parseFloat(style.borderRadius),
        fontSize: Number.parseFloat(style.fontSize),
        shadow: style.boxShadow,
        // Named header actions keep 44px targets at every size (docs/design/top-bar-actions.md).
        headerAction: Boolean(element.closest(".toolbar-page-actions")),
      };
    });
    const touchSized = mobile || resting.headerAction;
    expect(resting.height).toBeGreaterThanOrEqual(touchSized ? 43.5 : 33.5);
    expect(resting.height).toBeLessThanOrEqual(touchSized ? 44.5 : 36.5);
    expect(resting.radius).toBeLessThanOrEqual(8);
    expect(resting.fontSize).toBeGreaterThanOrEqual(13);
    expect(resting.shadow).toBe("none");

    await action.hover();
    const hovered = await action.boundingBox();
    expect(hovered?.width).toBeCloseTo(resting.width, 1);
    expect(hovered?.height).toBeCloseTo(resting.height, 1);
  }
});

test("calm structure avoids duplicate hierarchy and decorative nesting", async ({ page }) => {
  for (const [, route, heading] of workspaces) {
    await openWorkspace(page, route, heading);
    const contract = await page.locator("body").evaluate(() => {
      const visible = (element: HTMLElement) => {
        const rect = element.getBoundingClientRect();
        const style = getComputedStyle(element);
        return rect.width > 0 && rect.height > 0 && style.display !== "none" && style.visibility !== "hidden";
      };
      const primaryActions = [...document.querySelectorAll<HTMLElement>(".top-bar-page-actions .button.primary, .top-bar-trailing-actions .button.primary, .page > .page-header .button.primary")].filter(visible);
      const activePrimaryNavigation = [...document.querySelectorAll<HTMLElement>(".side-nav .nav-item.active, .mobile-companion-nav [aria-current='page']")].filter(visible);
      const nestedFrames = [...document.querySelectorAll<HTMLElement>(".standard-empty-state, .data-panel, .session-workspace, .settings-group-body")]
        .filter(visible)
        .flatMap((element) => {
          let ancestor = element.parentElement;
          let frames = 0;
          while (ancestor && ancestor.matches("#main-content *")) {
            const style = getComputedStyle(ancestor);
            if ([style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth].some((width) => Number.parseFloat(width) > 0)) frames += 1;
            ancestor = ancestor.parentElement;
          }
          return frames > 1 ? [`${element.className || element.tagName}: ${frames} bordered ancestors`] : [];
        });
      return { primaryActions: primaryActions.length, activePrimaryNavigation: activePrimaryNavigation.length, nestedFrames };
    });
    expect(contract.primaryActions, `${route} exposes duplicate primary actions`).toBeLessThanOrEqual(1);
    expect(contract.activePrimaryNavigation, `${route} exposes duplicate active primary navigation`).toBeLessThanOrEqual(1);
    expect(contract.nestedFrames, `${route} contains decorative frame nesting`).toEqual([]);
  }
});

test("browser Assistant keeps LAN page while headless security is enabled", async ({ page }) => {
  await installTruthfulCore(page);
  await page.route("**/api/v1/desktop-browser-mode", route => route.fulfill({
    json: { one_browser_cutover: false, agent_security_enabled: true },
  }));
  await page.route("**/api/v1/engagements/scratch-project/browser-companion*", route => route.fulfill({
    json: { session_id: "lan-browser", tabs: [{ id: "tab-1", url: "https://example.com/", title: "Example" }], active_tab_id: "tab-1" },
  }));
  await page.route("**/api/v1/browser-companion/lan-browser/**", route => {
    const path = new URL(route.request().url()).pathname;
    const json = path.endsWith("/operations") ? { tabs: [{ id: "tab-1", url: "https://example.com/", title: "Example" }] }
      : path.endsWith("/control") ? { paused: true, approval_policy: "on_boundary" } : [];
    return route.fulfill({ json });
  });
  await page.route("**/api/v1/engagements/scratch-project/browser-automation", route => route.fulfill({
    json: { leases: [], commands: [], rules: [] },
  }));

  await openWorkspace(page, "/?view=browser", "Workbench");
  await expect(page.getByLabel("Browser engine")).toHaveValue("managed");
  await expect(page.getByRole("region", { name: "Assistant browser" })).toBeVisible();
  const disclosure = page.locator(".server-security-dashboard > summary");
  await expect(disclosure).toBeVisible();
  const bounds = await disclosure.boundingBox();
  expectTouchTarget(bounds?.height, "Agent security disclosure");
  await disclosure.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("region", { name: "Security dashboard" })).toBeVisible();
  await expect(page.getByText("No agent security session yet.", { exact: false })).toBeVisible();
});

for (const degradedBrowserCore of [false, true]) {
test(`browser Assistant stays beside the page through an answer and follow-up${degradedBrowserCore ? " with degraded Core" : ""}`, async ({ page, browserName }) => {
  test.setTimeout(browserName === "webkit" ? 180000 : 90000);
  let restartNoticePending = !degradedBrowserCore;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (degradedBrowserCore && path.endsWith("/health")) {
      await route.fulfill({ json: { status: "degraded", version: "3.0.0", mode: "local", runner: "unavailable", diagnostics: { writable: false, degraded: true } } });
      return;
    }
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [{ ...entity, id: "browser-provider", name: "Browser provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true, secret_ref: null, model_allowlist: ["browser-model"], capabilities: { streaming: true }, privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "browser-model" } }] });
    } else if (path.endsWith("/handoffs") && route.request().method() === "POST") {
      await route.fulfill({ json: { ...entity, id: "browser-selection-handoff", ...route.request().postDataJSON(), status: "pending" } });
    } else if (path.endsWith("/browser-companion")) {
      const pageStateReset = restartNoticePending;
      restartNoticePending = false;
      await route.fulfill({ json: { session_id: "browser-session", page_state_reset: pageStateReset, tabs: [{ id: "tab-1", url: "https://example.test/", title: "Example" }] } });
    } else if (path.endsWith("/browser-companion/browser-session/operations")) {
      if (route.request().postDataJSON()?.operation === "tabs") {
        await route.fulfill({ json: { tabs: [{ id: "tab-1", url: "https://example.test/", title: "Example" }] } });
        return;
      }
      await route.fulfill({ json: { url: "https://example.test/", title: "Example", text: "The page has a Save button.\n\n" + "Additional bounded page context for reviewing the selected control. ".repeat(90), page_revision: "page-1", captured_at: "2026-09-07T12:00:00Z", elements: [] } });
    } else if (path.includes("/browser-companion/")) {
      await route.fulfill({ json: path.endsWith("/actions") || path.endsWith("/credentials") || path.endsWith("/files") ? [] : {} });
    } else if (path.endsWith("/chat/completions")) {
      const body = route.request().postDataJSON();
      const answer = body.session_id
        ? "Yes, that is the same page context.\n\n" + "The historical attachment remains available for this follow-up. ".repeat(80) + "\n\nhttps://example.test/" + "long-path-segment".repeat(70)
        : "The Save button saves your changes.";
      const frames = [
        { type: "started", provider_id: "browser-provider", model: "browser-model", session_id: "browser-chat", turn_id: "browser-turn" },
        { type: "delta", delta: answer },
        { type: "done", provider_id: "browser-provider", model: "browser-model", session_id: "browser-chat", turn_id: "browser-turn", message: { id: "browser-answer", role: "assistant", content: answer }, usage: { input_tokens: 10, output_tokens: 10, total_tokens: 20 }, finish_reason: "stop", citations: [] },
      ];
      await route.fulfill({ contentType: "text/event-stream", body: frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join("") + "data: [DONE]\n\n" });
    } else await route.fallback();
  });
  await openWorkspace(page, "/?view=browser", "Workbench");
  await expect(page.getByLabel("Browser engine")).toHaveValue("managed");
  await expect(page.getByText("Page keyboard", { exact: true })).toHaveCount(0);
  const toggleAssistant = page.getByRole("button", { name: "Assistant", exact: true });
  await expect(toggleAssistant).toHaveAttribute("aria-expanded", "false");
  await toggleAssistant.focus();
  // Touch-first devices only show tooltips for keyboard focus, never after a tap.
  if (await page.evaluate(() => matchMedia("(hover: none)").matches)) {
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  } else {
    await expect(page.getByRole("tooltip")).toHaveText("Toggle Assistant");
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  }
  await expect(page.getByRole("complementary", { name: "Browser Assistant", exact: true })).toHaveCount(0);
  await toggleAssistant.click();
  await expect(toggleAssistant).toHaveAttribute("aria-expanded", "true");
  const openedAssistant = page.getByRole("complementary", { name: "Browser Assistant", exact: true });
  if (!degradedBrowserCore) {
    const browserViewer = page.getByRole("region", { name: "Assistant browser", exact: true });
    await expect(browserViewer.getByText(/The browser restarted/)).toBeVisible();
  }
  const assistantResize = openedAssistant.getByRole("separator", { name: "Resize Browser Assistant" });
  if (await openedAssistant.locator(".browser-assistant-sheet").count() === 0 && await openedAssistant.evaluate((element) => !element.classList.contains("browser-assistant-sheet"))) {
    await expect(assistantResize).toBeVisible();
    const initialWidth = (await openedAssistant.boundingBox())!.width;
    await assistantResize.focus();
    await page.keyboard.press("ArrowLeft");
    await expect.poll(async () => (await openedAssistant.boundingBox())!.width).toBeGreaterThan(initialWidth);
    await expect.poll(() => page.evaluate(() => localStorage.getItem("nebula.browser-assistant-panel.width"))).not.toBeNull();
  } else {
    await expect(assistantResize).toHaveCount(0);
  }
  await page.getByRole("button", { name: "Collapse browser Assistant" }).click();
  await expect(toggleAssistant).toBeFocused();
  await expect(toggleAssistant).toHaveAttribute("aria-expanded", "false");

  if (await page.locator(".browser-assistant-sheet").count()) await page.getByRole("button", { name: "Collapse browser Assistant" }).click();
  if (!degradedBrowserCore) {
    const browserViewer = page.getByRole("region", { name: "Assistant browser", exact: true });
    await browserViewer.getByRole("alert").getByRole("button", { name: "Reconnect view", exact: true }).click();
    await expect(browserViewer.getByText(/The browser restarted/)).toHaveCount(0);
  }
  const browserToolbar = page.locator(".managed-browser-toolbar");
  for (const name of ["Reconnect view", "Ask about page"]) {
    const action = browserToolbar.getByRole("button", { name, exact: true });
    await expect(action.locator("svg")).toBeVisible();
    await expect(action).toHaveText("");
    await expect.poll(() => action.evaluate((element) => {
      const title = element.getAttribute("title");
      if (title) return title;
      return (element.getAttribute("aria-describedby") ?? "").split(/\s+/).map(id => document.getElementById(id)?.textContent ?? "").join(" ").trim();
    })).toMatch(/.+/);
    const bounds = await action.boundingBox();
    expectTouchTarget(bounds?.width);
    expectTouchTarget(bounds?.height);
  }
  const pageSurface = page.locator(".managed-browser-screen");
  const expandedPage = await pageSurface.boundingBox();
  const browserBounds = await page.locator(".persistent-browser > .integrated-browser-page").boundingBox();
  expect(expandedPage!.height).toBeGreaterThanOrEqual(160);
  expect(expandedPage!.y - browserBounds!.y).toBeLessThan(205);
  await expect(page.getByLabel("Browser address")).toHaveAttribute("readonly", "");
  await page.getByRole("button", { name: "Hide browser controls", exact: true }).click();
  await expect(page.getByLabel("Browser address")).toBeHidden();
  const collapsedPage = await pageSurface.boundingBox();
  expect(expandedPage!.y - collapsedPage!.y).toBeGreaterThan(70);
  expect(collapsedPage!.height).toBeGreaterThanOrEqual(expandedPage!.height);
  await page.getByRole("button", { name: "Show browser controls", exact: true }).click();
  await expect(page.getByLabel("Browser address")).toHaveAttribute("readonly", "");
  await expect(page.getByLabel("Page viewport")).toHaveCount(0);
  await page.screenshot({ path: test.info().outputPath("quiet-browser.png") });
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Resume assistant control", exact: true }).click();
  await expect(page.getByRole("button", { name: "Stop assistant control", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "Ask about page", exact: true }).click();
  await expect(page.getByRole("button", { name: "Stop assistant control", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "Stop assistant control", exact: true }).click();
  await expect(page.getByRole("button", { name: "Resume assistant control", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "Ask about page", exact: true }).click();
  await expect(page.getByRole("region", { name: "Browser context preview" })).toContainText("Save button");
  const contextPreview = page.getByRole("region", { name: "Browser context preview" });
  const previewHeight = (await contextPreview.boundingBox())!.height;
  await page.getByRole("button", { name: "Collapse page context" }).click();
  await expect(page.getByRole("button", { name: "Attach to Assistant", exact: true })).toBeHidden();
  expect((await contextPreview.boundingBox())!.height).toBeLessThan(previewHeight);
  await page.getByRole("button", { name: "Expand page context" }).click();
  await expect(contextPreview).toContainText("Save button");
  await page.getByRole("button", { name: "Close page context" }).click();
  await expect(contextPreview).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Ask about page", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "Ask about page", exact: true }).click();
  await expect(contextPreview).toContainText("Save button");
  await page.getByRole("button", { name: "Attach to Assistant", exact: true }).click();
  const panel = page.getByRole("complementary", { name: "Browser Assistant", exact: true });
  if (await page.locator(".browser-assistant-sheet").count()) expect(await panel.evaluate(element => getComputedStyle(element).backgroundColor)).toMatch(/^rgb\(\d+, \d+, \d+\)$/);
  await expect(panel).toBeVisible();
  await panel.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings", exact: true });
  await expect(settings).toBeInViewport({ ratio: 1 });
  await expect(settings.getByRole("combobox", { name: "Chat runtime", exact: true })).toBeInViewport({ ratio: 1 });
  const lastSetting = settings.locator(".chat-settings-capabilities").getByText("No enabled MCP profiles");
  await lastSetting.scrollIntoViewIfNeeded();
  await lastSetting.evaluate(element => element.scrollIntoView({block: "center"}));
  await expect(lastSetting).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: test.info().outputPath("roomy-assistant-settings.png") });
  await page.keyboard.press("Escape");
  await expect(settings).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "Assistant settings", exact: true })).toBeFocused();
  const searchToggle = panel.getByRole("button", {name: "Search messages and bookmarks", exact: true});
  await expect(searchToggle).toHaveAccessibleName("Search messages and bookmarks");
  await expect(searchToggle.locator("svg")).toBeVisible();
  await searchToggle.focus();
  await page.keyboard.press("Enter");
  await expect(panel.getByRole("searchbox", { name: "Search transcript" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(panel.getByRole("searchbox", { name: "Search transcript" })).toBeHidden();
  for (const name of ["Results", "Attach image or file"]) {
    const action = panel.getByRole("button", { name, exact: true });
    await expect(action.locator("svg")).toBeVisible();
    await expect(action).toHaveText("");
    await expect(action).toHaveAttribute("title", name);
  }

  await expect.poll(() => new URL(page.url()).searchParams.get("handoff")).toBe("browser-selection-handoff");
  await panel.locator("#analyst-message").fill("What does this button do?");
  await panel.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(panel.getByText("The Save button saves your changes.", { exact: true }).first()).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.get("handoff")).toBeNull();
  expect(new URL(page.url()).searchParams.get("view")).toBe("browser");
  await panel.locator("#analyst-message").fill("Is this still the same context?");
  await panel.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(panel.getByText("Yes, that is the same page context.", { exact: true }).first()).toBeVisible();
  expect(new URL(page.url()).searchParams.get("session")).toBe("browser-chat");
  await expect(panel.locator("#analyst-message")).toBeInViewport({ ratio: 1 });
  await expect(panel.getByRole("button", { name: "Send message", exact: true })).toBeInViewport({ ratio: 1 });
  if (!degradedBrowserCore) {
    const accessibility = await new AxeBuilder({ page })
      .include(".integrated-browser-page")
      .include("#browser-assistant-panel")
      .analyze();
    expect(accessibility.violations).toEqual([]);
  }
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
  expect(overflow).toBe(false);
});

}

for (const imageInput of [true, false]) {
  test(`browser Assistant harness image attachments follow model capability (${imageInput})`, async ({ page }) => {
    test.setTimeout(60000);
    let upload: Record<string, unknown> | undefined;
    let sent: Record<string, any> | undefined;
    await page.route("**/api/v1/**", async route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith("/harnesses") && route.request().method() === "GET") {
        await route.fulfill({ json: [{ ...entity, id: "image-harness", name: "Image harness", kind: "codex_app_server", connection_mode: "spawn", transport: "stdio", executable: "codex", auth_mode: "existing_session", default_model: "image-model", enabled: true, privacy: { local_only: true, permits_sensitive_data: true }, capabilities: { models: ["image-model"], model_options: [{ model: "image-model", image_input: imageInput }], checked_at: entity.updated_at, authentication_state: "verified" } }] });
      } else if (path.endsWith("/chat/control-assistant/session") && route.request().method() === "GET") {
        await route.fulfill({json: {...entity, id: "butler-image", engagement_id: "scratch-project", title: "Butler", backend: "harness", harness_profile_id: "image-harness", model: "image-model", metadata: {control_assistant: true}}});
      } else if (path.endsWith("/chat/sessions/butler-image/messages")) {
        await route.fulfill({json: []});
      } else if (path.endsWith("/chat/images/image-preview/preview")) {
        await route.fulfill({contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB1kAAAAASUVORK5CYII=", "base64")});
      } else if (path.endsWith("/harness-sessions/image-harness-session/activity")) {
        await route.fulfill({ json: { session_id: "image-harness-session", session_status: "idle", busy: false, live: true, last_activity_at: entity.updated_at, detail: "Ready for the next message.", plan: [] } });
      } else if (path.endsWith("/chat/sessions/image-chat/messages")) {
        await route.fulfill({ json: [
          { ...entity, id: "image-operator", engagement_id: "scratch-project", session_id: "image-chat", sequence: 1, role: "user", content: "Describe the selected image.", citations: [], metadata: {} },
          { ...entity, id: "image-assistant", engagement_id: "scratch-project", session_id: "image-chat", sequence: 2, role: "assistant", content: "Image received.", citations: [], metadata: { harness_turn_id: "image-turn" } },
        ] });
      } else if (path.endsWith("/chat/sessions/image-chat/pending-turn")) {
        await route.fulfill({ json: null });
      } else if (path.endsWith("/chat/sessions/image-chat/state")) {
        await route.fulfill({ json: { schema: "nebula.session-state/v1", session_id: "image-chat", revision: 1, turn_id: "image-turn", harness_turn_id: "image-turn", execution: "completed", busy: false, detail: "Response completed.", connection: "connected", actions: ["check_status"], pending: [], decisions: [] } });
      } else if (path.endsWith("/browser-companion")) {
        await route.fulfill({ json: { session_id: "image-browser", tabs: [{ id: "image-tab", title: "Image page", url: "https://example.test/" }] } });
      } else if (path.endsWith("/image-browser/operations")) {
        await route.fulfill({ json: { tabs: [{ id: "image-tab", title: "Image page", url: "https://example.test/" }] } });
      } else if (path.includes("/browser-companion/")) {
        await route.fulfill({ json: path.endsWith("/actions") || path.endsWith("/credentials") || path.endsWith("/files") ? [] : {} });
      } else if (path.endsWith("/chat/images")) {
        upload = route.request().postDataJSON();
        await route.fulfill({ json: { artifact_id: "image-artifact", preview_artifact_id: "image-preview", media_type: "image/png", width: 1, height: 1 } });
      } else if (path.endsWith("/chat/completions")) {
        sent = route.request().postDataJSON();
        const frames = [
          { type: "started", backend: "harness", harness_profile_id: "image-harness", model: "image-model", session_id: "image-chat", turn_id: "image-turn", harness_session_id: "image-harness-session" },
          { type: "done", backend: "harness", harness_profile_id: "image-harness", model: "image-model", session_id: "image-chat", turn_id: "image-turn", message: { role: "assistant", content: "Image received." }, usage: { input_tokens: 10, output_tokens: 2, total_tokens: 12 }, citations: [] },
        ];
        await route.fulfill({ contentType: "text/event-stream", body: frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join("") + "data: [DONE]\n\n" });
      } else await route.fallback();
    });
    await openWorkspace(page, "/?view=browser", "Workbench");
    await page.getByRole("button", {name: "Open Butler"}).click();
    const butler = page.getByRole("dialog", {name: "Butler"});
    const butlerAttach = butler.getByRole("button", {name: "Attach image to Butler"});
    await expect(butlerAttach).toBeVisible();
    const butlerTarget = await butlerAttach.boundingBox();
    expect(butlerTarget!.width).toBeGreaterThanOrEqual(44);
    expect(butlerTarget!.height).toBeGreaterThanOrEqual(44);
    await butlerAttach.focus();
    await expect(butlerAttach).toBeFocused();
    await butlerAttach.click();
    if (imageInput) {
      await butler.getByLabel("Choose images for Butler").setInputFiles({name: "mac-settings.png", mimeType: "image/png", buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB1kAAAAASUVORK5CYII=", "base64")});
      await expect(butler.getByRole("list", {name: "Butler image attachments"})).toBeVisible();
      await butler.getByRole("button", {name: "Remove mac-settings.png"}).click();
      await expect(butler.getByRole("list", {name: "Butler image attachments"})).toHaveCount(0);
    } else {
      await expect(butler.getByText(/This Butler model cannot receive images/)).toBeVisible();
    }
    if ((page.viewportSize()?.width ?? 1440) <= 760) {
      const composerBottom = await butler.getByRole("textbox", {name: "Ask Butler a question"}).evaluate(element => element.getBoundingClientRect().bottom);
      const visualBottom = await page.evaluate(() => (visualViewport?.offsetTop ?? 0) + (visualViewport?.height ?? innerHeight));
      expect(composerBottom).toBeLessThanOrEqual(visualBottom + 1);
    }
    expect((await new AxeBuilder({page}).include("#nebula-assistant-panel").analyze()).violations).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await butler.getByRole("button", {name: "Close Butler"}).click();
    const panel = page.getByRole("complementary", { name: "Browser Assistant", exact: true });
    if (!await panel.isVisible()) await page.getByRole("button", { name: "Assistant", exact: true }).click();
    await panel.getByRole("button", { name: "Assistant settings", exact: true }).click();
    await page.getByRole("combobox", { name: "Chat runtime" }).selectOption("harness");
    await page.getByRole("combobox", { name: "Chat harness", exact: true }).selectOption("image-harness");
    await page.getByRole("button", { name: "Close assistant settings" }).click();
    await panel.getByRole("button", { name: "Attach image or file", exact: true }).click();
    const attachmentDialog = page.getByRole("dialog", { name: "Attach to next message" });
    const attach = attachmentDialog.getByRole("button", { name: "Images from this device", exact: true });
    if (!imageInput) {
      await expect(attach).toBeDisabled();
      await expect(attachmentDialog.getByText(/This model cannot receive images/)).toBeVisible();
      await attachmentDialog.getByRole("button", { name: "Choose an image-capable runtime" }).click();
      await expect(page.getByRole("dialog", { name: "Assistant settings", exact: true })).toBeVisible();
      return;
    }
    await expect(attach).toBeEnabled();
    await attachmentDialog.getByRole("button", { name: "Close attachments" }).click();
    const image = { name: "selection.png", mimeType: "image/png", buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB1kAAAAASUVORK5CYII=", "base64") };
    await panel.getByLabel("Choose image attachments").setInputFiles(image);
    await expect(panel.getByRole("list", { name: "Image attachments" })).toBeVisible();
    await panel.getByRole("button", { name: "Remove selection.png" }).click();
    await expect(panel.getByRole("list", { name: "Image attachments" })).toHaveCount(0);
    await panel.getByLabel("Choose image attachments").setInputFiles(image);
    await expect(panel.getByRole("list", { name: "Image attachments" })).toBeVisible();
    await panel.locator("#analyst-message").fill("Describe the selected image.");
    await panel.getByRole("button", { name: "Send message", exact: true }).click();
    await expect.poll(() => sent?.backend).toBe("harness");
    expect(upload?.filename).toBe("selection.png");
    expect(sent?.messages[0].content_blocks).toContainEqual(expect.objectContaining({ type: "image", artifact_id: "image-artifact" }));
    expect(JSON.stringify(sent)).not.toContain("iVBORw0");
    await expect(panel.getByText("Image received.", { exact: true }).first()).toBeVisible();
    expect(new URL(page.url()).searchParams.get("view")).toBe("browser");
  });
}

test("assistant upgrade foundation keeps empty chat quiet and settings opaque", async ({ page }) => {
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await expect(page.getByRole("button", {name: "Scroll to latest message"})).toHaveCount(0);
  await expect(page.locator(".activity-ledger, .work-block")).toHaveCount(0);
  await page.getByRole("button", {name: "Assistant settings", exact: true}).click();
  const settings = page.getByRole("dialog", {name: "Assistant settings"});
  await expect(settings).toBeVisible();
  expect(await settings.evaluate(el => getComputedStyle(el).backgroundColor)).not.toMatch(/rgba.*0\.[0-9]+\)/);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
  expect(overflow).toBe(false);
  await page.getByRole("button", {name: "Close assistant settings"}).click();
  await expect(page.getByRole("button", {name: "Assistant settings", exact: true})).toBeFocused();
});

test("advanced session binding: resume existing session discovers and filters externally started sessions by name", async ({ page }) => {
  let imported: Record<string, unknown> | undefined;
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ json: [{
        ...entity,
        id: "external-session-harness",
        name: "External session harness",
        kind: "grok_acp",
        connection_mode: "spawn",
        transport: "stdio",
        executable: "grok",
        auth_mode: "existing_session",
        default_model: "grok-4.6",
        enabled: true,
        privacy: { local_only: true, permits_sensitive_data: true },
        native_capabilities: { workspace_access: "write", shell: true, skills: true, subagents: true },
        capabilities: { models: ["grok-4.6"], model_options: [{ model: "grok-4.6" }], checked_at: entity.updated_at, authentication_state: "verified" },
      }] });
      return;
    }
    if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [{
        ...entity,
        id: "existing-harness-session",
        engagement_id: "scratch-project",
        harness_profile_id: "external-session-harness",
        external_session_id: "grok-external-1",
        display_name: "Unattached session",
        model: "grok-4.6",
        status: "idle",
        mcp_server_ids: [],
        last_activity_at: entity.updated_at,
        metadata: {},
      }] });
      return;
    }
    if (path.endsWith("/external-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [
        { external_session_id: "grok-external-1", display_name: "ptpcamerad adjacent overflow objects", model: "grok-4.6", updated_at: entity.updated_at, internal_session_id: "existing-harness-session" },
        { external_session_id: "grok-external-2", display_name: "bluetooth parser audit", model: "grok-4.6", updated_at: entity.updated_at, internal_session_id: null },
      ] });
      return;
    }
    if (path.endsWith("/external-sessions/import") && request.method() === "POST") {
      imported = request.postDataJSON();
      await route.fulfill({ json: {
        ...entity,
        id: "imported-harness-session",
        engagement_id: "scratch-project",
        harness_profile_id: "external-session-harness",
        external_session_id: "grok-external-1",
        display_name: "ptpcamerad adjacent overflow objects",
        model: "grok-4.6",
        status: "idle",
        mcp_server_ids: [],
        last_activity_at: entity.updated_at,
        metadata: { external_import: true },
      } });
      return;
    }
    await route.fallback();
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  await page.getByLabel("Chat runtime").selectOption("harness");
  await page.getByText("Resume existing session", { exact: true }).click();
  await page.getByLabel("Filter resumable sessions by name").fill("ptpcam");
  const sessionSelect = page.getByLabel("Chat harness session");
  await expect(sessionSelect.getByRole("option", { name: /ptpcamerad adjacent overflow objects/ })).toHaveCount(1);
  await expect(sessionSelect.getByRole("option", { name: /Unattached session/ })).toHaveCount(0);
  await expect(sessionSelect.getByRole("option", { name: /bluetooth parser audit/ })).toHaveCount(0);
  expect(imported).toBeUndefined();
});

test("assistant upgrade makes loaded knowledge sources available automatically", async ({ page }) => {
  const provider = {
    ...entity,
    id: "automatic-knowledge-provider",
    name: "Automatic knowledge provider",
    provider_type: "vllm",
    endpoint: "http://127.0.0.1:8000/v1",
    enabled: true,
    is_local: true,
    secret_ref: null,
    model_allowlist: ["knowledge-model"],
    capabilities: { streaming: true },
    privacy: { local_only: true, permits_sensitive_data: false },
    metadata: { default_model: "knowledge-model" },
  };
  let sent: Record<string, unknown> | undefined;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/providers") && route.request().method() === "GET") {
      await route.fulfill({ json: [provider] });
    } else if (path.endsWith("/knowledge") && route.request().method() === "GET") {
      await route.fulfill({ json: [{
        ...entity,
        id: "automatic-source",
        engagement_id: "scratch-project",
        name: "operator-notes.md",
        source_type: "text/markdown",
        status: "ready",
        citation: "Operator notes",
        document_count: 1,
        metadata: {},
      }] });
    } else if (path.endsWith("/chat/completions")) {
      sent = route.request().postDataJSON();
      const frames = [
        { type: "started", provider_id: provider.id, model: "knowledge-model", session_id: "automatic-knowledge-chat", turn_id: "automatic-knowledge-turn" },
        { type: "done", provider_id: provider.id, model: "knowledge-model", session_id: "automatic-knowledge-chat", turn_id: "automatic-knowledge-turn", message: { id: "automatic-answer", role: "assistant", content: "Knowledge was available." }, usage: { input_tokens: 4, output_tokens: 3, total_tokens: 7 }, finish_reason: "stop", citations: [] },
      ];
      await route.fulfill({ contentType: "text/event-stream", body: frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join("") + "data: [DONE]\n\n" });
    } else {
      await route.fallback();
    }
  });

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Assistant settings" });
  await expect(settings.getByRole("checkbox", { name: /Use knowledge/ })).toHaveCount(0);
  await expect(settings.getByRole("status").filter({ hasText: "Knowledge1 source available automatically" })).toBeVisible();
  await page.getByRole("button", { name: "Close assistant settings", exact: true }).click();
  await page.getByPlaceholder("Ask about this project…").fill("Use the project notes.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect.poll(() => sent).toMatchObject({ include_knowledge: true, allow_cloud_knowledge: false });
  await expect(page.getByText("Knowledge was available.", { exact: true }).first()).toBeVisible();
});

test("browser Assistant approves its requested upload after a device file is staged", async ({ page }) => {
  test.setTimeout(60000);
  const files: Array<{ reference: string; filename: string; size: number; media_type: string }> = [];
  const actions: Array<Record<string, any>> = [];
  let decisions = 0;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    if (path.endsWith("/browser-companion")) {
      await route.fulfill({ json: { session_id: "file-browser", tabs: [{ id: "file-tab", title: "Upload form", url: "https://example.test/" }] } });
    } else if (path.endsWith("/file-browser/files")) {
      if (method === "POST") {
        const body = route.request().postDataJSON();
        expect(body.filename).toBe("sample.txt");
        files.push({ reference: "file-ref", filename: body.filename, size: 12, media_type: "text/plain" });
        actions.push({ id: "upload-action", status: "pending", expires_at: "2099-01-01T00:00:00Z", operator_requested: false, request: {operation: "upload", file_ref: "file-ref", tab_id: "file-tab", page_revision: "file-page", element_id: "file-input"} });
      }
      await route.fulfill({ json: files });
    } else if (path.endsWith("/file-browser/files/file-ref")) {
      files.splice(0); await route.fulfill({ json: files });
    } else if (path.endsWith("/file-browser/operations")) {
      if (route.request().postDataJSON().operation === "tabs") {
        await route.fulfill({ json: { tabs: [{ id: "file-tab", title: "Upload form", url: "https://example.test/" }] } });
        return;
      }
      expect(route.request().postDataJSON().operation).toBe("capture");
      await route.fulfill({ json: { url: "https://example.test/", title: "Upload form", text: "Choose a document", page_revision: "file-page", captured_at: entity.updated_at, elements: [{ id: "file-input", tag: "input", type: "file", label: "Document", sensitive: false }] } });
    } else if (path.endsWith("/file-browser/actions")) {
      expect(method).toBe("GET");
      await route.fulfill({ json: method === "POST" ? actions[0] : actions });
    } else if (path.endsWith("/file-browser/actions/upload-action")) {
      decisions += 1; actions[0].status = "complete"; await route.fulfill({ json: actions[0] });
    } else if (path.includes("/browser-companion/")) {
      await route.fulfill({ json: path.endsWith("/credentials") ? [] : { paused: true } });
    } else await route.fallback();
  });
  await openWorkspace(page, "/?view=browser", "Workbench");
  if (await page.locator(".browser-assistant-sheet").count()) await page.getByRole("button", { name: "Collapse browser Assistant" }).click();
  await page.getByLabel("Files for this page (0)", { exact: true }).click();
  await page.getByLabel("Attach file for page upload").setInputFiles({ name: "sample.txt", mimeType: "text/plain", buffer: Buffer.from("file fixture") });
  await expect(page.getByText("sample.txt · 12 bytes", {exact: true})).toBeVisible();
  await page.getByLabel("Files for this page (1)", { exact: true }).click();
  await page.getByRole("button", { name: "Ask about page", exact: true }).click();
  await expect(page.getByRole("button", {name: "Upload selected file", exact: true})).toHaveCount(0);
  const approval = page.getByRole("region", { name: "Browser action approval" });
  await expect(approval).toContainText("sample.txt");
  expect(decisions).toBe(0);
  await approval.getByRole("button", { name: "Approve action", exact: true }).click();
  await expect(page.getByText("File upload completed.", { exact: true })).toBeVisible();
  expect(decisions).toBe(1);
  await page.getByLabel("Files for this page (1)", { exact: true }).click();
  await page.getByRole("button", { name: "Remove sample.txt", exact: true }).click();
  await expect(page.getByText("sample.txt · 12 bytes", {exact: true})).toHaveCount(0);
  expect(new URL(page.url()).searchParams.get("view")).toBe("browser");
  expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1)).toBe(false);
});
for (const scenario of ["stale catalog", "request failure", "reconnected approval", "resolved approved", "resolved rejected"] as const) {
  reloadTest(`assistant upgrade pending approval restores and reviews ${scenario}`, async ({ page }, testInfo) => {
    let waiting = scenario !== "reconnected approval";
    let failRequest = scenario === "request failure";
    let decision: string | undefined;
    const resolved = scenario.startsWith("resolved ");
    let stopped = false;
    let approvalReads = 0;
    let stateRevision = 0;
    let notifyApproval: (() => void) | undefined;
    const approval = {
      ...entity, id: "approval-review", engagement_id: "scratch-project", run_id: "",
      origin: "chat", status: resolved ? scenario.split(" ")[1] : "pending", risk_class: "passive", requested_by: "harness",
      requested_at: entity.created_at, policy_rationale: "Review the file read",
      exact_request: { tool_name: "read_file", arguments: { path: `/workspace/${"nested/".repeat(30)}notes.txt` }, cwd: "/workspace" },
    };
    await page.routeWebSocket("**/harness-turns/turn-review/events/ws**", socket => {
      notifyApproval = () => {
        waiting = true;
        socket.send(JSON.stringify({ kind: "event", event: { type: "approval_required", sequence: 1, harness_turn_id: "turn-review", approval_id: approval.id } }));
      };
    });
    await page.route("**/api/v1/**", async route => {
      const path = new URL(route.request().url()).pathname;
      const json = (body: unknown, status = 200) => route.fulfill({ status, json: body });
      if (path.endsWith("/chat-sessions")) return json([{ ...entity, id: "chat-review", engagement_id: "scratch-project", title: "Review pending approval", backend: "harness", harness_profile_id: "harness-ready", harness_session_id: "session-review", model: "gpt-5-codex", metadata: {} }]);
      if (path.endsWith("/chat/sessions/chat-review/messages")) return json([]);
      if (path.endsWith("/chat/sessions/chat-review/state")) return json({
        schema: "nebula.session-state/v1", session_id: "chat-review", revision: ++stateRevision,
        turn_id: "chat-turn-review", harness_turn_id: "turn-review",
        execution: stopped ? "cancelled" : waiting && !decision ? resolved ? "continuing" : "waiting_approval" : "running",
        busy: !stopped, connection: stopped ? "disconnected" : "connected",
        detail: stopped ? "Response stopped." : resolved && waiting ? "Decision recorded; waiting for execution progress." : "Review the pending action to continue.",
        actions: stopped ? ["check_status"] : ["check_status", "stop"],
        pending: !stopped && waiting && !decision && !resolved ? [{id: approval.id, turn_id: "chat-turn-review", kind: "approval", text: "Review file read"}] : [],
        decisions: resolved || decision ? [{approval_id: approval.id, status: decision === "reject" ? "rejected" : resolved ? approval.status : "approved", continuation: null}] : [],
      });
      if (path.endsWith("/chat/sessions/chat-review/pending-turn")) return json(stopped ? null : { ...entity, id: "chat-turn-review", session_id: "chat-review", status: decision ? "routing" : waiting ? "waiting_approval" : "routing", harness_turn_id: "turn-review", approval_id: waiting && !decision ? approval.id : null, tool_call_ids: [] });
      if (path.endsWith("/harness-turns/turn-review/stop")) { stopped = true; return json({}); }
      // The workspace catalog deliberately never contains this approval.
      if (path.endsWith("/approvals")) return json([]);
      if (path.endsWith(`/approvals/${approval.id}`)) {
        approvalReads++;
        return failRequest ? json({ detail: "Approval details temporarily unavailable" }, 503) : json(approval);
      }
      if (path.endsWith(`/approvals/${approval.id}/decision`)) {
        decision = route.request().postDataJSON().decision;
        return json({ ...approval, status: "approved" });
      }
      if (path.endsWith("/harness-turns/turn-review/events")) return json({ events: [], next_sequence: 1 });
      if (path.endsWith("/harness-turns/turn-review/interactions")) return json([]);
      if (path.endsWith("/harness-sessions/session-review/activity")) return json({ session_id: "session-review", session_status: "active", busy: !stopped, live: !stopped, turn_id: "turn-review", turn_status: stopped ? "cancelled" : waiting ? "waiting_approval" : "running", detail: "Harness input or approval is required." });
      if (path.endsWith("/chat/sessions/chat-review/catch-up")) return json({ initialized: true, revision: 1, through_at: entity.updated_at, items: [], pending: decision || stopped ? [] : [{ id: approval.id, kind: "approval", text: "Review file read" }], truncated: false });
      await route.fallback();
    });
    await openWorkspace(page, "/?view=chat&session=chat-review", "Workbench");
    if (resolved) {
      const notice = page.getByRole("status", { name: "Recorded approval decision" });
      await expect(notice).toBeVisible();
      await expect(notice).toContainText(`Decision recorded: ${approval.status}`);
      await expect(page.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Review pending actions", exact: true })).toHaveCount(0);
      await expect(page.getByText("Action required", { exact: true })).toHaveCount(0);
      await notice.getByRole("button", { name: "Check response status" }).click();
      await expect(notice).toBeVisible();
      await expect(page.getByText(/This approval was already resolved/)).toHaveCount(0);
      await page.reload();
      await expect(notice).toBeVisible();
      waiting = false;
      await expect(notice).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Review pending actions", exact: true })).toHaveCount(0);
      waiting = true;
      await page.reload();
      await expect(notice).toBeVisible();
      const original = page.viewportSize()!;
      await page.setViewportSize({ width: 844, height: 430 });
      await notice.scrollIntoViewIfNeeded();
      for (const button of await notice.getByRole("button").all()) {
        await expect(button).toBeInViewport();
        // Browser zoom/scroll transforms can report 43.99998 for a 44px target.
        expectTouchTarget((await button.boundingBox())!.height);
      }
      const bounds = await notice.boundingBox();
      const composer = await page.locator(".chat-composer").boundingBox();
      expect(Math.abs(bounds!.x - composer!.x)).toBeLessThanOrEqual(2);
      expect(Math.abs(bounds!.width - composer!.width)).toBeLessThanOrEqual(2);
      expect((await new AxeBuilder({ page }).include(".chat-resolved-approval").analyze()).violations).toEqual([]);
      await page.screenshot({ path: testInfo.outputPath("resolved-approval-short.png") });
      const settings = page.locator(".chat-composer").getByRole("button", { name: "Assistant settings", exact: true });
      await settings.scrollIntoViewIfNeeded();
      await expect(settings).toBeInViewport();
      await notice.scrollIntoViewIfNeeded();
      await expect(notice.getByRole("button", { name: "Stop waiting" })).toBeInViewport();
      await page.setViewportSize(original);
      expect(decision).toBeUndefined(); expect(stopped).toBe(false);
      await notice.getByRole("button", { name: "Stop waiting" }).click();
      await expect(notice).toHaveCount(0);
      expect(stopped).toBe(true); expect(decision).toBeUndefined();
      return;
    }
    if (scenario === "request failure") {
      await expect(page.getByText(/could not verify its active response state/)).toBeVisible();
      await expect(page.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
      failRequest = false;
    }
    if (scenario === "reconnected approval") {
      await expect.poll(() => Boolean(notifyApproval)).toBe(true);
      notifyApproval!();
      await expect(page.getByRole("region", { name: "Approval required", exact: true })).toBeVisible();
    }
    await page.getByRole("button", { name: "Review pending actions", exact: true }).click();
    const card = page.getByRole("region", { name: "Approval required", exact: true });
    await expect(card).toBeVisible();
    await expect(card).toBeFocused();
    await expect(card.getByText("read_file", { exact: true })).toBeVisible();
    if (scenario === "stale catalog") await page.screenshot({ path: testInfo.outputPath("pending-approval.png") });
    await card.getByText("Exact request", { exact: true }).click();
    await expect(card.locator("pre")).toContainText('"cwd": "/workspace"');
    expect(approvalReads).toBeGreaterThan(0);
    const bounds = await card.boundingBox();
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
    const accessibility = await new AxeBuilder({ page }).include(".chat-approval-card").include(".chat-pending-actions").analyze();
    expect(accessibility.violations).toEqual([]);
    await page.reload();
    await expect(card).toBeVisible();
    await card.getByRole("button", { name: "Approve", exact: true }).click();
    await expect.poll(() => decision).toBe("approve");
    await expect(card).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Review pending actions", exact: true })).toHaveCount(0);
  });
}

test("shared actions keep Chat tools and focus controls reachable", async ({ page }) => {
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  await expect(page.getByRole("button", { name: "More Workbench actions" })).toHaveCount(0);
  if (mobile) await page.getByRole("button", { name: "Conversation actions" }).click();
  else await page.getByRole("button", { name: "Chat tools" }).click();
  const assistanceLauncher = mobile
    ? page.getByRole("menu", { name: "Conversation actions" }).getByRole("menuitem", { name: /Tool assistance/ })
    : page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: /Tool assistance/ });
  await expect(assistanceLauncher).toHaveAttribute("data-guide", "tool-assistance");
  await assistanceLauncher.click();
  const assistance = page.getByRole("region", { name: "Tool assistance 1 beside chat" });
  const assistanceControls = assistance.getByRole("group", { name: "Post-tool assistance" });
  await expect(assistanceControls).toHaveAttribute("data-guide", "tool-assistance");
  await expect(assistanceControls.getByRole("checkbox", { name: "Suggest next steps" })).toBeVisible();
  await assistance.getByRole("button", { name: "Close Tool assistance 1 tab" }).click();
  await expect(assistance).toHaveCount(0);
  await page.mouse.move(0, 0);
  if (mobile) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
  } else {
    const bar = page.locator(".conversation-toolbar");
    for (const [name, scope] of [["Chat tools", bar], ["Enter focus mode", page.getByRole("toolbar", { name: "Workbench controls" })]] as const) {
      const button = scope.getByRole("button", { name, exact: true });
      await expect(button).toBeVisible();
      await expect(button).toHaveAttribute("title", name);
      const rect = await button.boundingBox();
      expectTouchTarget(rect!.width);
      expectTouchTarget(rect!.height);
    }
    await bar.getByRole("button", { name: "Chat tools" }).click();
    const tools = bar.getByRole("group", { name: "Chat tools" });
    await expect(tools.getByRole("button", { name: /Tool assistance/ })).toBeVisible();
    await tools.getByRole("button", { name: /Chat details/ }).click();
    const details = page.getByRole("region", { name: "Chat details 1 beside chat" });
    await expect(details).toBeVisible();
    await details.getByRole("button", { name: "Close Chat details 1 tab" }).click();
    await expect(details).toHaveCount(0);
    const enterFocus = page.getByRole("toolbar", { name: "Workbench controls" }).getByRole("button", { name: "Enter focus mode" });
    await enterFocus.focus();
    await expect(enterFocus).toBeFocused();
    await page.keyboard.press("Enter");
  }
  await expect(page.locator(".sessions-page")).toHaveClass(/full-screen/);
  await page.getByRole("button", { name: "Exit focus mode" }).click();
  await expect(page.locator(".sessions-page")).not.toHaveClass(/full-screen/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("stabilization Grok harness delete explains a conflict beside the card and retries", async ({ page }) => {
  await installTruthfulCore(page);
  const harness = {
    ...entity, id: "grok-delete-fixture", name: "Grok release fixture", kind: "grok_acp",
    connection_mode: "spawn", transport: "stdio", executable: "/bin/true",
    auth_mode: "existing_session", enabled: true,
    privacy: {local_only: true, permits_sensitive_data: false},
    native_capabilities: {}, capabilities: {},
  };
  let attempts = 0;
  await page.route("**/api/v1/harnesses**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/harnesses") && route.request().method() === "GET") {
      return route.fulfill({json: attempts > 1 ? [] : [harness]});
    }
    if (path.endsWith(`/harnesses/${harness.id}`) && route.request().method() === "DELETE") {
      attempts++;
      return attempts === 1
        ? route.fulfill({status: 409, json: {detail: "harnesses entity is still referenced by chat_sessions.harness_profile_id"}})
        : route.fulfill({status: 204});
    }
    return route.continue();
  });

  await openWorkspace(page, "/settings#automation-settings", "Settings");
  const card = page.locator(".provider-card").filter({has: page.getByRole("heading", {name: harness.name})});
  const remove = card.getByRole("button", {name: `Delete ${harness.name}`});
  await expect(remove).toBeVisible();
  await remove.focus();
  await expect(remove).toBeFocused();
  expectTouchTarget((await remove.boundingBox())?.width, "Delete harness width");
  expectTouchTarget((await remove.boundingBox())?.height, "Delete harness height");
  await remove.click();
  await page.getByRole("dialog", {name: "Delete this harness?"}).getByRole("button", {name: "Delete harness"}).click();
  await expect(card.getByRole("alert")).toContainText("Saved conversations or missions still use this harness");
  await card.getByRole("button", {name: "Retry delete"}).click();
  await page.getByRole("dialog", {name: "Delete this harness?"}).getByRole("button", {name: "Delete harness"}).click();
  await expect(card).toHaveCount(0);
  expect(attempts).toBe(2);
});
reloadTest("stabilization compact Workbench header icons", async ({ page }, testInfo) => {
  await openWorkspace(page, "/?view=chat", "Workbench");
  await expect(page.getByRole('button', {name: 'New chat', exact: true})).toHaveCount(1);
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  // Phones replace the shell top bar with one chat header.
  const header = page.locator(mobile ? '.mobile-conversation-header' : '.top-bar');
  const newChat = header.getByRole('button', {name: 'New chat', exact: true});
  await expect(newChat).toBeVisible();
  await expect(newChat).toHaveAttribute('title', 'New chat');
  expect(await newChat.innerText()).toBe('');
  await expect(newChat).toHaveCount(1);
  const placement = await header.evaluate(element => {
    const buttons = [...element.querySelectorAll('button')].filter(button => button.getBoundingClientRect().width > 0);
    const last = buttons.at(-1)!;
    const previous = buttons.at(-2)!;
    return { last: last.getAttribute('aria-label'), gap: last.getBoundingClientRect().left - previous.getBoundingClientRect().right, rightInset: element.getBoundingClientRect().right - last.getBoundingClientRect().right };
  });
  expect(placement.last).toBe('New chat');
  if (!mobile) expect(placement.gap).toBeGreaterThanOrEqual(12);
  expect(placement.rightInset).toBeLessThanOrEqual(28);

  if (!mobile) {
    const plusBox = await newChat.boundingBox();
    const focusBox = await header.getByRole('button', {name: 'Enter focus mode'}).boundingBox();
    expect(Math.abs(focusBox!.y - plusBox!.y)).toBeLessThanOrEqual(2);
    const tabs = header.getByRole('tablist', {name: 'Workbench views'});
    await expect(tabs.getByRole('tab')).toHaveCount(9);
    await expect(tabs.getByRole('tab', {name: 'Python notebook'})).toBeVisible();
    for (const tab of await tabs.getByRole('tab').all()) {
      if ((page.viewportSize()?.width ?? 1440) > 1250 && await tab.evaluate(el => el.classList.contains('workbench-primary-tab'))) expect(await tab.innerText()).not.toBe('');
      else expect(await tab.innerText()).toBe('');
      await expect(tab).toHaveAttribute('title', /.+/);
      const box = await tab.boundingBox();
      expectTouchTarget(box!.width);
      expectTouchTarget(box!.height);
    }
    await tabs.getByRole('tab', {name: 'Workspace code editor'}).click();
    await expect(page).toHaveURL(/view=code/);
    await tabs.getByRole('tab', {name: 'Analyst chat'}).click();
    await expect(tabs.getByRole('tab', {name: 'Analyst chat'})).toHaveAttribute('aria-selected', 'true');
    await expect(page.locator('.sessions-page > .session-toolbar')).toHaveCount(0);
    await tabs.getByRole('tab', {name: 'Analyst chat'}).focus();
    await page.keyboard.press('ArrowRight');
    await expect(tabs.getByRole('tab', {name: 'Terminal', exact: true})).toHaveAttribute('aria-selected', 'true');
    await tabs.getByRole('tab', {name: 'Project browser'}).focus();
    await page.keyboard.press('ArrowRight');
    await expect(tabs.getByRole('tab', {name: 'Workspace files'})).toBeFocused();
    await tabs.getByRole('tab', {name: 'Analyst chat'}).click();
    await header.getByRole('button', {name: 'Enter focus mode'}).click();
    const focusedToolbar = page.locator('.sessions-page > .session-toolbar');
    await expect(focusedToolbar).toBeVisible();
    await expect(focusedToolbar.getByRole("button", {name: "Exit focus mode"})).toBeVisible();
    await page.getByRole('button', {name: 'Exit focus mode'}).click();
  }
  await expect(header.getByRole('button', {name: 'Search messages and bookmarks'})).toHaveCount(0);
  if (!mobile) await expect(header.locator('.command-trigger:not(.guides-trigger)')).toHaveAttribute('aria-label', 'Search pages, actions, and settings');
  await newChat.click();
  await expect(page.locator('#analyst-message')).toBeVisible();
  await page.evaluate(() => document.addEventListener('click', event => {
    if ((event.target as Element).closest('button[aria-label="New chat"]')) document.documentElement.dataset.newChatShortcut = 'used';
  }, {once: true}));
  await page.keyboard.press('Control+n');
  await expect(page.locator('html')).toHaveAttribute('data-new-chat-shortcut', 'used');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const context = page.locator('.conversation-toolbar');
  if (mobile) {
    await context.getByRole('button', {name: 'Conversation actions'}).click();
    await page.getByRole('menuitem', {name: /Search messages/}).click();
  } else {
    await expect(context.getByRole('button', {name: 'Search messages and bookmarks'})).toBeVisible();
    await context.getByRole('button', {name: 'Search messages and bookmarks'}).click();
  }
  await expect(page.locator('#assistant-transcript-search')).toBeVisible();
  await page.keyboard.press('Escape');
  if (!mobile) {
    await page.getByRole('button', {name: 'Show conversations', exact: true}).click();
    await expect(page.getByRole('button', {name: 'Hide conversations', exact: true})).toHaveCount(1);
    await expect(page.locator('.session-list-header-actions').getByRole('button', {name: 'New conversation', exact: true})).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole('complementary', {name: 'Conversations'})).toBeVisible();
    await page.getByRole('button', {name: 'Hide conversations', exact: true}).click();
    await expect(page.getByRole('button', {name: 'Show conversations', exact: true})).toBeVisible();
  }
  const axe = await new AxeBuilder({page}).include(mobile ? '.mobile-conversation-header' : '.top-bar').include('.conversation-toolbar').analyze();
  expect(axe.violations).toEqual([]);
  if (!mobile) {
    // The navigation must also fit beside non-chat actions and in plain themes.
    for (const theme of ["light", "dark"]) {
      await page.evaluate(value => localStorage.setItem("nebula.theme", value), theme);
      await page.reload();
      const tabs = header.getByRole('tablist', {name: 'Workbench views'});
      for (const name of ['Workspace code editor', 'Analyst chat']) {
        await tabs.getByRole('tab', {name}).click();
        const overflowing = await header.evaluate(element => {
          const box = element.getBoundingClientRect();
          return [...element.querySelectorAll('button')].filter(button => button.getBoundingClientRect().width > 0).flatMap(button => {
            if (button.closest('[role=tablist]') && button.getAttribute('aria-selected') !== 'true') return [];
            const b = button.getBoundingClientRect();
            const tablist = button.closest('[role=tablist]')?.getBoundingClientRect();
            return b.left >= box.left && b.right <= box.right + 1 && (!tablist || (b.left >= tablist.left - 1 && b.right <= tablist.right + 1))
              ? [] : [{label: button.getAttribute('aria-label') ?? button.textContent?.trim(), left: b.left, right: b.right, headerLeft: box.left, headerRight: box.right, tablistLeft: tablist?.left, tablistRight: tablist?.right}];
          });
        });
        expect(overflowing).toEqual([]);
      }
    }
  }
  await page.mouse.move(0, 0);
  await page.screenshot({path: testInfo.outputPath('workbench-navigation.png')});
});
for (const vendor of ["grok_acp", "codex_app_server"]) {
  reloadTest(`stabilization harness commands and thinking ${vendor}`, async ({ page }, info) => {
    const chat = "chat-command-thinking", session = "session-command-thinking", turn = "turn-command-thinking";
    const text = "Check the selected session.\n" + "Long retained thinking text. ".repeat(40);
    await page.route("**/api/v1/**", async route => {
      const path = new URL(route.request().url()).pathname;
      const json = (value: unknown) => route.fulfill({ json: value });
      if (path.endsWith("/harnesses")) return json([{ ...entity, id: "harness-command-thinking", name: "Harness", kind: vendor, connection_mode: "spawn", transport: "stdio", executable: vendor === "grok_acp" ? "grok" : "codex", auth_mode: "existing_session", default_model: "security-model", enabled: true, privacy: { local_only: true, permits_sensitive_data: true }, capabilities: { models: ["security-model"], checked_at: entity.updated_at, authentication_state: "verified" } }]);
      if (path.endsWith("/chat-sessions")) return json([{ ...entity, id: chat, engagement_id: "scratch-project", title: "Command thinking", backend: "harness", harness_profile_id: "harness-command-thinking", harness_session_id: session, model: "security-model", metadata: {} }]);
      if (path.endsWith(`/chat/sessions/${chat}/messages`)) return json([{ ...entity, id: "answer-command-thinking", engagement_id: "scratch-project", session_id: chat, sequence: 1, role: "assistant", content: "Saved response", citations: [], metadata: { harness_turn_id: turn } }]);
      if (path.endsWith(`/harness-turns/${turn}/events`)) return json({ events: [{ id: "thought", type: "item_upsert", schema_version: "nebula.harness-activity/v2", sequence: 1, vendor, harness_session_id: session, harness_turn_id: turn, item_id: "thinking-1", item_kind: "reasoning", item_status: "completed", title: "Reasoning", payload: { reasoning_summary_state: "available", reasoning_summary_text: text }, artifact_ids: [] }], next_sequence: 1 });
      if (path.endsWith(`/harness-turns/${turn}/interactions`)) return json([]);
      if (path.endsWith(`/chat/sessions/${chat}/pending-turn`)) return json(null);
      if (path.endsWith(`/harness-sessions/${session}/activity`)) return json({ session_id: session, session_status: "idle", busy: false, live: true, turn_id: turn, turn_status: "completed", turn_origin: "chat", detail: "Ready", commands_discovered: vendor === "grok_acp", commands: [{name: "usage", description: "Session usage", hint: "", source: "nebula"}, ...(vendor === "grok_acp" ? [{name: "vendor-check", description: "Check project", hint: "A long target argument hint ".repeat(8), source: "native"}] : [])] });
      await route.fallback();
    });
    await openWorkspace(page, `/?view=chat&session=${chat}`, "Workbench");
    const thinking = page.locator(".chat-message.assistant").last().getByRole("region", { name: "Work summary" });
    const thinkingHeader = thinking.locator(".work-header");
    await expect(thinkingHeader).toContainText("1 thought");
    await expect(thinkingHeader).toHaveAttribute("aria-expanded", "false");
    await expect(thinking.getByText(/Check the selected session/)).toHaveCount(0);
    await thinkingHeader.focus();
    await page.keyboard.press("Enter");
    await expect(thinkingHeader).toHaveAttribute("aria-expanded", "true");
    await expect(thinking.getByText(/Check the selected session/)).toBeVisible();
    // Long retained thinking is clamped with a control to read all of it.
    const showAll = thinking.getByRole("button", { name: "Show all" });
    await showAll.click();
    await expect(thinking.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
    const geometry = await thinking.evaluate(element => ({ right: element.getBoundingClientRect().right, width: innerWidth, scroll: element.scrollWidth, client: element.clientWidth, target: element.querySelector(".work-header")!.getBoundingClientRect().height }));
    expect(geometry.right).toBeLessThanOrEqual(geometry.width + 1);
    expect(geometry.scroll).toBeLessThanOrEqual(geometry.client + 1);
    expectTouchTarget(geometry.target);
    const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
    await composer.fill("/");
    await page.getByRole("button", { name: "/usage Session usage" }).click();
    await expect(composer).toHaveValue("/usage ");
    await expect(composer).toBeFocused();
    await composer.fill("/vendor");
    if (vendor === "grok_acp") {
      const command = page.getByRole("button", {name: "/vendor-check Check project"});
      await expect(command).toBeVisible();
      const box = await command.boundingBox();
      expectTouchTarget(box!.height);
      expect(box!.x + box!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
      await command.focus();
      await page.keyboard.press("Enter");
      await expect(composer).toHaveValue("/vendor-check ");
      await expect(composer).toBeFocused();
    } else {
      await expect(page.getByRole("status").filter({hasText: "Command unavailable"})).toBeVisible();
    }
    await composer.fill("/");
    expect((await new AxeBuilder({ page }).include(".harness-command-hints").include(".work-block").analyze()).violations).toEqual([]);
    await page.screenshot({path: info.outputPath("command-picker.png")});

    await page.reload();
    await expect(thinkingHeader).toHaveAttribute("aria-expanded", "false");
    await thinkingHeader.click();
    await expect(thinking.getByText(/Check the selected session/)).toBeVisible();
  });
}

reloadTest("stabilization harness commands in a Claude chat offer /usage and pass other slash text to Claude", async ({ page }, info) => {
  const chat = "chat-claude-usage", session = "session-claude-usage";
  let activityCommands: unknown[] = [];
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({ json: value });
    if (path.endsWith("/harnesses")) return json([{ ...entity, id: "harness-claude-usage", name: "Claude", kind: "claude_agent_sdk", connection_mode: "spawn", transport: "stdio", executable: "claude", auth_mode: "existing_session", default_model: "claude-model", enabled: true, privacy: { local_only: true, permits_sensitive_data: true }, capabilities: { models: ["claude-model"], checked_at: entity.updated_at, authentication_state: "verified" } }]);
    if (path.endsWith("/chat-sessions")) return json([{ ...entity, id: chat, engagement_id: "scratch-project", title: "Claude usage", backend: "harness", harness_profile_id: "harness-claude-usage", harness_session_id: session, model: "claude-model", metadata: {} }]);
    if (path.endsWith(`/chat/sessions/${chat}/messages`)) return json([]);
    if (path.endsWith(`/chat/sessions/${chat}/pending-turn`)) return json(null);
    if (path.endsWith(`/harness-sessions/${session}/activity`)) return json({ session_id: session, session_status: "idle", busy: false, live: false, detail: "Ready", commands_discovered: false, commands: activityCommands });
    await route.fallback();
  });
  await openWorkspace(page, `/?view=chat&session=${chat}`, "Workbench");
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  // Before Core reports the session's catalog, the Claude fallback still lists /usage.
  await composer.fill("/");
  const usage = page.getByRole("button", { name: "/usage Conversation tokens and Claude plan limits" });
  await expect(usage).toBeVisible();
  const box = await usage.boundingBox();
  expectTouchTarget(box!.height);
  expect(box!.x + box!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
  expect((await new AxeBuilder({ page }).include(".harness-command-hints").analyze()).violations).toEqual([]);
  await page.screenshot({ path: info.outputPath("claude-command-picker.png") });
  await usage.click();
  await expect(composer).toHaveValue("/usage ");
  await expect(composer).toBeFocused();
  // Claude's own commands are not Nebula's to refuse.
  await composer.fill("/review");
  await expect(page.getByLabel("Harness commands")).toHaveCount(0);
  await expect(page.getByText("Command unavailable")).toHaveCount(0);
  activityCommands = [{ name: "usage", description: "Conversation tokens and Claude plan limits", hint: "", source: "nebula" }];
  await page.reload();
  await composer.fill("/us");
  await expect(page.getByRole("button", { name: "/usage Conversation tokens and Claude plan limits" })).toBeVisible();
});

test("stabilization transcript search has a compact field and usable filters", async ({ page }, testInfo) => {
  let requests = 0;
  await page.route("**/chat/projects/*/search?*", async route => {
    requests++;
    if (requests === 1) await route.fulfill({status: 503, json: {detail: "Search unavailable. Try again."}});
    else await route.fulfill({json: {items: [], next_offset: null}});
  });
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", {name: "New chat", exact: true}).click();
  const panel = page.locator(".assistant-search");
  await expect(panel).toHaveCount(0);
  // Phones open transcript search from the chat header's Conversation actions menu.
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const toggle = page.getByRole("button", {name: mobile ? "Conversation actions" : "Search messages and bookmarks", exact: true});
  const openSearch = async () => {
    if (mobile) {
      await toggle.click();
      await page.getByRole("menuitem", {name: /Search messages/}).click();
    } else await toggle.click();
  };
  if (!mobile) await expect(page.locator(".session-toolbar-actions").getByRole("button", {name: "Search messages and bookmarks", exact: true})).toBeVisible();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  const toggleBox = await toggle.boundingBox();
  expectTouchTarget(toggleBox!.height);
  await openSearch();
  const input = panel.getByRole("searchbox", {name: "Search transcript"});
  await expect(input).toBeFocused();
  await expect(input).toHaveAttribute("placeholder", "Find a message…");
  await expect(panel.getByRole("checkbox", {name: "This conversation"})).toBeChecked();
  await panel.getByRole("checkbox", {name: "Bookmarks only"}).check();
  await input.fill("a message worth finding");
  await input.press("Enter");
  await expect(panel.getByRole("alert")).toBeVisible();
  await panel.getByRole("button", {name: "Search messages", exact: true}).click();
  await expect(panel.getByText("No matching messages.")).toBeVisible();
  const geometry = await panel.evaluate(element => ({
    width: innerWidth,
    right: element.getBoundingClientRect().right,
    clipped: element.scrollWidth > element.clientWidth,
    targets: [...element.querySelectorAll(".assistant-search-filter, .assistant-search-field > button")].map(target => ({height: target.getBoundingClientRect().height, contained: target.getBoundingClientRect().bottom <= element.getBoundingClientRect().bottom})),
  }));
  expect(geometry.right).toBeLessThanOrEqual(geometry.width + 1);
  expect(geometry.clipped).toBe(false);
  await expect.poll(() => panel.evaluate(element => [...element.querySelectorAll(".assistant-search-filter, .assistant-search-field > button")].every(target => {
    const bounds = target.getBoundingClientRect();
    return bounds.height >= 44 && bounds.bottom <= element.getBoundingClientRect().bottom;
  }))).toBe(true);
  expect((await new AxeBuilder({page}).include(".assistant-search").analyze()).violations).toEqual([]);
  await page.locator(".chat-scroll").click();
  await page.mouse.move(0, 0);
  await expect(page.getByRole("tooltip")).toBeHidden();
  await page.screenshot({path: testInfo.outputPath("transcript-search.png")});
  await input.focus();
  await input.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(toggle).toBeFocused();
  if (mobile) await openSearch();
  else await toggle.press("Enter");
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("a message worth finding");
  await panel.getByRole("button", {name: "Close transcript search"}).click();
  await expect(panel).toHaveCount(0);
  await expect(toggle).toBeFocused();
  await page.screenshot({path: testInfo.outputPath("transcript-search-closed.png")});
  await page.reload();
  await expect(panel).toHaveCount(0);
});

reloadTest("stabilization editor files scroll within the sidebar", async ({page}, info) => {
  await page.route("**/engagements/*/workspace?*", route => {
    const path = new URL(route.request().url()).searchParams.get("path") ?? "";
    const entries = path ? [] : Array.from({length: 70}, (_, index) => ({
      name: `folder-${String(index).padStart(2, "0")}`, path: `folder-${String(index).padStart(2, "0")}`,
      kind: "directory", size: 0, modified_at: "2026-09-12T00:00:00Z",
    }));
    return route.fulfill({json: {engagement_id: "scratch-project", path, entries, offset: 0, next_offset: null, total: entries.length}});
  });
  await page.route("**/engagements/*/workspace/search?*", route => route.fulfill({json: {
    engagement_id: "scratch-project", query: "folder-69", mode: "files",
    matches: [{path: "folder-69", kind: "directory", preview: "folder-69"}],
    scanned_files: 0, truncated: false,
  }}));
  await openWorkspace(page, "/?view=code", "Workbench");
  const sidebar = page.getByRole("complementary", {name: "Editor files", exact: true});
  const list = sidebar.locator(".workspace-tree-scroll");
  const checkScroll = async () => {
    await expect(list.getByRole("treeitem")).toHaveCount(70);
    const geometry = await list.evaluate(element => ({
      height: element.clientHeight, content: element.scrollHeight,
      bottom: element.getBoundingClientRect().bottom,
      sidebarBottom: element.closest("aside")!.getBoundingClientRect().bottom,
    }));
    expect(geometry.height).toBeGreaterThan(44);
    expect(geometry.content).toBeGreaterThan(geometry.height);
    expect(geometry.bottom).toBeLessThanOrEqual(geometry.sidebarBottom + 1);
    const headerY = await sidebar.locator(".workspace-tree-toolbar").evaluate(element => element.getBoundingClientRect().y);
    const last = list.getByRole("treeitem", {name: "folder-69", exact: true});
    await last.focus();
    await expect.poll(() => list.evaluate(element => element.scrollTop)).toBeGreaterThan(0);
    // Fractional scroll rounding can leave less than one border pixel outside.
    await expect(last).toBeInViewport({ratio: 0.99});
    expect(await sidebar.locator(".workspace-tree-toolbar").evaluate(element => element.getBoundingClientRect().y)).toBe(headerY);
    if (await last.getAttribute("aria-expanded") !== "true") await last.click();
    await expect(list.getByRole("treeitem", {name: "folder-69", exact: true})).toHaveAttribute("aria-expanded", "true");
    await expect(list.getByText("No files here")).toBeVisible();
    await sidebar.getByRole("button", {name: "Workspace", exact: true}).click();
  };
  await checkScroll();
  const phoneSearch = sidebar.getByRole("button", {name: "Search files and contents"});
  const editorSearch = await phoneSearch.isVisible() ? phoneSearch : page.locator(".code-editor-panel").getByRole("button", {name: "Search editor files and folders"});
  await editorSearch.click();
  const quickOpen = page.getByRole("dialog", {name: "Search workspace"});
  await quickOpen.getByRole("combobox", {name: "Find a workspace file"}).fill("folder-69");
  await quickOpen.getByRole("option", {name: /folder-69/}).click();
  await expect(list.getByRole("treeitem", {name: "folder-69", exact: true})).toHaveAttribute("aria-expanded", "true");
  const searchSize = await editorSearch.boundingBox();
  expect(searchSize?.width).toBeGreaterThanOrEqual(44);
  expect(searchSize?.height).toBeGreaterThanOrEqual(44);
  await sidebar.getByRole("button", {name: "Workspace", exact: true}).click();
  const divider = page.getByRole("separator", {name: "Resize editor sidebar"});
  let rememberedWidth: string | null = null;
  if ((page.viewportSize()?.width ?? 0) > 760) {
    await expect(divider).toBeVisible();
    const handle = (await divider.boundingBox())!;
    await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2);
    await page.mouse.down();
    await page.mouse.move(handle.x + handle.width / 2 + 90, handle.y + handle.height / 2, {steps: 6});
    await page.mouse.up();
    await expect(divider).toHaveAttribute("aria-valuenow", "366");
    await divider.focus();
    await divider.press("Home");
    await expect(divider).toHaveAttribute("aria-valuenow", "200");
    await divider.press("ArrowRight");
    await expect(divider).toHaveAttribute("aria-valuenow", "216");
    await divider.press("End");
    expect(await divider.getAttribute("aria-valuenow")).toBe(await divider.getAttribute("aria-valuemax"));
    await divider.dblclick();
    await expect(divider).toHaveAttribute("aria-valuenow", "276");
    await divider.press("Shift+ArrowRight");
    rememberedWidth = "324";
    await expect(divider).toHaveAttribute("aria-valuenow", rememberedWidth);
    const actualWidth = await sidebar.evaluate(element => element.getBoundingClientRect().width);
    expect(Math.abs(actualWidth - 324)).toBeLessThan(2);
  } else await expect(divider).toBeHidden();
  await sidebar.getByRole("button", {name: "Refresh files"}).click();
  await checkScroll();
  const editorNav = page.getByRole("navigation", { name: "Code workspace views" });
  if (await editorNav.isVisible()) await editorNav.getByRole("button", {name: "Changes", exact: true}).click();
  else await sidebar.getByRole("tab", {name: "Changes", exact: true}).click();
  await expect(page.getByRole("region", { name: "Workspace changes" }).getByText("research/mock", {exact: true})).toBeVisible();
  if (await editorNav.isVisible()) await editorNav.getByRole("button", {name: "Files", exact: true}).click();
  else await page.locator(".code-change-navigation").getByRole("button", {name: "Files", exact: true}).click();
  await checkScroll();
  if ((page.viewportSize()?.width ?? 0) > 760) {
    await page.getByRole("button", {name: "Enter focus mode"}).click();
    await checkScroll();
    await page.getByRole("button", {name: "Exit focus mode"}).click();
  }
  await page.reload();
  await checkScroll();
  if (rememberedWidth) await expect(divider).toHaveAttribute("aria-valuenow", rememberedWidth);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({path: info.outputPath("editor-files-scroll.png")});
  await page.goto("/?view=workspace");
  const filesSearch = page.getByRole("button", {name: "Search files and folders"});
  await expect(filesSearch).toBeVisible();
  const filesSearchSize = await filesSearch.boundingBox();
  expect(filesSearchSize?.width).toBeGreaterThanOrEqual(44);
  expect(filesSearchSize?.height).toBeGreaterThanOrEqual(44);
  await filesSearch.click();
  const filesQuickOpen = page.getByRole("dialog", {name: "Search workspace"});
  await filesQuickOpen.getByRole("combobox", {name: "Find a workspace file"}).fill("folder-69");
  await filesQuickOpen.getByRole("option", {name: /folder-69/}).click();
  await expect(page.getByRole("navigation", {name: "Workspace path"})).toContainText("folder-69");
});

reloadTest("stabilization terminal toolbar reclaims space and keeps controls reachable", async ({page}, info) => {
  await openWorkspace(page, "/", "Workbench");
  const toolbar = page.locator(".terminal-companion-toolbar");
  const live = page.locator(".container-terminal-live");
  await expect(toolbar.getByRole("tab", {name: "Terminal 1", exact: true})).toBeVisible();
  await expect(toolbar.getByRole("button", {name: "Stop terminal", exact: true})).toBeVisible();
  await expect(toolbar.getByRole("button", {name: "Screenshot", exact: true})).toBeVisible();
  await expect(live.locator(":scope > header")).toHaveCount(0);
  await expect(live.locator(":scope > footer")).toHaveCount(0);
  await expect(page.getByRole("textbox", {name: "Inbound ports for new terminals"})).toHaveCount(0);
  await expect(live.getByText(/Bridge networking is permitted/)).toBeVisible();
  const details = toolbar.getByRole("button", {name: "Terminal details", exact: true});
  await details.click();
  const dialog = page.getByRole("dialog", {name: "Terminal details", exact: true});
  await expect(dialog).toContainText("sha256:");
  await expect(dialog).toContainText("disappear");
  await page.keyboard.press("Escape");
  await expect(details).toBeFocused();
  const network = toolbar.getByRole("button", {name: "Terminal network settings"});
  await network.click();
  await page.getByRole("textbox", {name: "Inbound ports for new terminals"}).fill("8080/tcp");
  await expect(page.getByRole("dialog", {name: "Terminal network settings"})).toContainText("Running terminals keep their existing ports");
  await page.keyboard.press("Escape");
  await expect(network).toBeFocused();
  await network.click();
  await expect(page.getByRole("textbox", {name: "Inbound ports for new terminals"})).toHaveValue("8080/tcp");
  await page.keyboard.press("Escape");
  const geometry = await toolbar.evaluate(element => ({
    height: element.getBoundingClientRect().height,
    clipped: element.scrollWidth > element.clientWidth,
    controls: [...element.querySelectorAll('button')].filter(button => button.getBoundingClientRect().width > 0).map(button => ({name: button.getAttribute('aria-label'), width: button.getBoundingClientRect().width, height: button.getBoundingClientRect().height, right: button.getBoundingClientRect().right})),
  }));
  expect(geometry.clipped).toBe(false);
  expect(geometry.height).toBeLessThan((page.viewportSize()?.width ?? 0) > 1000 ? 70 : 200);
  for (const control of geometry.controls) {
    // 43.5 matches the product touch contract; fractional device pixel ratios render 44px as 43.99.
    expect(control.width, control.name ?? "terminal tab").toBeGreaterThanOrEqual(43.5);
    expect(control.height, control.name ?? "terminal tab").toBeGreaterThanOrEqual(43.5);
    expect(control.right).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
  }
  expect((await new AxeBuilder({page}).include(".terminal-companion-toolbar").analyze()).violations).toEqual([]);
  await page.mouse.move(0, 0);
  await page.screenshot({path: info.outputPath("compact-terminal.png")});
});

reloadTest("stabilization terminal long output keeps the prompt and typed input visible", async ({page}, info) => {
  await page.addInitScript(() => { (globalThis as typeof globalThis & {__terminalLongOutput?: boolean}).__terminalLongOutput = true; });
  await openWorkspace(page, "/", "Workbench");
  const shell = page.locator(".xterm-shell");
  const rows = shell.locator(".xterm-rows");
  await expect(rows).toContainText("listing-row-149");
  const screenBounds = await shell.locator(".xterm-screen").boundingBox();
  const shellBounds = (await shell.boundingBox())!;
  expect(screenBounds!.y + screenBounds!.height).toBeLessThanOrEqual(shellBounds.y + shellBounds.height + 1);
  expect(shellBounds.y + shellBounds.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  const input = page.getByRole("textbox", {name: "Terminal input"});
  if (!test.info().project.use.hasTouch) {
    await shell.locator(".xterm-screen").hover({position: {x: 20, y: 20}});
    await page.mouse.wheel(0, -3000);
    await expect(rows).not.toContainText("listing-row-149");
  }
  await input.focus();
  // Short landscape terminals expose only a few rows per page. Traverse the
  // bounded fixture history rather than assuming twenty pages reaches its top.
  for (let index = 0; index < 150 && !(await rows.innerText()).includes("listing-row-0"); index++) {
    await page.keyboard.press("Shift+PageUp");
  }
  await expect(rows).toContainText("listing-row-0");
  await page.keyboard.type("visible-input");
  await expect(shell.locator(".xterm-rows")).toContainText("visible-input");
  await expect(rows).toContainText("listing-row-149");
  const cursor = shell.locator(".xterm-cursor");
  await page.screenshot({path: info.outputPath("terminal-prompt-visible.png")});
  await info.attach("terminal-geometry", {body: JSON.stringify(await cursor.evaluate(element => { const chain = []; for (let node: HTMLElement | null = element as HTMLElement; node; node = node.parentElement) {const r = node.getBoundingClientRect(); chain.push({className: node.className, top:r.top, bottom:r.bottom, height:r.height, overflow:getComputedStyle(node).overflow});} return chain; })), contentType: "application/json"});
  // When the typed line exactly fills the row, xterm clips a fraction of the last cell's glyph;
  // the prompt is visible when the cursor row sits fully inside the viewport.
  await expect(cursor).toBeInViewport();
  const cursorBounds = (await cursor.boundingBox())!;
  expect(cursorBounds.y).toBeGreaterThanOrEqual(0);
  expect(cursorBounds.y + cursorBounds.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  expect(cursorBounds.x + cursorBounds.width / 2).toBeLessThanOrEqual(page.viewportSize()!.width);
});

test("assistant popup hides, restores and discards without changing the main conversation", async ({ page, browserName }, testInfo) => {
  await page.route(/\/api\/v1\/providers(?:\?|$)/, route => route.fulfill({ json: [{
    ...entity, id: "provider-1", name: "Popup model", provider_type: "vllm", endpoint: "http://localhost:8001/v1", enabled: true, is_local: true,
    model_allowlist: ["model-1"], capabilities: { streaming: true }, privacy: { local_only: true }, metadata: { default_model: "model-1" },
  }] }));
  const requests: Record<string, unknown>[] = [];
  const discarded = new Set<string>();
  let temporarySessionCount = 0;
  await page.route("**/api/v1/chat/temporary-sessions", route => {
    temporarySessionCount += 1;
    return route.fulfill({ status: 201, json: {
      ...entity, id: `popup-private-${temporarySessionCount}`, engagement_id: "project-1", title: "Ask Nebula", backend: "provider", provider_profile_id: "provider-1", model: "model-1", metadata: { temporary_assistant: true },
    } });
  });
  await page.route(/\/api\/v1\/chat\/temporary-sessions\/popup-private-\d+$/, async route => {
    discarded.add(route.request().url().split("/").at(-1)!); await route.fulfill({ status: 204 });
  });
  await page.route("**/api/v1/chat/completions", async route => {
    requests.push(route.request().postDataJSON());
    await route.fulfill({ contentType: "text/event-stream", body: 'event: done\ndata: {"type":"done","session_id":"popup-private","provider_id":"provider-1","model":"model-1","message":{"role":"assistant","content":"A private answer with a follow-up."},"usage":{"input_tokens":4,"output_tokens":2,"total_tokens":6},"finish_reason":"stop","citations":[]}\n\n' });
  });
  await openWorkspace(page, "/project", "Scratch Project");
  const originalUrl = page.url();
  await page.getByRole("heading", { name: "Scratch Project", exact: true }).evaluate(element => {
    const range = document.createRange(); range.selectNodeContents(element);
    const selection = getSelection(); selection?.removeAllRanges(); selection?.addRange(range);
    element.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
  });
  await expect(page.getByRole("button", { name: "Add context to chat", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Ask Nebula", exact: true }).click();
  const popup = page.getByRole("dialog", { name: "Ask Nebula", exact: true });
  await expect(popup).toBeVisible();
  await expect(page).toHaveURL(originalUrl);
  // Type into the box the popup focused, once the selection toolbar has exited: that exit used
  // to clear the document selection, which WebKit uses as the box's caret, dropping every key.
  await expect(page.getByRole("toolbar", { name: "Selected text actions" })).toHaveCount(0);
  await expect(popup.getByRole("textbox")).toBeFocused();
  await page.keyboard.type("Explain the selected title");
  await expect(popup.getByRole("textbox")).toHaveValue("Explain the selected title");
  await popup.getByRole("button", { name: "Ask question" }).click();
  await expect(popup.getByText("A private answer with a follow-up.")).toBeVisible();
  await expect(popup.getByRole("button", { name: "Copy response" })).toBeVisible();
  await popup.getByRole("button", { name: "Copy response" }).click();
  await expect(popup.getByRole("status")).toHaveText("Assistant response copied exactly.");
  const firstSessionId = requests[0].session_id as string;
  await popup.getByRole("textbox").fill("Keep this follow-up unsent");
  await popup.getByRole("button", { name: "Hide Ask Nebula" }).click();
  await expect(popup).toHaveCount(0);
  const launcher = page.getByRole("button", { name: /Show Ask Nebula, Response ready/ });
  await expect(launcher).toBeVisible();
  await page.getByRole("heading", { name: "Scratch Project", exact: true }).evaluate(element => {
    const range = document.createRange(); range.selectNodeContents(element);
    const selection = getSelection(); selection?.removeAllRanges(); selection?.addRange(range);
    element.dispatchEvent(new PointerEvent("pointerup", { bubbles: true }));
  });
  await page.getByRole("button", { name: "Ask Nebula", exact: true }).click();
  const secondPopup = page.getByRole("dialog", { name: "Ask Nebula", exact: true });
  await expect(secondPopup).toHaveCount(1);
  await expect(launcher).toBeVisible();
  await secondPopup.getByRole("textbox").fill("Keep this second question independent");
  await secondPopup.getByRole("button", { name: "Ask question" }).click();
  await expect(secondPopup.getByText("A private answer with a follow-up.")).toBeVisible();
  const secondSessionId = requests[1].session_id as string;
  expect(secondSessionId).not.toBe(firstSessionId);
  await secondPopup.getByRole("button", { name: "Close Ask Nebula" }).click();
  await expect(secondPopup).toHaveCount(0);
  await expect.poll(() => discarded.has(secondSessionId)).toBe(true);
  const moveLauncher = page.getByRole("button", { name: "Move hidden Ask Nebula" });
  const start = await launcher.boundingBox();
  await moveLauncher.focus();
  await page.keyboard.press("ArrowLeft");
  const moved = await launcher.boundingBox();
  expect(moved!.x).toBeLessThan(start!.x);
  expect(requests).toHaveLength(2);
  // Playwright's WebKit build segfaults in its compositor thread about a second after the mouse
  // drags a fixed-position element: every drag loop crashed within 20 drags, keyboard loops never
  // did. WebKit moves the pill and the popup with the keyboard; Chromium covers the pointer drags.
  if (browserName === "webkit") for (let step = 0; step < 20; step++) await page.keyboard.press("ArrowUp");
  else await moveLauncher.dragTo(page.locator("body"), { targetPosition: { x: 24, y: 120 } });
  const dragged = await launcher.boundingBox();
  expect(dragged!.x).toBeGreaterThanOrEqual(0);
  expect(dragged!.y).toBeGreaterThanOrEqual(0);
  const launcherBounds = await launcher.boundingBox();
  expect(launcherBounds!.x).toBeGreaterThanOrEqual(0);
  expect(launcherBounds!.x + launcherBounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  expect((await new AxeBuilder({ page }).include('[aria-label^="Show Ask Nebula"]').analyze()).violations).toEqual([]);
  await page.evaluate(() => { history.pushState({}, "", "/settings"); window.dispatchEvent(new PopStateEvent("popstate")); });
  await expect(page).toHaveURL(/\/settings$/);
  await expect(launcher).toBeVisible();
  await page.evaluate(() => { history.pushState({}, "", "/?view=chat"); window.dispatchEvent(new PopStateEvent("popstate")); });
  if ((page.viewportSize()?.width ?? 1000) <= 760) {
    const navigation = page.getByRole("navigation", { name: "Mobile operator navigation" });
    await expect(navigation).toBeVisible();
    const navBounds = await navigation.boundingBox();
    const pillBounds = await launcher.boundingBox();
    expect(pillBounds!.y + pillBounds!.height).toBeLessThanOrEqual(navBounds!.y - 8);
    await navigation.getByRole("button", { name: "Activity", exact: true }).click();
    await expect(page).toHaveURL(/view=activity/);
    await expect(launcher).toBeVisible();
    await navigation.getByRole("button", { name: "Chat", exact: true }).click();
  }
  await page.evaluate(() => { history.pushState({}, "", "/project"); window.dispatchEvent(new PopStateEvent("popstate")); });
  await launcher.click();
  await expect(popup.getByText("A private answer with a follow-up.")).toBeVisible();
  await expect(popup.getByRole("textbox")).toHaveValue("Keep this follow-up unsent");
  expect(requests).toHaveLength(2);
  const bounds = await popup.boundingBox(); const viewport = page.viewportSize()!;
  expect(bounds!.x).toBeGreaterThanOrEqual(0); expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(viewport.width);
  expect(bounds!.width).toBeLessThanOrEqual(560);
  await expect(popup).not.toHaveAttribute("aria-modal", "true");
  const handle = popup.getByRole("button", { name: "Move Ask Nebula" });
  const handleBounds = (await handle.boundingBox())!;
  const beforeMove = (await popup.boundingBox())!;
  if (browserName === "webkit") {
    await handle.focus();
    for (let step = 0; step < 9; step++) await page.keyboard.press("ArrowDown");
  } else {
    await page.mouse.move(handleBounds.x + 20, handleBounds.y + 20);
    await page.mouse.down();
    await page.mouse.move(handleBounds.x + 20, handleBounds.y + 240, { steps: 8 });
    await page.mouse.up();
  }
  expect((await popup.boundingBox())!.y).toBeGreaterThan(beforeMove.y);
  await handle.focus();
  await page.keyboard.press("ArrowUp");
  // Moving the popup does not navigate away from the current page.
  const urlBeforeClose = page.url();
  await expect(popup).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(popup).toBeVisible();
  await expect(popup.getByText("A private answer with a follow-up.")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("popup.png") });
  expect((await new AxeBuilder({ page }).include('[role="dialog"]').analyze()).violations).toEqual([]);
  await popup.getByRole("button", { name: "Close Ask Nebula" }).click();
  await expect(popup).toHaveCount(0); await expect.poll(() => discarded.has(firstSessionId)).toBe(true);
  await expect(page).toHaveURL(urlBeforeClose);
  await expect(page.getByText("A private answer with a follow-up.")).toHaveCount(0);
});

test("tool suggestions key settings gate the project opt-in", async ({ page }, testInfo) => {
  let integration: Record<string, unknown> = { source: null, available: false, vault_available: true, last_test: null, projects_using: 0 };
  let savedKeyBody: Record<string, unknown> | undefined;
  let durableScope = {
    ...entity, id: "scope-scratch", engagement_id: "scratch-project", allowed_cidrs: [] as string[], allowed_domains: [] as string[],
    allowed_urls: [] as string[], allowed_ports: [] as number[], allow_all_targets: false, not_before: null, not_after: null,
    prohibited_actions: [] as string[], local_only: false, tool_suggestions: false, max_concurrency: 1, grants: [] as unknown[], revision: 1,
  };
  let scopePutBody: Record<string, unknown> | undefined;
  await page.context().route("**/api/v1/integrations/typesafe**", async (route) => {
    const method = route.request().method();
    if (method === "PUT") {
      savedKeyBody = route.request().postDataJSON();
      integration = { source: "vault", available: true, vault_available: true, projects_using: 0, last_test: { tested_at: new Date().toISOString(), ok: true, latency_ms: 412, model: "jev-1.13.0" } };
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(integration) });
  });
  await page.context().route("**/api/v1/engagements/scratch-project/scope", async (route) => {
    if (route.request().method() === "PUT") {
      scopePutBody = route.request().postDataJSON();
      durableScope = { ...durableScope, ...scopePutBody, revision: durableScope.revision + 1 } as typeof durableScope;
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(durableScope) });
  });

  // Phone widths land on the settings lens, which has no navigation links.
  await openWorkspace(page, "/settings#setup-settings", "Settings");
  await page.getByRole("link", { name: "Advanced settings", exact: true }).click();
  await page.locator("details.settings-group > summary", { hasText: "Project Policy" }).click();
  const option = page.getByRole("checkbox", { name: /Suggest tools with TypeSafe Jev/ });
  await expect(option).toBeDisabled();
  await page.getByRole("link", { name: /Add a key in Settings › Integrations/ }).click();

  const section = page.locator("#typesafe-integration-settings");
  await expect(section).toBeInViewport();
  await expect(section.getByText("Not configured")).toBeVisible();
  const key = section.getByLabel("TypeSafe API key");
  await expect(key).toHaveAttribute("type", "password");
  await key.fill("ts-e2e-secret");
  await section.getByRole("button", { name: "Save and test" }).click();
  await expect(section.getByText("Working")).toBeVisible();
  await expect(section.getByText("Saved in OS keychain")).toBeVisible();
  await expect(section.getByText(/412 ms · jev-1\.13\.0/)).toBeVisible();
  expect(savedKeyBody).toEqual({ secret: "ts-e2e-secret", persistence: "vault" });
  await expect(page.locator("body")).not.toContainText("ts-e2e-secret");
  const geometry = await section.evaluate((node) => ({ scroll: node.scrollWidth, client: node.clientWidth, viewport: window.innerWidth, right: node.getBoundingClientRect().right }));
  expect(geometry.scroll).toBeLessThanOrEqual(geometry.client + 1);
  expect(geometry.right).toBeLessThanOrEqual(geometry.viewport + 1);
  await section.screenshot({ path: testInfo.outputPath("typesafe-settings.png") });

  await page.locator("details.settings-group > summary", { hasText: "Project Policy" }).click();
  await expect(option).toBeEnabled();
  // The group expands and scrolls into place; act once the option has settled.
  await option.scrollIntoViewIfNeeded();
  await expect(option).toBeInViewport();
  await option.check();
  await page.getByRole("button", { name: "Save scope" }).click();
  await expect.poll(() => scopePutBody?.tool_suggestions).toBe(true);
  await page.locator("#tool-suggestions-option").screenshot({ path: testInfo.outputPath("tool-suggestions-option.png") });
  await page.getByLabel("Local only").check();
  await expect(option).toBeDisabled();
  await expect(option).not.toBeChecked();
  await expect(page.getByText("Unavailable while Local only is on.")).toBeVisible();
});

reloadTest("assistant upgrade tool suggestions chip shows the live turn and survives reload", async ({ page }, testInfo) => {
  const longName = `mcp.tracker.${"long_tool_identifier_".repeat(8)}`;
  const suggestions = {
    status: "suggested", preloaded: ["mcp.tracker.search_issues"], suggested: ["mcp.tracker.get_issue", "mcp.tracker.link_issues"],
    used: ["mcp.tracker.get_issue"], loaded_by_model: [longName], unloaded_count: 38, on_demand_count: 41, model: "jev-1.13.0", latency_ms: 412, error: null,
  };
  const provider = {
    ...entity, id: "provider-jev", name: "Jev chip provider", provider_type: "vllm", endpoint: "http://127.0.0.1:8000/v1", enabled: true, is_local: true,
    secret_ref: null, model_allowlist: ["jev-chip-model"], capabilities: { streaming: true, tools: true },
    privacy: { local_only: true, permits_sensitive_data: true }, metadata: { default_model: "jev-chip-model" },
  };
  let restored = false;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([provider]) });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(restored ? [{
        ...entity, id: "jev-session", engagement_id: "scratch-project", title: "Find the login ticket", backend: "provider",
        provider_profile_id: provider.id, model: "jev-chip-model", metadata: {},
      }] : []) });
      return;
    }
    if (path.endsWith("/chat/sessions/jev-session/messages")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([
        { ...entity, id: "jev-user", engagement_id: "scratch-project", session_id: "jev-session", sequence: 1, role: "user", content: "Is there a ticket for the login redirect bug?", citations: [], metadata: {} },
        { ...entity, id: "jev-assistant", engagement_id: "scratch-project", session_id: "jev-session", sequence: 2, role: "assistant", content: "Yes, TRK-412 tracks it.", citations: [], metadata: { tool_results: [], tool_suggestions: suggestions } },
      ]) });
      return;
    }
    if (path.endsWith("/chat/sessions/jev-session/pending-turn")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: "null" });
      return;
    }
    if (path.endsWith("/chat/sessions/jev-session/state")) {
      await route.fulfill({ json: { schema: "nebula.session-state/v1", session_id: "jev-session", revision: 1, turn_id: "jev-turn", execution: "completed", busy: false, detail: "Response completed.", connection: "connected", actions: ["check_status"], pending: [], decisions: [] } });
      return;
    }
    await route.fallback();
  });
  await page.addInitScript((toolSuggestions) => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const frames = [
        { type: "started", provider_id: "provider-jev", model: "jev-chip-model", session_id: "jev-session", turn_id: "jev-turn" },
        { type: "done", provider_id: "provider-jev", model: "jev-chip-model", session_id: "jev-session", turn_id: "jev-turn", message: { id: "jev-assistant", role: "assistant", content: "Yes, TRK-412 tracks it." }, usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 }, citations: [], tool_suggestions: toolSuggestions },
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          frames.forEach((frame) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`)));
          controller.enqueue(encoder.encode("data: [DONE]\n\n"));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  }, suggestions);

  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByPlaceholder("Ask about this project…").fill("Is there a ticket for the login redirect bug?");
  await page.getByRole("button", { name: "Send message" }).click();
  const chip = page.locator(".tool-suggestion-chip");
  await expect(chip.locator("summary")).toHaveText(/Tool suggestions\s*2 suggested · 1 preloaded · 1 loaded/);
  await chip.locator("summary").click();
  await expect(chip.getByRole("list", {name: "Suggested and used"})).toContainText("mcp.tracker.get_issue");
  await expect(chip.getByRole("list", {name: "Preloaded"})).toContainText("mcp.tracker.search_issues");
  await expect(chip.getByRole("list", {name: "Suggested · unused"})).toContainText("mcp.tracker.link_issues");
  await expect(chip.getByText("38 on-demand tools stayed unloaded.")).toBeVisible();
  await expect(chip.getByText("Jev 1.13.0 · 412 ms")).toBeVisible();
  await expect(chip.getByRole("list", {name: "Loaded by the model"})).toContainText(longName);
  expect(await chip.locator(".tool-suggestion-body").evaluate(panel => panel.scrollWidth - panel.clientWidth)).toBeLessThanOrEqual(1);
  expect((await new AxeBuilder({page}).include(".tool-suggestion-chip").analyze()).violations).toEqual([]);
  expect(await chip.evaluate(node => {
    const answer = node.closest("article")?.querySelector(".assistant-markdown");
    return Boolean(answer && answer.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING);
  })).toBe(true);
  await expect(page.getByText("Yes, TRK-412 tracks it.")).toBeVisible();
  await expect(page.getByText("Response status could not sync")).toHaveCount(0);
  await chip.locator("xpath=ancestor::article").screenshot({ path: testInfo.outputPath("tool-suggestion-chip.png") });
  if (testInfo.project.name.startsWith("mobile-")) {
    const box = await chip.locator("summary").boundingBox();
    expectTouchTarget(box?.height ?? 0);
    const fits = await chip.evaluate((node) => node.getBoundingClientRect().right <= window.innerWidth + 1);
    expect(fits).toBe(true);
  }

  restored = true;
  await page.goto("/?view=chat&session=jev-session");
  const restoredChip = page.locator(".tool-suggestion-chip");
  await expect(restoredChip.locator("summary")).toHaveText(/Tool suggestions\s*2 suggested · 1 preloaded · 1 loaded/);
  await restoredChip.locator("summary").focus();
  await page.keyboard.press("Enter");
  await expect(restoredChip.getByText("mcp.tracker.get_issue")).toBeVisible();
});

/**
 * Published structured results: whatever an agent hands the operator, shown
 * without a registered schema. The fixture is deliberately generic — it is not
 * a Nebula result type — so the journey proves the dashboard derives its views
 * from the runtime shape alone.
 */
const publishedResults = [
  {
    ...entity,
    id: "snapshot-2",
    engagement_id: "scratch-project",
    title: "Mapped the call graph",
    summary: "Where the login path goes next",
    producer: "dashboard.publish",
    origin: "agent",
    labels: [],
    stats: { byte_size: 220, node_count: 14, max_depth: 3, root_type: "object", top_level_count: 3 },
    has_hints: false,
    preview: [{ key: "phase", value: "analysis", truncated: false }],
    stream: "goal-1",
    stream_label: "Refactor the auth handler",
    sequence: 2,
    chat_session_id: "results-chat",
    tool_call_id: null,
  },
  {
    ...entity,
    id: "snapshot-3",
    engagement_id: "scratch-project",
    title: "Verdict snapshot",
    summary: "",
    producer: "dashboard.publish",
    origin: "agent",
    labels: [],
    stats: { byte_size: 180, node_count: 8, max_depth: 2, root_type: "object", top_level_count: 3 },
    has_hints: false,
    preview: [],
    stream: "goal-1",
    stream_label: "Refactor the auth handler",
    sequence: 3,
    chat_session_id: "results-chat",
    tool_call_id: null,
  },
  {
    ...entity,
    id: "snapshot-1",
    engagement_id: "scratch-project",
    title: "Read the handler",
    summary: "",
    producer: "dashboard.publish",
    origin: "agent",
    labels: [],
    stats: { byte_size: 90, node_count: 4, max_depth: 2, root_type: "object", top_level_count: 2 },
    has_hints: false,
    preview: [],
    stream: "goal-1",
    stream_label: "Refactor the auth handler",
    sequence: 1,
    chat_session_id: "results-chat",
    tool_call_id: null,
  },
];

const publishedPayloads: Record<string, unknown> = {
  "snapshot-2": {
    phase: "analysis",
    checked_at: "2026-07-12T10:00:00Z",
    callers: [
      { symbol: "login", file: "auth/session.py", line: 42 },
      { symbol: "refresh", file: "auth/session.py", line: 88 },
    ],
    nodes: [{ id: "login" }, { id: "verify" }],
    edges: [{ source: "login", target: "verify" }],
  },
  "snapshot-3": {
    verdict: "refuted",
    rationale: "prior persistence failure cannot be reproduced against the current build",
    checked: ["session-store", "token-refresh"],
  },
  "snapshot-1": {
    language: "python",
    code: "def login(request):\n    token = read_token(request)\n    return verify(token)",
  },
};

async function installPublishedResults(page: Page) {
  // Playwright globs stop at a path separator, so the collection and one
  // result need their own patterns.
  await page.route("**/api/v1/projects/*/structured-results**", async route => {
    const url = new URL(route.request().url());
    const identity = url.pathname.split("/").at(-1);
    if (identity && identity !== "structured-results") {
      const summary = publishedResults.find(item => item.id === identity);
      if (!summary) return route.fulfill({ status: 404, json: { detail: "That result belongs to another project" } });
      const { has_hints: _hints, preview: _preview, ...record } = summary;
      return route.fulfill({ json: { ...record, result: publishedPayloads[identity], hints: null } });
    }
    const session = url.searchParams.get("chat_session_id");
    const rows = session ? publishedResults.filter(item => item.chat_session_id === session) : publishedResults;
    await route.fulfill({ json: rows });
  });
}

test("stabilization Results explores a published result it has never seen and keeps the raw JSON", async ({ page }) => {
  await installPublishedResults(page);
  await page.goto("/projects/scratch-project/results/snapshot-2");

  // The steps of one piece of work stay together, newest first.
  const stream = page.getByRole("region", { name: "Stream Refactor the auth handler" });
  await expect(stream.getByRole("button", { name: /2\. Mapped the call graph/ })).toBeVisible();
  await expect(stream.getByRole("button", { name: /1\. Read the handler/ })).toBeVisible();

  // Overview: top-level values, and the collections with their counts.
  await expect(page.getByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByText("analysis")).toBeVisible();
  await expect(page.getByRole("button", { name: /^callers/ })).toContainText("array · 2 items");

  // A homogeneous collection becomes a sortable table with inferred columns.
  await page.getByRole("tab", { name: "Table" }).click();
  await expect(page).toHaveURL(/view=table/);
  for (const column of ["symbol", "file", "line"]) {
    await expect(page.getByRole("columnheader", { name: new RegExp(`^${column}`) })).toBeVisible();
  }
  const symbol = page.getByRole("columnheader", { name: /^symbol/ });
  await expect(symbol).toHaveAttribute("aria-sort", "none");
  await symbol.getByRole("button").click();
  await expect(page.getByRole("columnheader", { name: /^symbol/ })).toHaveAttribute("aria-sort", "ascending");

  // Relationships are offered because the result actually carries them, and
  // the same relationships are readable without the picture.
  await page.getByRole("tab", { name: "Relationships" }).click();
  await expect(page.getByRole("table", { name: /Relationships in/ })).toContainText("verify");

  // The tree reaches everything, and the raw view is the authority.
  await page.getByRole("tab", { name: "Tree" }).click();
  await page.getByRole("searchbox", { name: /Search property names/ }).fill("session.py");
  await expect(page.getByRole("status").filter({ hasText: /match/ })).toBeVisible();

  await page.getByRole("tab", { name: "Raw" }).click();
  await expect(page.getByLabel("Raw result text")).toContainText('"symbol": "login"');
  await expect(page.getByText("The result exactly as it was published")).toBeVisible();

  const accessibility = await new AxeBuilder({ page }).include(".results-page").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("stabilization Results opens one detail inspector and returns focus when it closes", async ({ page }) => {
  await installPublishedResults(page);
  await page.goto("/projects/scratch-project/results/snapshot-2");

  const opener = page.getByRole("button", { name: /^callers/ });
  await opener.click();
  const inspector = page.getByRole("complementary", { name: "callers" });
  await expect(inspector.getByText("$.callers")).toBeVisible();
  await expect(inspector.getByRole("button", { name: "Copy path" })).toBeVisible();

  await page.getByRole("button", { name: "Close detail" }).click();
  await expect(page.getByText("$.callers")).toBeHidden();
  await expect(opener).toBeFocused();

  // The route back to the raw result changes the view, so closing the
  // inspector then leaves focus on the selected tab rather than nowhere.
  await opener.click();
  await inspector.getByRole("button", { name: /Show in raw result/ }).click();
  await expect(page.getByLabel("Raw result text")).toContainText('"callers"');
  await page.getByRole("button", { name: "Close detail" }).click();
  await expect(page.getByRole("tab", { name: "Raw" })).toBeFocused();
});

test("stabilization legacy visuals link opens Project Snapshot", async ({ page }) => {
  await installPublishedResults(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "results-chat", engagement_id: "scratch-project", title: "Refactor auth", backend: "provider", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/results-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/results-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=results-chat&drawer=visuals");

  const panel = page.getByRole("dialog", { name: "Project Snapshot" });
  await expect(panel.getByRole("region", { name: "Project summary" })).toBeVisible();
  await expect(page).not.toHaveURL(/drawer=/);
  await expect(page.getByRole("button", { name: "Close details" })).toHaveCount(0);
  await expect(panel.getByRole("link", { name: "Open dashboard" })).toHaveAttribute("href", "/projects/scratch-project");
  await expect(panel.getByText("Nothing published yet")).toHaveCount(0);
  await expect(panel.getByRole("tab", { name: "Overview" })).toHaveCount(0);
});

test("stabilization goal mode keeps the panel and its actions on Core's revision", async ({ page }) => {
  // Core advances a goal on every turn it dispatches. A panel that read the
  // goal once shows stale numbers and, worse, sends a stale revision with
  // Pause or Cancel — which Core refuses, so the control looks inert.
  const goal = {
    ...entity,
    id: "goal-1",
    engagement_id: "scratch-project",
    session_id: "goal-chat",
    objective: "Refactor the auth handler",
    completion_criteria: ["The handler is covered by tests"],
    plan: [],
    current_step: 0,
    status: "running",
    usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
    elapsed_seconds: 0,
    children_started: 0,
    linked_turn_ids: [],
    completion_evidence: [],
    skill_snapshots: [],
    revision: 2,
  };
  const goalSession = { ...entity, id: "goal-chat", engagement_id: "scratch-project", title: "Goal chat", backend: "provider", metadata: {} };
  let reads = 0;
  const rejected: string[] = [];
  await page.route("**/api/v1/chat/sessions/*/goal", async route => {
    // The goal advances once after the panel opened, the way it does when the
    // model takes a step. A read itself never changes it.
    reads += 1;
    if (reads === 2) {
      goal.current_step += 1;
      goal.revision += 1;
    }
    await route.fulfill({ json: goal });
  });
  await page.route("**/api/v1/chat/sessions/*/goal/actions", async route => {
    const body = route.request().postDataJSON();
    if (body.expected_revision !== goal.revision) {
      rejected.push(`${body.action}@${body.expected_revision}`);
      await route.fulfill({ status: 409, json: { detail: "goal changed on another device; reload before retrying" } });
      return;
    }
    goal.status = body.action === "pause" ? "paused" : goal.status;
    goal.revision += 1;
    await route.fulfill({ json: goal });
  });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [goalSession] });
    } else if (path.endsWith("/chat-sessions/goal-chat")) {
      await route.fulfill({ json: goalSession });
    } else if (path.endsWith("/chat/sessions/goal-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/goal-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=goal-chat");

  const panel = await openConversationGoal(page);
  await expect(panel.locator(".chat-goal-heading > strong")).toHaveText("Refactor the auth handler");

  // The panel follows Core rather than the moment the conversation opened.
  const firstStep = await panel.locator(".chat-goal-step").innerText();
  await expect.poll(async () => panel.locator(".chat-goal-step").innerText(), { timeout: 15_000 })
    .not.toBe(firstStep);

  // Pausing now carries the revision Core holds, so it takes effect.
  await panel.getByRole("button", { name: "Pause" }).click();
  await expect(panel.locator(".chat-goal-status")).toHaveText("paused");
  await expect(panel.getByRole("alert")).toHaveCount(0);
  expect(rejected).toEqual([]);
});

test("stabilization goal mode shows token progress before provider usage settles", async ({ page }) => {
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode('data: {"type":"started","provider_id":"provider-1","model":"model-1","session_id":"goal-live-chat","turn_id":"goal-live-turn"}\n\n'));
          controller.enqueue(encoder.encode('data: {"type":"delta","provider_id":"provider-1","model":"model-1","delta":"A streamed answer is growing while the provider is still working."}\n\n'));
          globalThis.setTimeout(() => {
            controller.enqueue(encoder.encode('data: {"type":"done","provider_id":"provider-1","model":"model-1","session_id":"goal-live-chat","turn_id":"goal-live-turn","message":{"id":"goal-live-answer","role":"assistant","content":"A streamed answer is growing while the provider is still working."},"usage":{"input_tokens":18,"output_tokens":12,"total_tokens":30},"finish_reason":"stop","citations":[]}\n\n'));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          }, 1_500);
        },
      }), { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });
  await installReasoningProvider(page);
  const goal = {
    ...entity,
    id: "goal-live",
    engagement_id: "scratch-project",
    session_id: "goal-live-chat",
    objective: "Watch live usage",
    completion_criteria: ["Usage is visible while streaming"],
    plan: [],
    current_step: 0,
    status: "running",
    usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
    elapsed_seconds: 0,
    children_started: 0,
    linked_turn_ids: [],
    completion_evidence: [],
    skill_snapshots: [],
    revision: 2,
  };
  const goalSession = {
    ...entity,
    id: "goal-live-chat",
    engagement_id: "scratch-project",
    title: "Live goal",
    backend: "provider",
    provider_profile_id: reasoningProvider.id,
    harness_profile_id: null,
    harness_session_id: null,
    model: "model-a",
    metadata: {},
  };
  await page.route("**/api/v1/chat/sessions/*/goal", route => route.fulfill({ json: goal }));
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [goalSession] });
    } else if (path.endsWith("/chat-sessions/goal-live-chat")) {
      await route.fulfill({ json: goalSession });
    } else if (path.endsWith("/chat/sessions/goal-live-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/goal-live-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=goal-live-chat");

  const panel = await openConversationGoal(page);
  await page.getByPlaceholder("Ask about this project…").fill("Explain the current progress.");
  await page.getByRole("button", { name: "Send message" }).click();

  const liveTokens = panel.getByTitle(/Estimated while this turn streams/);
  await expect(liveTokens).toHaveText(/~[1-9][0-9]* tokens/);
  await expect(page.getByText("A streamed answer is growing", { exact: false })).toBeVisible();
  await expect(liveTokens).toHaveCount(0, { timeout: 10_000 });
});

test("assistant live guidance adds a goal supervisor note and says when the agent hears it", async ({ page }) => {
  await installReasoningProvider(page);
  const goal: Record<string, unknown> = {
    ...entity,
    id: "goal-notes",
    engagement_id: "scratch-project",
    session_id: "goal-notes-chat",
    objective: "Audit the parser",
    completion_criteria: ["Report every crash"],
    plan: ["Fuzz", "Triage"],
    current_step: 1,
    status: "running",
    usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
    elapsed_seconds: 0,
    children_started: 0,
    linked_turn_ids: [],
    completion_evidence: [],
    skill_snapshots: [],
    supervisor_notes: [],
    revision: 3,
  };
  const goalSession = {
    ...entity,
    id: "goal-notes-chat",
    engagement_id: "scratch-project",
    title: "Supervised goal",
    backend: "provider",
    provider_profile_id: reasoningProvider.id,
    harness_profile_id: null,
    harness_session_id: null,
    model: "model-a",
    metadata: {},
  };
  const posted: string[] = [];
  let failNext = true;
  await page.route("**/api/v1/chat/sessions/*/goal", route => route.fulfill({ json: goal }));
  await page.route("**/api/v1/chat/sessions/*/goal/notes**", async route => {
    const request = route.request();
    if (request.method() === "POST") {
      if (failNext) {
        failNext = false;
        await route.fulfill({ status: 503, json: { detail: "Core is busy; try again." } });
        return;
      }
      const text = (request.postDataJSON() as { text: string }).text;
      posted.push(text);
      goal.supervisor_notes = [{ id: "note-1", text, author: "operator", created_at: "2026-11-23T10:00:00Z" }];
      goal.revision = 4;
      await route.fulfill({ status: 201, json: { goal, note_id: "note-1", delivery: "next_step" } });
    } else if (request.method() === "DELETE") {
      goal.supervisor_notes = [];
      goal.revision = 5;
      await route.fulfill({ json: { goal, note_id: "note-1", delivery: "next_step" } });
    } else await route.fallback();
  });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [goalSession] });
    } else if (path.endsWith("/chat-sessions/goal-notes-chat")) {
      await route.fulfill({ json: goalSession });
    } else if (path.endsWith("/chat/sessions/goal-notes-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/goal-notes-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=goal-notes-chat");

  const panel = await openConversationGoal(page);
  const addNote = panel.getByRole("button", { name: "Add note", exact: true });
  await addNote.click();
  const field = panel.getByLabel("Supervisor note");
  await expect(field).toBeFocused();
  await field.fill("Skip the CLI; focus on the heap.");
  const submit = panel.locator(".chat-goal-note-form").getByRole("button", { name: "Add note" });
  await submit.click();
  // A refused save keeps the draft for a retry.
  await expect(panel.getByRole("alert")).toContainText("Core is busy");
  await expect(field).toHaveValue("Skip the CLI; focus on the heap.");
  await submit.click();
  await expect(panel.getByRole("status").filter({ hasText: "before its next step" })).toBeVisible();
  expect(posted).toEqual(["Skip the CLI; focus on the heap."]);
  await expect(field).toHaveCount(0);

  const notes = panel.locator(".chat-goal-notes");
  await expect(notes.locator("summary")).toHaveText("Supervisor notes · 1");
  await notes.locator("summary").click();
  await expect(notes).toContainText("Skip the CLI; focus on the heap.");
  const remove = notes.getByRole("button", { name: "Remove note" });
  await expect(remove).toBeVisible();
  const viewport = page.viewportSize();
  if (viewport && viewport.width <= 430) {
    const box = await remove.boundingBox();
    expect(box?.width ?? 0).toBeGreaterThanOrEqual(44);
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await remove.click();
  await expect(notes).toHaveCount(0);
});


const reasoningProvider = {
  ...entity,
  id: "provider-a",
  name: "Local reasoning provider",
  provider_type: "vllm",
  endpoint: "http://127.0.0.1:8000/v1",
  enabled: true,
  is_local: true,
  secret_ref: null,
  model_allowlist: ["model-a"],
  capabilities: { streaming: true },
  privacy: { local_only: true, permits_sensitive_data: true },
  metadata: { default_model: "model-a" },
};

async function installReasoningProvider(page: Page) {
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ json: [reasoningProvider] });
      return;
    }
    if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [] });
      return;
    }
    await route.fallback();
  });
}

test("stabilization an unfinished reply degrades quietly and keeps the chat usable", async ({ page }) => {
  // A reasoning model that spends its budget thinking returns no prose. The
  // turn is resumable and needs nothing decided, so it must not read as a
  // broken conversation.
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const encoder = new TextEncoder();
      const frames: unknown[] = [
        { type: "started", provider_id: "provider-a", model: "model-a", session_id: "unfinished-session", turn_id: "unfinished-turn" },
        { type: "reasoning", provider_id: "provider-a", model: "model-a", delta: "Weighing the options." },
        {
          type: "error",
          feature: "chat",
          code: "provider_final_answer_missing",
          detail: "provider returned no operator-facing answer after bounded recovery",
          retryable: true,
          session_id: "unfinished-session",
        },
      ];
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            for (const frame of frames) controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
            controller.enqueue(encoder.encode("data: [DONE]\n\n"));
            controller.close();
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } },
      );
    };
  });
  await installReasoningProvider(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Give me a visible answer.");
  await page.getByRole("button", { name: "Send message" }).click();

  const notice = page.locator(".chat-recovery-notice.unfinished");
  await expect(notice).toBeVisible();
  await expect(notice).toContainText("only the written answer is missing");
  await expect(notice.getByRole("button", { name: "Finish the answer" })).toBeVisible();

  // No alarm, and no suggestion that the conversation itself is broken.
  await expect(page.locator(".chat-recovery-notice").getByRole("alert")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Reload conversation" })).toHaveCount(0);
  // The operator can simply keep talking.
  await expect(composer).toBeEnabled();
});

test("stabilization an operator chooses how much a provider model may think", async ({ page }) => {
  const sent: unknown[] = [];
  await page.route("**/api/v1/chat/completions", async route => {
    sent.push(route.request().postDataJSON());
    await route.fulfill({
      status: 200,
      headers: { "content-type": "text/event-stream" },
      body: [
        'data: {"type":"started","provider_id":"provider-a","model":"model-a","session_id":"effort-session","turn_id":"effort-turn"}',
        'data: {"type":"delta","provider_id":"provider-a","model":"model-a","delta":"Answered."}',
        'data: {"type":"done","provider_id":"provider-a","model":"model-a","session_id":"effort-session","turn_id":"effort-turn","message":{"id":"effort-assistant","role":"assistant","content":"Answered."},"usage":{"input_tokens":4,"output_tokens":2,"total_tokens":6},"finish_reason":"stop","citations":[]}',
        "data: [DONE]",
        "",
      ].join("\n\n"),
    });
  });
  await installReasoningProvider(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  const effort = page.getByRole("combobox", { name: "Reasoning effort" });
  await expect(effort).toBeVisible();
  // The model's own default is the starting point, not a level Nebula picked.
  await expect(effort).toHaveValue("");
  await effort.selectOption("none");
  await page.getByRole("button", { name: "Close assistant settings" }).click();

  const composer = page.getByPlaceholder("Ask about this project…");
  await composer.fill("Answer briefly.");
  await page.getByRole("button", { name: "Send message" }).click();
  await expect(page.getByText("Answered.")).toBeVisible();
  expect((sent[0] as { reasoning_effort?: string }).reasoning_effort).toBe("none");
});

const delegated = [
  {
    id: "sub-1",
    name: "Map documented API routes",
    task: "List every documented route and compare it against the router files.",
    status: "running",
    parent_session_id: "subagent-chat",
    parent_turn_id: "turn-1",
    child_session_id: "child-1",
    child_turn_id: "child-turn-1",
    step_count: 6,
    recent_steps: [{ tool: "read_file", detail: "openapi.yaml", status: "complete" }],
    approval: null,
    usage: { input_tokens: 4000, output_tokens: 2200, total_tokens: 6200 },
    started_at: "2026-09-20T10:00:00Z",
    finished_at: null,
    elapsed_seconds: 38,
    result: "",
    error: null,
    result_message_id: null,
    capabilities: {
      tool_names: ["notes.write"],
      mcp_server_ids: [],
      hook_ids: ["child-audit"],
      include_knowledge: true,
      command_runtime: false,
      skills: [{ name: "route-review", path: "/project/.agents/skills/route-review/SKILL.md" }],
    },
  },
  {
    id: "sub-2",
    name: "Review session handling code",
    task: "Read the session store and report anything that weakens it.",
    status: "waiting_approval",
    parent_session_id: "subagent-chat",
    parent_turn_id: "turn-1",
    child_session_id: "child-2",
    child_turn_id: "child-turn-2",
    step_count: 3,
    recent_steps: [],
    approval: { id: "approval-1", status: "pending", tool: "run_command", detail: "npm ls --all --json", risk_class: "workspace_write", rationale: "Wants to run a command in the workspace" },
    usage: { input_tokens: 1000, output_tokens: 200, total_tokens: 1200 },
    started_at: "2026-09-20T10:00:00Z",
    finished_at: null,
    elapsed_seconds: 64,
    result: "",
    error: null,
    result_message_id: null,
  },
  {
    id: "sub-3",
    name: "Verify interrupted workspace update",
    task: "Recover the interrupted child turn before reporting to its parent.",
    status: "recovering",
    parent_session_id: "subagent-chat",
    parent_turn_id: "turn-1",
    child_session_id: "child-3",
    child_turn_id: "child-turn-3",
    step_count: 2,
    recent_steps: [{ tool: "write_file", detail: "recovery-proof.txt", status: "running" }],
    approval: null,
    usage: { input_tokens: 800, output_tokens: 100, total_tokens: 900 },
    started_at: "2026-09-20T10:00:00Z",
    finished_at: null,
    elapsed_seconds: 66,
    result: "",
    error: "Core restarted while the child effect outcome was unknown.",
    result_message_id: null,
  },
];

reloadTest("assistant upgrade posted subagent failures stay collapsed after the answer", async ({ page }) => {
  const sessionId = "subagent-failure-chat";
  const failure = "Error: required native hook did not complete: " + "unfinished task lease; ".repeat(25);
  const posted = `Subagent failed: Check image copy\n\n${failure}\n\nLast step: message_parent(complete)`;
  await installReasoningProvider(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions") && route.request().method() === "GET") {
      await route.fulfill({ json: [{ ...entity, id: sessionId, engagement_id: "scratch-project", title: "Image copy check", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: { message_count: 33 } }] });
    } else if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) {
      await route.fulfill({ json: [
        ...Array.from({length: 30}, (_, index) => ({ ...entity, id: `earlier-${index}`, engagement_id: "scratch-project", session_id: sessionId, sequence: index + 1, role: "assistant", content: `Earlier context ${index}: ${"detail ".repeat(24)}`, citations: [], metadata: {} })),
        { ...entity, id: "parent-answer", engagement_id: "scratch-project", session_id: sessionId, sequence: 31, role: "assistant", content: "I could not verify the historical bug.", citations: [], metadata: {} },
        { ...entity, id: "child-failure", engagement_id: "scratch-project", session_id: sessionId, sequence: 32, role: "assistant", content: posted, citations: [], metadata: { kind: "subagent_result" } },
        { ...entity, id: "child-older-failure", engagement_id: "scratch-project", session_id: sessionId, sequence: 33, role: "assistant", content: "Subagent interrupted: Earlier attempt\n\nError: Older attempt stopped with an unfinished lease.", citations: [], metadata: { kind: "subagent_result" } },
      ] });
    } else if (path.endsWith(`/chat/sessions/${sessionId}/subagents`)) {
      await route.fulfill({ json: { session_id: sessionId, subagents: [{
        ...delegated[0], id: "failed-child", name: "Check image copy", status: "failed",
        parent_session_id: sessionId, finished_at: entity.updated_at,
        result: "", error: failure, result_message_id: "child-failure",
      }] } });
    } else if (path.endsWith(`/chat/sessions/${sessionId}/pending-turn`)) {
      await route.fulfill({ json: null });
    } else if (path.endsWith(`/chat/sessions/${sessionId}/queue`)) {
      await route.fulfill({ json: { revision: 0, paused: false, items: [] } });
    } else await route.fallback();
  });
  await page.goto(`/?view=chat&session=${sessionId}`);
  const answer = page.locator(".chat-message.assistant").filter({ hasText: "I could not verify the historical bug." });
  const group = page.locator(".chat-subagent-transcript-group");
  const failureMessage = page.locator("#chat-message-child-failure");
  const olderFailure = page.locator("#chat-message-child-older-failure");
  await expect(answer).toBeVisible({ timeout: 15_000 });
  await expect(group).toHaveCount(1);
  await expect(group.locator("summary")).toContainText("2 results · 1 failed · 1 stopped");
  await expect(failureMessage).toHaveCount(0);
  await group.locator("summary").focus();
  await page.keyboard.press("Enter");
  await expect(failureMessage.getByText("Subagent failed")).toBeVisible();
  await expect(failureMessage.getByText("Last step: message_parent(complete)")).toHaveCount(0);
  expect((await failureMessage.locator(".chat-subagent-result p").textContent())?.length).toBeLessThanOrEqual(161);
  await expect(failureMessage.locator(".chat-subagent-result p")).toContainText("required native hook");
  await expect(olderFailure.getByText("Subagent interrupted: Earlier attempt")).toBeVisible();
  await expect(olderFailure.getByText("Error: Older attempt stopped with an unfinished lease.")).not.toBeVisible();
  const reveal = failureMessage.getByRole("button", { name: "Show full result" });
  await reveal.focus();
  await page.keyboard.press("Enter");
  await expect(failureMessage.getByText("Last step: message_parent(complete)")).toBeVisible();
  await failureMessage.getByRole("button", { name: "Show less" }).click();
  await olderFailure.locator(".chat-subagent-posted > summary").click();
  await expect(olderFailure.getByText("Error: Older attempt stopped with an unfinished lease.")).toBeVisible();
  const viewport = page.locator(".chat-thread .chat-scroll").first();
  await viewport.evaluate(element => {element.scrollTop = 0;});
  await expect(group).toHaveCount(0);
  await viewport.evaluate(element => {element.scrollTop = element.scrollHeight;});
  await expect(group).toHaveAttribute("open", "");
  await expect(failureMessage).toBeVisible();
  await page.goto(`/?view=chat&session=${sessionId}`);
  await expect(group.locator("summary")).toBeVisible();
  await expect(failureMessage).toHaveCount(0);
  await viewport.evaluate(element => {element.scrollTop = element.scrollHeight / 2;});
  await page.getByRole("button", {name: "Scroll to start of current turn"}).click();
  await expect(group.locator("summary")).toBeInViewport();
  await page.goto(`/?view=chat&session=${sessionId}&message=child-older-failure`);
  await expect(olderFailure).toBeVisible();
  await expect(olderFailure).toBeFocused();
  await expect(failureMessage.getByText("Last step: message_parent(complete)")).toHaveCount(0);
  const accessibility = await new AxeBuilder({ page }).include(".chat-subagent-transcript-group").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("stabilization an operator allows delegation and acts on a waiting subagent", async ({ page }) => {
  const decisions: unknown[] = [];
  let savedSession = { ...entity, id: "subagent-chat", engagement_id: "scratch-project", title: "Assess staging API auth", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} as Record<string, unknown> };
  // A ready provider, so "the composer stays usable" is a real assertion.
  await installReasoningProvider(page);
  await page.route("**/api/v1/chat/sessions/*/subagents", async route => {
    await route.fulfill({ json: { session_id: "subagent-chat", subagents: delegated } });
  });
  await page.route("**/api/v1/approvals/*/decision", async route => {
    decisions.push(route.request().postDataJSON());
    await route.fulfill({ json: { id: "approval-1", status: "approved" } });
  });
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [savedSession] });
    } else if (path.endsWith("/chat-sessions/subagent-chat") && route.request().method() === "PATCH") {
      const body = route.request().postDataJSON();
      savedSession = { ...savedSession, revision: savedSession.revision + 1, metadata: { ...savedSession.metadata, allow_subagents: body.allow_subagents, max_active_subagents: body.max_active_subagents, subagent_reasoning_effort: body.subagent_reasoning_effort } };
      await route.fulfill({ json: savedSession });
    } else if (path.endsWith("/chat/sessions/subagent-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/subagent-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=subagent-chat");

  // The capability is chosen in the assistant's own settings, beside the others.
  await page.getByRole("button", { name: "Assistant settings" }).click();
  const toggle = page.getByRole("checkbox", { name: /Subagents/ });
  await expect(toggle).toBeVisible();
  await expect(toggle).not.toBeChecked();
  await toggle.check();
  await expect(page.getByText("Subagents saved. Applies to your next message.", { exact: true })).toBeVisible();
  // Delegation is unlimited until the operator caps how many run at once.
  await expect(toggle).toHaveAccessibleName(/no limit/);
  const limit = page.getByRole("spinbutton", { name: "Running at once" });
  await expect(limit).toHaveAttribute("placeholder", "No limit");
  await limit.fill("3");
  await expect(page.getByText("Subagents saved. Applies to your next message.", { exact: true })).toBeVisible();
  await expect(toggle).toHaveAccessibleName(/up to 3 at a time/);
  const effort = page.getByRole("combobox", { name: "Subagent effort" });
  await expect(effort).toHaveValue("");
  await effort.selectOption("medium");
  await expect(effort).toHaveValue("medium");
  await page.reload();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await expect(page.getByRole("checkbox", { name: /Subagents/ })).toBeChecked();
  await expect(page.getByRole("spinbutton", { name: "Running at once" })).toHaveValue("3");
  await expect(page.getByRole("combobox", { name: "Subagent effort" })).toHaveValue("medium");
  await page.getByRole("button", { name: "Close assistant settings" }).click();

  // The parent's transcript owns the child's pending decision. Counts and
  // the path to the exact approval remain visible without opening activity.
  const request = page.getByRole("region", { name: "Subagent request needing attention" });
  await expect(request).toContainText("Review session handling code needs your approval");
  await expect(request).toContainText("1 running · 1 needs approval · 1 recovering");
  await expect(page.getByRole("status", { name: "Subagents" })).toHaveCount(0);
  await expect(page.locator(".chat-composer textarea").first()).toBeEditable();

  await request.getByRole("button", { name: "Review request" }).click();
  const pane = page.getByRole("region", { name: "Subagents" }).last();
  await expect(pane).toContainText("3 of 3 running · limit 3");
  await expect(pane).toContainText("Map documented API routes");
  await pane.getByRole("button", { name: /Map documented API routes/ }).click();
  await expect(pane).toContainText("Assigned capabilities");
  await expect(pane).toContainText("Tools: notes.write");
  await expect(pane).toContainText("MCP servers: none");
  await expect(pane).toContainText("Lifecycle hooks: child-audit");
  await expect(pane).toContainText("Knowledge: on");
  await expect(pane).toContainText("Command runtime: off");
  await expect(pane).toContainText("Skills: route-review");
  await expect(pane).toContainText("Recovering");
  await expect(pane).toContainText("Core restarted while the child effect outcome was unknown.");

  // The child waiting on a person shows exactly what it wants to run.
  await expect(pane).toContainText("Wants to run a command in the workspace");
  await expect(pane).toContainText("npm ls --all --json");
  await pane.getByRole("button", { name: "Allow once" }).click();
  await expect.poll(() => decisions.length).toBe(1);
  expect((decisions[0] as { decision?: string }).decision).toBe("approve");

  const accessibility = await new AxeBuilder({ page }).include(".chat-subagent-pane").analyze();
  expect(accessibility.violations).toEqual([]);
});

const consentProvider = {
  ...entity,
  id: "provider-cloud",
  name: "OpenRouter",
  provider_type: "openrouter",
  endpoint: "https://openrouter.ai/api/v1",
  enabled: true,
  is_local: false,
  secret_ref: "env:OPEN_ROUTER_API_KEY",
  model_allowlist: ["deepseek/deepseek-v4.1-flash"],
  capabilities: { streaming: true, tool_calling: true },
  capability_verifications: {
    "deepseek/deepseek-v4.1-flash": { model: "deepseek/deepseek-v4.1-flash", status: "verified", checked_at: "2026-09-25T10:00:00Z", contract_version: "required-tool-v1" },
  },
  privacy: { local_only: false, permits_sensitive_data: true },
  metadata: { default_model: "deepseek/deepseek-v4.1-flash" },
};

/** A cloud provider conversation with Subagents on, in a project with no command runtime. */
async function installCloudSubagentChat(page: Page, options: { credential?: Record<string, unknown> } = {}) {
  const sent: Array<Record<string, unknown>> = [];
  const session = { ...entity, id: "consent-chat", engagement_id: "scratch-project", title: "Split the review", backend: "provider", provider_profile_id: consentProvider.id, model: "deepseek/deepseek-v4.1-flash", metadata: { allow_subagents: true } };
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ json: [consentProvider] });
    } else if (path.endsWith(`/providers/${consentProvider.id}/health`)) {
      await route.fulfill({ json: { provider_id: consentProvider.id, healthy: true, models: consentProvider.model_allowlist } });
    } else if (path.endsWith("/automation/runtime")) {
      await route.fulfill({ json: { configured: false, ready: false, detail: "This project has no command runtime." } });
    } else if (path.endsWith(`/credentials/${encodeURIComponent(consentProvider.secret_ref)}/status`)) {
      await route.fulfill({ json: options.credential ?? { reference: consentProvider.secret_ref, persistence: "environment", available: true, state: "available" } });
    } else if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [session] });
    } else if (path.endsWith("/chat/sessions/consent-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/consent-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else if (path.endsWith("/chat/completions") && request.method() === "POST") {
      sent.push(request.postDataJSON());
      await route.fulfill({
        status: 200,
        headers: { "content-type": "text/event-stream" },
        body: [
          `data: ${JSON.stringify({ type: "started", provider_id: consentProvider.id, model: "deepseek/deepseek-v4.1-flash", session_id: "consent-chat", turn_id: "consent-turn" })}`,
          `data: ${JSON.stringify({ type: "delta", provider_id: consentProvider.id, model: "deepseek/deepseek-v4.1-flash", delta: "Delegated to two subagents." })}`,
          `data: ${JSON.stringify({ type: "done", provider_id: consentProvider.id, model: "deepseek/deepseek-v4.1-flash", session_id: "consent-chat", turn_id: "consent-turn", message: { id: "consent-answer", role: "assistant", content: "Delegated to two subagents." }, usage: { input_tokens: 4, output_tokens: 5, total_tokens: 9 }, finish_reason: "stop", citations: [] })}`,
          "data: [DONE]",
          "",
        ].join("\n\n"),
      });
    } else await route.fallback();
  });
  return sent;
}

reloadTest("stabilization a Subagents chat on a cloud provider asks before sharing tool results", async ({ page }, testInfo) => {
  const sent = await installCloudSubagentChat(page);
  await page.goto("/?view=chat&session=consent-chat");
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  await expect(composer).toBeEditable();
  await composer.fill("Split the review across subagents.");
  const sendButton = page.getByRole("button", { name: "Send message", exact: true });
  await sendButton.click();

  // Subagent tools send their results to the provider, so the turn asks
  // first even though the project has no command runtime.
  const dialog = page.getByRole("dialog", { name: "Share redacted tool results?" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("OpenRouter");
  if (testInfo.project.use.hasTouch) {
    for (const name of ["Cancel", "Allow this turn"]) {
      expectTouchTarget((await dialog.getByRole("button", { name, exact: true }).boundingBox())?.height, name);
    }
  }
  expect((await new AxeBuilder({ page }).include(".confirmation-dialog").analyze()).violations).toEqual([]);

  // Declining sends nothing, says why in place, and keeps the words.
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  const notice = page.locator(".chat-recovery-notice [role='alert']");
  await expect(notice).toContainText("Not sent; your message is kept. Subagents would share tool results with OpenRouter. Send again to allow sharing, or turn it off.");
  await expect(composer).toHaveValue("Split the review across subagents.");
  expect(sent).toHaveLength(0);
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);

  // Allowing sends the same turn once, with Subagents and consent.
  await sendButton.click();
  await dialog.getByRole("button", { name: "Allow this turn", exact: true }).click();
  await expect(page.locator(".chat-message.assistant").last()).toContainText("Delegated to two subagents.");
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({ allow_subagents: true, allow_cloud_tool_results: true, tools_enabled: false });
  await expect(notice).toHaveCount(0);
});

reloadTest("stabilization a chat send names an unknown provider credential state and keeps the message", async ({ page }) => {
  const sent = await installCloudSubagentChat(page, {
    credential: { reference: consentProvider.secret_ref, persistence: "environment", available: false, state: "rotating" },
  });
  await page.goto("/?view=chat&session=consent-chat");
  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  await expect(composer).toBeEditable();
  await composer.fill("Split the review across subagents.");
  await page.getByRole("button", { name: "Send message", exact: true }).click();

  const notice = page.locator(".chat-recovery-notice [role='alert']");
  await expect(notice).toContainText('Not sent; your message is kept. Nebula Core reported an unknown credential state "rotating". Check this provider in Settings, then send again.');
  // The whole explanation fits the notice; nothing is cut off with an ellipsis.
  await expect(notice.locator("strong")).not.toContainText("…");
  await expect(composer).toHaveValue("Split the review across subagents.");
  await expect(page.getByRole("dialog", { name: "Share redacted tool results?" })).toHaveCount(0);
  expect(sent).toHaveLength(0);
  expect(await page.locator("body").evaluate((body) => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
});

reloadTest("stabilization a harness chat delegates to a chosen provider model", async ({ page }) => {
  let savedSession = { ...entity, id: "harness-subagent-chat", engagement_id: "scratch-project", title: "Assess staging API auth", backend: "harness", harness_profile_id: "harness-codex-subagents", harness_session_id: "harness-subagent-session", model: "gpt-5.6", metadata: {} as Record<string, unknown> };
  const codex = {
    ...entity,
    id: "harness-codex-subagents",
    name: "Codex",
    kind: "codex_app_server",
    connection_mode: "spawn",
    transport: "stdio",
    executable: "codex",
    endpoint: null,
    auth_mode: "existing_session",
    secret_ref: null,
    default_model: "gpt-5.6",
    enabled: true,
    privacy: { local_only: true, permits_sensitive_data: true },
    native_capabilities: { workspace_access: "write", shell: true },
    capabilities: { models: ["gpt-5.6"], checked_at: entity.updated_at, authentication_state: "verified", harness_version: "0.149.0" },
  };
  const grok = { ...codex, id: "harness-grok-subagents", name: "Grok", kind: "grok_acp", default_model: "grok-code", capabilities: { ...codex.capabilities, models: ["grok-code"] } };
  const subagentProvider = {
    ...reasoningProvider,
    id: "provider-subagents",
    name: "Local subagents",
    model_allowlist: ["deepseek/deepseek-v3.2"],
    metadata: { default_model: "deepseek/deepseek-v3.2" },
    capability_verifications: {
      "deepseek/deepseek-v3.2": { model: "deepseek/deepseek-v3.2", status: "verified", checked_at: entity.updated_at, contract_version: "required-tool-v1" },
    },
  };
  const harnessChildren = delegated.map((item) => ({
    ...item,
    parent_session_id: "harness-subagent-chat",
    parent_backend: "harness",
    provider_profile_id: subagentProvider.id,
    model: "deepseek/deepseek-v3.2",
  }));
  await page.route("**/api/v1/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/providers") && request.method() === "GET") {
      await route.fulfill({ json: [subagentProvider] });
    } else if (path.endsWith("/harnesses") && request.method() === "GET") {
      await route.fulfill({ json: [codex, grok] });
    } else if (path.endsWith("/harness-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/harness-sessions/harness-subagent-session/activity")) {
      await route.fulfill({ json: {
        session_id: "harness-subagent-session",
        session_status: "idle",
        busy: false,
        live: false,
        turn_id: null,
        turn_status: null,
        turn_origin: null,
        started_at: null,
        last_activity_at: entity.updated_at,
        detail: "This harness session is ready for another turn.",
      } });
    } else if (path.endsWith("/chat-sessions") && request.method() === "GET") {
      await route.fulfill({ json: [savedSession] });
    } else if (path.endsWith("/chat-sessions/harness-subagent-chat") && request.method() === "PATCH") {
      const body = request.postDataJSON();
      savedSession = { ...savedSession, revision: savedSession.revision + 1, metadata: { ...savedSession.metadata, provider_subagent: body.allow_subagents ? { ...(body.subagent_harness_profile_id ? { harness_profile_id: body.subagent_harness_profile_id } : { provider_profile_id: body.subagent_provider_id }), model: body.subagent_model, max_active: body.max_active_subagents, reasoning_effort: body.subagent_reasoning_effort } : null } };
      await route.fulfill({ json: savedSession });
    } else if (path.endsWith("/chat/sessions/harness-subagent-chat/subagents")) {
      await route.fulfill({ json: { session_id: "harness-subagent-chat", subagents: harnessChildren } });
    } else if (path.endsWith("/chat/sessions/harness-subagent-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/harness-subagent-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.addInitScript(() => {
    const nativeFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      if (!url.endsWith("/chat/completions")) return nativeFetch(input, init);
      const sent = (globalThis as typeof globalThis & { __harnessSubagentRequests?: unknown[] }).__harnessSubagentRequests ??= [];
      sent.push(JSON.parse(String(init?.body ?? "{}")));
      const encoder = new TextEncoder();
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          const enqueue = (frame: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
          enqueue({ type: "started", harness_profile_id: "harness-codex-subagents", harness_session_id: "harness-subagent-session", harness_turn_id: "harness-subagent-turn", session_id: "harness-subagent-chat", model: "gpt-5.6" });
          enqueue({ type: "done", session_id: "harness-subagent-chat", harness_profile_id: "harness-codex-subagents", harness_session_id: "harness-subagent-session", harness_turn_id: "harness-subagent-turn", model: "gpt-5.6", message: { id: "harness-subagent-answer", role: "assistant", content: "Delegated three tracks." }, usage: { input_tokens: 4, output_tokens: 8, total_tokens: 12 }, finish_reason: "stop", citations: [] });
          controller.enqueue(encoder.encode("data: [DONE]\n\n"));
          controller.close();
        },
      }), { status: 200, headers: { "content-type": "text/event-stream" } });
    };
  });
  await page.goto("/?view=chat&session=harness-subagent-chat");

  // The harness picks a child runtime in its own settings.
  await page.getByRole("button", { name: "Assistant settings" }).click();
  const toggle = page.getByRole("checkbox", { name: /Subagents/ });
  await expect(toggle).not.toBeChecked();
  await toggle.check();
  await expect(page.getByText("Subagents saved. Applies to your next message.", { exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Subagent provider" })).toHaveValue(subagentProvider.id);
  await expect(page.getByRole("combobox", { name: "Subagent model" })).toHaveValue("deepseek/deepseek-v3.2");
  await page.getByRole("combobox", { name: "Subagent runtime" }).selectOption("harness:harness-grok-subagents");
  await expect(page.getByRole("combobox", { name: "Subagent model" })).toHaveValue("grok-code");
  await expect(page.getByRole("combobox", { name: "Subagent effort" })).toHaveCount(0);
  await expect(page.locator(".chat-harness-subagent-status")).toContainText("Harness subagents run on this machine");
  await page.reload();
  await page.getByRole("button", { name: "Assistant settings" }).click();
  await expect(page.getByRole("checkbox", { name: /Subagents/ })).toBeChecked();
  await expect(page.getByRole("combobox", { name: "Subagent runtime" })).toHaveValue("harness:harness-grok-subagents");
  await expect(page.getByRole("combobox", { name: "Subagent effort" })).toHaveCount(0);
  await page.getByRole("button", { name: "Close assistant settings" }).click();

  // The parent request opens the same authoritative pane as a provider chat.
  const request = page.getByRole("region", { name: "Subagent request needing attention" });
  await expect(request).toContainText("1 running");
  await request.getByRole("button", { name: "Review request" }).click();
  const pane = page.getByRole("region", { name: "Subagents" }).last();
  await expect(pane).toContainText("3 running · no limit · grok-code");
  await expect(pane).toContainText("project access follows the selected harness");

  const composer = page.locator(".chat-composer textarea").first();
  await composer.fill("Split the auth review.");
  await composer.press("Enter");
  await expect.poll(() => page.evaluate(() => ((globalThis as typeof globalThis & { __harnessSubagentRequests?: unknown[] }).__harnessSubagentRequests ?? []).length)).toBe(1);
  const [sent] = await page.evaluate(() => (globalThis as typeof globalThis & { __harnessSubagentRequests?: unknown[] }).__harnessSubagentRequests ?? []) as Array<Record<string, unknown>>;
  expect(sent).toMatchObject({
    backend: "harness",
    allow_subagents: true,
    subagent_harness_profile_id: grok.id,
    subagent_model: "grok-code",
  });
  // No limit was set, so none is sent.
  expect(sent).not.toHaveProperty("max_active_subagents");

  const accessibility = await new AxeBuilder({ page }).include(".chat-subagent-pane").analyze();
  expect(accessibility.violations).toEqual([]);
});

test("stabilization Project Snapshot keeps dashboard totals readable at its minimum width", async ({ page }) => {
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "results-chat", engagement_id: "scratch-project", title: "Refactor auth", backend: "provider", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/results-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/results-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=results-chat");
  await page.getByRole("button", { name: "Project Snapshot", exact: true }).click();
  const panel = page.getByRole("dialog", { name: "Project Snapshot" });
  const resize = panel.getByRole("button", { name: "Resize Project Snapshot" });
  if (await resize.count()) {
    await resize.focus();
    for (let step = 0; step < 8; step += 1) await page.keyboard.press("ArrowLeft");
    expect(Math.round((await panel.boundingBox())?.width ?? 0)).toBe(360);
  }
  const metrics = panel.getByRole("region", { name: "Project summary" });
  await expect(metrics).toContainText("Assets");
  await expect(metrics).toContainText("Findings");
  expect(await metrics.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  expect((await new AxeBuilder({ page }).include(".project-snapshot-panel").analyze()).violations).toEqual([]);
});

test("stabilization conversation details lead with working context and stop repeating settings", async ({ page }) => {
  await installReasoningProvider(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "details-chat", engagement_id: "scratch-project", title: "Assess staging API auth", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/details-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/details-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=details-chat&drawer=context");

  const drawer = page.getByRole("complementary", { name: "Session inspector" })
    .or(page.getByRole("dialog", { name: "Conversation details" }));
  await expect(drawer).toBeVisible();

  // The reason this drawer exists leads it: the composer's context gauge opens
  // here, so the context readout is the first thing under the tabs.
  await expect(drawer.getByText("Working context")).toBeVisible();
  const headings = await drawer.locator("h3").allInnerTexts();
  expect(headings[0]).toBe("Working context");

  // Three readouts that Assistant settings and the composer already carry.
  await expect(drawer.getByText("Knowledge boundary")).toHaveCount(0);
  await expect(drawer.getByText("Execution boundary")).toHaveCount(0);
  await expect(drawer.getByText("Prepared for your next message")).toHaveCount(0);
  // Nor does it carry controls the operator does not use from here.
  await expect(drawer.getByText("Workspace controls")).toHaveCount(0);
  await expect(drawer.getByText("Operator context")).toHaveCount(0);
  await expect(drawer.getByText("Recorded prior-turn context")).toHaveCount(0);
  await expect(drawer.getByText("Technical session details")).toHaveCount(0);
  expect(headings).toEqual(["Working context"]);

  // Their information did not disappear: it is where the controls are. On a
  // narrow window the drawer is a sheet over the conversation, so it closes
  // before the settings it no longer repeats can be opened.
  const sheet = page.getByRole("dialog", { name: "Conversation details" });
  if (await sheet.isVisible()) {
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
  }
  await page.getByRole("button", { name: "Assistant settings" }).click();
  const settings = page.getByRole("dialog", { name: /Assistant settings/ });
  await expect(settings.locator('[data-guide="knowledge-status"]')).toBeVisible();
  await expect(settings.getByRole("button", { name: /^Command runtime,/ })).toBeVisible();
});

test("stabilization continue as mission moves to the conversation actions menu", async ({ page }) => {
  await installReasoningProvider(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "harness-chat", engagement_id: "scratch-project", title: "Sweep the staging hosts", backend: "harness", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/harness-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/harness-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=harness-chat&drawer=context");

  const drawer = page.getByRole("complementary", { name: "Session inspector" })
    .or(page.getByRole("dialog", { name: "Conversation details" }));
  await expect(drawer).toBeVisible();
  // A one-click action does not belong in a reading panel.
  await expect(drawer.getByRole("button", { name: /Continue as mission/ })).toHaveCount(0);

  // It sits with the other actions for this conversation instead. On a narrow
  // window the drawer is a sheet, so it closes before the list can be reached.
  const sheet = page.getByRole("dialog", { name: "Conversation details" });
  if (await sheet.isVisible()) {
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
  }
  // A wide window keeps the list beside the conversation; a narrow one opens it.
  await page.getByRole("button", { name: "Show conversations" })
    .or(page.getByRole("button", { name: "Open conversations" })).click();
  // The row reveals its actions on hover.
  await page.locator(".session-list-item").filter({ hasText: "Sweep the staging hosts" }).hover();
  await page.getByRole("button", { name: "More actions for Sweep the staging hosts" }).click();
  const item = page.getByRole("menuitem", { name: /Continue as mission/ });
  await expect(item).toBeVisible();
  await expect(item).toBeEnabled();
  // It joins the keyboard order without taking the first place, which stays
  // the same in every conversation.
  await expect(page.getByRole("menuitem", { name: "Copy link" })).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await expect(item).toBeFocused();
});

// The Working context readout in Conversation details (Figma "Working context
// memory", frames W1–W3 and P1). Core's context status is mocked per state.
function workingContextStatus(state: "complete" | "degraded") {
  const reference = (sequence: number) => ({ source_kind: "chat_message", source_id: `ctx-message-${sequence}`, sequence });
  const cited = (text: string) => ({ text, sources: [reference(3)] });
  const sources = Array.from({ length: 23 }, (_, index) => reference(index + 1));
  const degraded = state === "degraded";
  return {
    owner_type: "chat_session",
    owner_id: "ctx-chat",
    status: "ready",
    context_window: 128000,
    max_output_tokens: 8000,
    target_input_tokens: 91500,
    capacity_source: "model_catalog",
    estimated_input_tokens: 71240,
    estimate_calibration: 1.12,
    quality: state,
    last_provider_request: {
      instructions: 4200, conversation: 58000, tool_schemas: 6100, tool_results: 0, other: 0,
      estimated_total: 68300, reported_input_tokens: 68912, reported_cached_input_tokens: 42036, attempt: 1,
    },
    compacted_through: 42,
    source_references: sources,
    working_notes: {
      content: [
        "## Findings",
        "- 10.20.0.14:443 accepts TLS 1.0",
        "- 10.20.0.22:8443 self-signed, expires 2026-10-02",
        "- Evidence: `/home/op/scans/tls-2026-09-26/listeners/10.20.0.22-8443-certificate-chain-with-intermediates.pem`",
        "## Todo",
        "- [x] Sweep 10.20.0.0/24",
        "- [x] TLS on .14, .22 … .29",
        "- [ ] TLS on .31:8443, .33:443",
        "- [ ] Ask whether .40 is in scope",
      ].join("\n"),
      revision: 6,
      updated_at: new Date(Date.now() - 2 * 60_000).toISOString(),
      turn_id: "ctx-turn-9",
    },
    snapshot: {
      ...entity,
      id: "ctx-snapshot",
      owner_type: "chat_session",
      owner_id: "ctx-chat",
      version: 3,
      status: "ready",
      compacted_through: 42,
      quality: state,
      dropped_items: 0,
      memory: degraded ? {
        summary: "Automatic summarisation failed; earlier messages remain searchable.",
        user_requests: [cited("Map the exposed services on 10.20.0.0/24 and check TLS on each open port.")],
        references: [cited("10.20.0.0/24"), cited("10.20.0.31:8443")],
      } : {
        summary: "Reviewing exposed services on the lab range and testing TLS on every open listener; sweep finished, TLS checks two-thirds done.",
        user_requests: [cited("Map the exposed services on 10.20.0.0/24 and check TLS on each open port."), cited("Skip hosts outside the lab VLAN.")],
        current_state: [cited("TLS checked on 12 of 17 listeners. Next: 10.20.0.31:8443, then 10.20.0.33:443.")],
        decisions: [cited("Use testssl.sh rather than sslyze for the remaining hosts.")],
        constraints: [cited("Read-only scanning; no exploitation.")],
        confirmed_facts: [cited("10.20.0.14:443 still accepts TLS 1.0.")],
        attempts: [cited("sslyze against 10.20.0.22 timed out twice; testssl.sh succeeded.")],
        corrections: [],
        references: [cited("/home/op/scans/tls-2026-09-26.json — combined TLS results")],
        open_questions: [cited("Is 10.20.0.40 in scope?")],
      },
      source_references: sources,
      provider_profile_id: "provider-a",
      model: "model-a",
      prompt_version: "nebula-context-v2",
      usage: { input_tokens: 900, output_tokens: 300, total_tokens: 1200 },
      cost_usd: 0,
    },
  };
}

async function openWorkingContext(page: Page, state: "complete" | "degraded") {
  await installReasoningProvider(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "ctx-chat", engagement_id: "scratch-project", title: "Lab TLS review", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/ctx-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/ctx-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else if (path.endsWith("/chat/sessions/ctx-chat/context")) {
      await route.fulfill({ json: workingContextStatus(state) });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=ctx-chat&drawer=context");
  const drawer = page.getByRole("complementary", { name: "Session inspector" })
    .or(page.getByRole("dialog", { name: "Conversation details" }));
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole("heading", { name: "Working context" })).toBeVisible();
  return drawer;
}

async function expectWorkingContextUsable(page: Page, drawer: Locator, phone: boolean) {
  // Disclosure rows are touch targets in the details sheet.
  if (phone) {
    for (const height of await drawer.locator(".session-memory > summary").evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().height))) {
      expectTouchTarget(height, "disclosure row height");
    }
  }
  const overflow = await drawer.evaluate(element => element.scrollWidth - element.clientWidth);
  expect(overflow).toBeLessThanOrEqual(1);
  expect(await page.locator("body").evaluate(body => body.scrollWidth - body.clientWidth)).toBeLessThanOrEqual(1);
  expect((await new AxeBuilder({ page }).include(".session-inspector").analyze()).violations).toEqual([]);
}

test("working context panel summarises the calibrated meter and saved conversation memory", async ({ page }, testInfo) => {
  const drawer = await openWorkingContext(page, "complete");
  const phone = (page.viewportSize()?.width ?? 1440) <= 760;

  // W1: one status line, the bar, and collapsed disclosures that say what they hold.
  const status = drawer.locator(".session-context-summary");
  await expect(status.locator("strong")).toHaveText(/^ready$/i);
  await expect(status.getByText("71,240 of 91,500 target input tokens · calibrated from provider usage · exact model catalog")).toBeVisible();
  await expect(drawer.getByLabel("78 percent of target input used")).toBeVisible();
  await expect(drawer.getByText("Compacted through message 42. The original messages are unchanged and searchable.")).toBeVisible();
  await expect(drawer.getByText("The meter estimates the next request: conversation, instructions and tool definitions, corrected by the input tokens the provider reported last time.")).toBeVisible();
  await expect(drawer.getByText(/excludes tools/)).toHaveCount(0);
  const memory = drawer.locator("details", { has: page.locator("summary", { hasText: "Inspect saved memory" }) });
  const notes = drawer.locator("details", { has: page.locator("summary", { hasText: "Agent notes" }) });
  const lastRequest = drawer.locator("details", { has: page.locator("summary", { hasText: "Last provider request" }) });
  await expect(memory.locator("summary")).toHaveText("Inspect saved memory · 9 sections, 23 sources");
  await expect(notes.locator("summary")).toHaveText("Agent notes · updated 2 min ago");
  await expect(lastRequest.locator("summary")).toHaveText("Last provider request · 68,912 reported · 61% cached");
  for (const disclosure of [memory, notes, lastRequest]) await expect(disclosure).not.toHaveAttribute("open", "");
  await expectWorkingContextUsable(page, drawer, phone);

  // A keyboard opens the saved memory from its visibly focused row.
  if (!testInfo.project.name.includes("webkit")) {
    await memory.locator("summary").focus();
    const focusStyle = await memory.locator("summary").evaluate(element => {
      const style = getComputedStyle(element);
      return { style: style.outlineStyle, width: Number.parseFloat(style.outlineWidth) };
    });
    expect(focusStyle.style).toBe("solid");
    expect(focusStyle.width).toBeGreaterThanOrEqual(2);
    await page.keyboard.press("Enter");
  } else await memory.locator("summary").click();
  await expect(memory).toHaveAttribute("open", "");

  // W2: the v2 sections in the compactor's order; empty ones stay hidden.
  await expect(memory.locator("section > strong")).toHaveText([
    "Summary", "Operator requests", "Current state and next steps", "Decisions", "Constraints",
    "Confirmed facts", "Attempts", "References", "Open questions",
  ]);
  await expect(memory.getByText("Corrections")).toHaveCount(0);
  await expect(memory.getByText("TLS checked on 12 of 17 listeners. Next: 10.20.0.31:8443, then 10.20.0.33:443.")).toBeVisible();
  await expect(memory.getByText("23 source references · private reasoning is not stored")).toBeVisible();
  await expect(notes).not.toHaveAttribute("open", "");
  await expectWorkingContextUsable(page, drawer, phone);
});

test("working context panel explains a partial summary and shows the assistant's notes read-only", async ({ page }) => {
  const drawer = await openWorkingContext(page, "degraded");
  const phone = (page.viewportSize()?.width ?? 1440) <= 760;

  // W3: the text says the summary is partial; the orange dot only repeats it.
  const status = drawer.locator(".session-context-summary");
  await expect(status.locator("strong")).toHaveText(/^ready · partial summary$/i);
  await expect(status.locator(".status-dot")).toHaveClass(/\bpartial\b/);
  await expect(status.getByText("The automatic summary failed, so Nebula kept every operator request and exact identifier from the older messages. The assistant can still search the originals. The summary is rebuilt at the next compaction.")).toBeVisible();
  await expect(drawer.getByLabel("78 percent of target input used")).toBeVisible();
  const memory = drawer.locator("details", { has: page.locator("summary", { hasText: "Inspect saved memory" }) });
  await expect(memory.locator("summary")).toHaveText("Inspect saved memory · requests and identifiers only");

  // Agent notes: collapsed until asked for, Markdown like the transcript, and not editable here.
  const notes = drawer.locator("details", { has: page.locator("summary", { hasText: "Agent notes" }) });
  await expect(notes).not.toHaveAttribute("open", "");
  await notes.locator("summary").click();
  await expect(notes).toHaveAttribute("open", "");
  await expect(notes.getByRole("heading", { name: "Findings" })).toBeVisible();
  await expect(notes.getByRole("heading", { name: "Todo" })).toBeVisible();
  await expect(notes.getByRole("checkbox")).toHaveCount(4);
  for (const checkbox of await notes.getByRole("checkbox").all()) await expect(checkbox).toBeDisabled();
  await expect(notes.getByRole("textbox")).toHaveCount(0);
  await expect(notes.getByText("Kept by the assistant for this conversation · revision 6 · read-only here")).toBeVisible();
  await expect(memory).not.toHaveAttribute("open", "");
  await expectWorkingContextUsable(page, drawer, phone);
});

test("stabilization Project Snapshot floats over chat and minimizes", async ({ page }, testInfo) => {
  await installReasoningProvider(page);
  await installPublishedResults(page);
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "results-chat", engagement_id: "scratch-project", title: "Refactor auth", backend: "provider", provider_profile_id: "provider-a", model: "model-a", metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/results-chat/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/results-chat/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await page.goto("/?view=chat&session=results-chat");
  const phone = (page.viewportSize()?.width ?? 1440) <= 760;

  const opener = page.getByRole("button", { name: "Project Snapshot", exact: true });
  await opener.click();
  const view = page.getByRole("dialog", { name: "Project Snapshot" });
  await expect(view).toBeVisible();
  await expect(view).toBeFocused();
  await expect(opener).toHaveAttribute("aria-expanded", "true");
  await expect(view.getByRole("region", { name: "Project summary" })).toBeVisible();
  await expect(view.getByRole("link", { name: "Open dashboard" })).toHaveAttribute("href", "/projects/scratch-project");
  await expect(view).not.toContainText("Following newest");

  const composer = page.getByRole("textbox", { name: "Message the analyst assistant" });
  await composer.fill("Keep going on the handler");
  await expect(composer).toHaveValue("Keep going on the handler");
  expect((await new AxeBuilder({ page }).include(".project-snapshot-panel").analyze()).violations).toEqual([]);

  if (phone) {
    await expect(view).toHaveClass(/sheet/);
    await view.getByRole("button", { name: "Minimize Project Snapshot" }).click();
    await expect(page.getByRole("button", { name: /^Show Project Snapshot/ })).toBeFocused();
    await page.getByRole("button", { name: /^Show Project Snapshot/ }).click();
    await expect(view).toBeVisible();
    await view.getByRole("button", { name: "Close Project Snapshot" }).click();
    await expect(view).toBeHidden();
    await expect(opener).toBeFocused();
    return;
  }
  testInfo.annotations.push({ type: "layout", description: "floating" });
  const before = await view.boundingBox();
  await view.getByRole("button", { name: "Move Project Snapshot" }).focus();
  await page.keyboard.press("ArrowLeft");
  await page.keyboard.press("ArrowLeft");
  const moved = await view.boundingBox();
  expect(Math.round((before?.x ?? 0) - (moved?.x ?? 0))).toBe(48);

  await page.keyboard.press("Escape");
  await expect(view).toBeHidden();
  const show = page.getByRole("button", { name: /^Show Project Snapshot/ });
  await expect(show).toBeFocused();
  await show.click();
  await expect(view).toBeVisible();
  expect(Math.round((await view.boundingBox())?.x ?? 0)).toBe(Math.round(moved?.x ?? 0));
  await view.getByRole("button", { name: "Minimize Project Snapshot" }).click();
  await openSessionDetails(page);
  await expect(page.getByRole("navigation", { name: "Conversation detail views" }).getByRole("button")).toHaveText(["Context", "Results", "Subagents"]);
  await page.getByRole("button", { name: "Close details" }).click();
  await show.click();
  await view.getByRole("button", { name: "Close Project Snapshot" }).click();
  await expect(view).toBeHidden();
  await expect(opener).toBeFocused();
});

reloadTest("stabilization focus mode keeps an empty chat beside its code editor", async ({ page }, testInfo) => {
  await setInitialZeroDark(page);
  await openWorkspace(page, "/?view=chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const emptyChat = page.locator(".session-workspace > .chat-empty-state");
  await expect(emptyChat.getByRole("button", { name: "Start new chat" })).toBeVisible();

  if (!mobile) {
    await page.getByRole("button", { name: "Chat tools" }).click();
    await page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: /Code editor/ }).click();
    await expect(page.getByRole("region", { name: "Code 1 beside chat" })).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.getAll("panel").some(value => value.startsWith("code:1:"))).toBe(true);
    await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBeNull();
  }

  const enterFocus = page.getByRole("button", { name: "Enter focus mode" });
  if (mobile) {
    await page.getByRole("button", { name: "More workbench views" }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("button", { name: "Focus mode" }).click();
  } else await enterFocus.click();
  await expect(page.locator(".sessions-page.chat-focus")).toBeVisible();
  await expect(page.getByRole("button", { name: "Exit focus mode" })).toBeVisible();
  await expect(page.locator(".app-shell > .side-nav, .app-shell > .mobile-companion-nav")).toBeHidden();

  if (!mobile) {
    const placement = await page.locator(".session-workspace.side-chat-open").evaluate((workspace) => {
      const bounds = workspace.getBoundingClientRect();
      const chat = workspace.querySelector<HTMLElement>(":scope > .chat-empty-state")!.getBoundingClientRect();
      const code = workspace.querySelector<HTMLElement>(":scope > #side-tool-panel")!.getBoundingClientRect();
      return {
        display: getComputedStyle(workspace).display,
        chatWidth: chat.width,
        chatRight: chat.right,
        chatBottomGap: bounds.bottom - chat.bottom,
        codeLeft: code.left,
        codeRightGap: bounds.right - code.right,
        codeTopGap: code.top - bounds.top,
        codeHeightGap: bounds.height - code.height,
      };
    });
    expect(placement.display).toBe("grid");
    expect(placement.chatWidth).toBeGreaterThan(300);
    expect(placement.codeLeft - placement.chatRight).toBeGreaterThanOrEqual(8);
    expect(Math.abs(placement.chatBottomGap)).toBeLessThanOrEqual(2);
    expect(Math.abs(placement.codeRightGap)).toBeLessThanOrEqual(2);
    expect(Math.abs(placement.codeTopGap)).toBeLessThanOrEqual(2);
    expect(Math.abs(placement.codeHeightGap)).toBeLessThanOrEqual(2);
    await page.screenshot({ path: testInfo.outputPath("chat-code-focus.png") });
  } else {
    await expect(page.locator(".chat-companion-panel")).toHaveCount(0);
    const emptyBounds = await emptyChat.boundingBox();
    expect(emptyBounds!.x).toBeGreaterThanOrEqual(0);
    expect(emptyBounds!.x + emptyBounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
    expect(emptyBounds!.y + emptyBounds!.height).toBeLessThanOrEqual(page.viewportSize()!.height + 1);
  }

  await page.getByRole("button", { name: "Exit focus mode" }).click();
  await expect(page.locator(".sessions-page.chat-focus")).toHaveCount(0);
  await expect(emptyChat.getByRole("button", { name: "Start new chat" })).toBeVisible();
  if (!mobile) {
    const selectedPanel = new URL(page.url()).searchParams.get("panelTab");
    await page.reload();
    const code = page.getByRole("region", { name: "Code 1 beside chat" });
    await expect(code).toBeVisible();
    await expect.poll(() => new URL(page.url()).searchParams.get("panelTab")).toBe(selectedPanel);
    await expect(emptyChat.getByRole("button", { name: "Start new chat" })).toBeVisible();
    const codeBounds = await code.boundingBox();
    const chatBounds = await emptyChat.boundingBox();
    expect(codeBounds!.x - (chatBounds!.x + chatBounds!.width)).toBeGreaterThanOrEqual(8);
    await expect.poll(() => new URL(page.url()).searchParams.getAll("panel").some(value => value.startsWith("code:1:"))).toBe(true);
    await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBeNull();
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
});

test("chat companions reveal Code, Browser, and Notes from the conversation", async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat-sessions")) {
      await route.fulfill({ json: [{ ...entity, id: "companion-chat", engagement_id: "scratch-project", title: "Companion chat", backend: "provider", metadata: {} }, { ...entity, id: "companion-chat-2", engagement_id: "scratch-project", title: "Second chat", backend: "provider", metadata: {} }, ] });
    } else if (path.endsWith("/chat/sessions/companion-chat/messages")) {
      await route.fulfill({ json: [{ ...entity, id: "companion-parent-message", engagement_id: "scratch-project", session_id: "companion-chat", sequence: 1, role: "assistant", content: "Parent context", citations: [], metadata: {} }] });
    } else if (path.endsWith("/chat/sessions/companion-chat-2/messages")) {
      await route.fulfill({ json: [] });
    } else if (path.endsWith("/chat/sessions/companion-chat/pending-turn") || path.endsWith("/chat/sessions/companion-chat-2/pending-turn")) {
      await route.fulfill({ json: null });
    } else await route.fallback();
  });
  await openWorkspace(page, "/?view=chat&session=companion-chat", "Workbench");
  const mobile = (page.viewportSize()?.width ?? 1440) <= 760;
  const enterFocus = page.getByRole("button", { name: "Enter focus mode" });
  await expect(enterFocus).toBeVisible();
  await enterFocus.click();
  const exitFocus = page.getByRole("button", { name: "Exit focus mode" });
  await expect(exitFocus).toBeVisible();
  await expect(exitFocus.locator("svg")).toBeVisible();
  await exitFocus.click();
  await expect(enterFocus).toBeVisible();
  const chooseTool = async (name: string) => {
    if (mobile) {
      await page.getByRole("button", { name: "Conversation actions" }).click();
      await page.getByRole("menuitem", { name: new RegExp(`^${name}\\b`) }).click();
    } else {
      await page.getByRole("button", { name: "Chat tools" }).click();
      await page.getByRole("group", { name: "Chat tools" }).getByRole("button", { name: new RegExp(`^${name}\\b`) }).click();
    }
  };
  if (mobile) {
    for (const [menu, label] of [["Code editor", "Code 1"], ["Notes", "Notes 1"]]) {
      await chooseTool(menu);
      const panel = page.getByRole("region", { name: `${label} beside chat` });
      await expect(panel).toBeVisible();
      await expect(page).toHaveURL(/view=chat/);
      await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe("companion-chat");
      const bounds = (await panel.boundingBox())!;
      expect(bounds.x).toBeGreaterThanOrEqual(0);
      expect(bounds.x + bounds.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
      await panel.getByRole("button", { name: `Close ${label} tab` }).click();
      await expect(page.getByText("Parent context", { exact: true })).toBeVisible();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    return;
  }

  await chooseTool("Terminal");
  const terminal = page.getByRole("region", { name: "Terminal 1 beside chat" });
  await expect(terminal).toBeVisible();
  await terminal.getByRole("button", { name: "Expand Terminal 1 to full screen" }).click();
  const fullTerminal = page.getByRole("dialog", { name: "Terminal 1 full screen" });
  await expect(fullTerminal).toBeVisible();
  await fullTerminal.getByRole("button", { name: "Restore Terminal 1 to split view" }).click();
  await terminal.getByRole("button", { name: "Close Terminal 1 tab" }).click();
  await expect(terminal).toHaveCount(0);

  await chooseTool("Code editor");
  const code = page.getByRole("region", { name: "Code 1 beside chat" });
  await expect(code).toBeVisible();
  await expect.poll(() => new URL(page.url()).searchParams.getAll("panel").some(value => value.startsWith("code:1:"))).toBe(true);
  await expect.poll(async () => {
    const workspace = await page.locator(".session-workspace").boundingBox();
    const panel = await code.boundingBox();
    return workspace && panel ? Math.abs(panel.width - (workspace.width - 12) / 2) : 1_000;
  }).toBeLessThan(24);
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  await code.getByRole("button", { name: "Expand Code 1 to full screen" }).click();
  const fullCode = page.getByRole("dialog", { name: "Code 1 full screen" });
  await expect(fullCode).toBeVisible();
  await expect(page.locator(".chat-studio")).toHaveJSProperty("inert", true);
  await page.keyboard.press("Escape");
  await expect(code).toBeVisible();
  await expect(page.locator(".chat-studio")).toHaveJSProperty("inert", false);
  await expect(page.locator(".session-workspace > .conversation-toolbar")).toBeVisible();
  if ((page.viewportSize()?.width ?? 1440) > 1250) {
    const before = (await code.boundingBox())!.width;
    await page.getByRole("separator", { name: "Resize side chat" }).focus();
    await page.keyboard.press("ArrowLeft");
    await expect.poll(async () => (await code.boundingBox())!.width).toBeGreaterThan(before);
  }

  await chooseTool("Browser");
  const browser = page.getByRole("region", { name: "Browser 1 beside chat" });
  await expect(browser).toBeVisible();
  await chooseTool("Notes");
  const notes = page.getByRole("region", { name: "Notes 1 beside chat" });
  await expect(notes).toBeVisible();
  await expect(browser).toHaveCount(0);
  await notes.getByRole("button", { name: "Create note" }).click();
  await notes.getByRole("textbox", { name: "Note title" }).fill("Unsaved companion draft");
  await notes.getByRole("tab", { name: "Code 1", exact: true }).click();
  await expect(code).toBeVisible();
  await code.getByRole("tab", { name: "Notes 1", exact: true }).click();
  await expect(notes.getByRole("textbox", { name: "Note title" })).toHaveValue("Unsaved companion draft");
  const originalPanelUrl = page.url();
  const showConversations = page.getByRole("button", { name: "Show conversations" });
  if (await showConversations.isVisible()) await showConversations.click();
  await page.locator('.session-select[data-session-id="companion-chat-2"]').click();
  await expect(notes).toHaveCount(0);
  await chooseTool("Notes");
  await expect(page.getByRole("region", { name: "Notes 1 beside chat" }).getByRole("textbox", { name: "Note title" })).toHaveCount(0);
  // Conversation selection replaces its route; tool actions add their own
  // entries. Return to the parent, then select the same numbered Notes tab.
  const historyLength = await page.evaluate(() => window.history.length);
  for (let step = 0; step < historyLength && new URL(page.url()).searchParams.get("session") !== "companion-chat"; step += 1) {
    await page.goBack();
  }
  await expect.poll(() => new URL(page.url()).searchParams.get("session")).toBe("companion-chat");
  await page.getByRole("tab", { name: "Notes 1", exact: true }).click();
  await expect(page).toHaveURL(originalPanelUrl);
  await expect(notes.getByRole("textbox", { name: "Note title" })).toHaveValue("Unsaved companion draft");
  await notes.getByRole("button", { name: "Expand Notes 1 to full screen" }).click();
  const fullNotes = page.getByRole("dialog", { name: "Notes 1 full screen" });
  await expect(fullNotes).toBeVisible();
  const bounds = (await fullNotes.boundingBox())!;
  expect(bounds.width).toBeGreaterThanOrEqual(page.viewportSize()!.width - 2);
  await page.keyboard.press("Escape");
  await expect(notes).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message the analyst assistant" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

reloadTest("notebook Workbench tab and chat companion keep the same Python file", async ({page}) => {
  const notebook = {path: "quick.ipynb", revision: "r1", cell_revisions: {cell1: "h1"}, document: {nbformat: 4, nbformat_minor: 5, metadata: {}, cells: [{id: "cell1", cell_type: "code", source: "print(1)", execution_count: null, outputs: []}]}};
  await page.route("**/api/v1/**", async route => {
    const url = new URL(route.request().url());
    const pathname = url.pathname;
    if (pathname.endsWith("/notebooks/status")) return route.fulfill({json: {project_id: "scratch-project", execution_mode: "host", host_access_acknowledged: true, consent_required: false, runtime_ready: true, mcp_profile_id: "nebula-notebook-scratch-project", mcp_enabled: true}});
    if (pathname.endsWith("/notebooks") && route.request().method() === "GET") return route.fulfill({json: [{path: "quick.ipynb", size: 123, modified_at: entity.updated_at}]});
    if (pathname.endsWith("/notebooks/file")) return route.fulfill({json: notebook});
    if (pathname.endsWith("/notebooks/runs") && route.request().method() === "GET") return route.fulfill({json: []});
    if (pathname.endsWith("/chat-sessions") && route.request().method() === "GET") return route.fulfill({json: [{...entity, id: "notebook-chat", engagement_id: "scratch-project", title: "Notebook chat", backend: "provider", notebook_path: "quick.ipynb", metadata: {}}]});
    if (pathname.endsWith("/chat/sessions/notebook-chat/messages")) return route.fulfill({json: []});
    if (pathname.endsWith("/chat/sessions/notebook-chat/pending-turn")) return route.fulfill({json: null});
    return route.fallback();
  });
  await openWorkspace(page, "/?view=notebook&notebook=quick.ipynb&session=notebook-chat", "Workbench");
  const panel = page.getByRole("region", {name: "Project notebook"});
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveValue("quick.ipynb");
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveCSS("appearance", "none");
  for (const control of [panel.getByRole("combobox", {name: "Notebook"}), panel.getByRole("textbox", {name: "New notebook name"})]) {
    await expect(control).toHaveCSS("border-top-style", "solid");
    const height = (await control.boundingBox())!.height;
    if (test.info().project.use.hasTouch) expectTouchTarget(height);
    else expect(height).toBeGreaterThanOrEqual(36);
  }
  await expect(panel.getByText("Host Python")).toBeVisible();
  await expect(panel.getByRole("button", {name: "Run cell"})).toBeVisible();
  await page.reload();
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveValue("quick.ipynb");
  if ((page.viewportSize()?.width ?? 1440) <= 760) {
    await page.getByRole("navigation", {name: "Mobile operator navigation"}).getByRole("button", {name: "Chat"}).click();
    await page.getByRole("button", {name: "Conversation actions"}).click();
    await page.getByRole("menuitem", {name: /Notebook/}).click();
    const sheet = page.getByRole("region", {name: "Notebook 1 beside chat"});
    await expect(sheet).toBeVisible();
    const bounds = await sheet.boundingBox();
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
  } else {
    await page.getByRole("tab", {name: "Analyst chat"}).click();
    await page.getByRole("button", {name: "Chat tools"}).click();
    await page.getByRole("group", {name: "Chat tools"}).getByRole("button", {name: /Notebook/}).click();
    await expect(page.getByRole("region", {name: "Notebook 1 beside chat"}).getByRole("combobox", {name: "Notebook"})).toHaveValue("quick.ipynb");
  }
});

reloadTest("notebook Workbench tab and chat companion keep the same Python file: file index connects from a host file and survives reload", async ({page}) => {
  let indexPath: string | null = null;
  await page.route("**/api/v1/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    const method = route.request().method();
    if (pathname.endsWith("/notebooks/status")) return route.fulfill({json: {project_id: "scratch-project", execution_mode: "host", host_access_acknowledged: true, consent_required: false, runtime_ready: true, mcp_profile_id: "notebook", mcp_enabled: true}});
    if (pathname.endsWith("/workspace-folders")) return route.fulfill({json: {path: "/indexes", parent: "/", directories: [], files: [{name: "inventory.db", path: "/indexes/inventory.db"}], truncated: false}});
    if (pathname.endsWith("/notebooks/file-index")) {
      if (method === "PUT") indexPath = route.request().postDataJSON().path;
      if (method === "DELETE") indexPath = null;
      return route.fulfill({json: {path: indexPath, state: indexPath ? "connected" : "none", detail: null}});
    }
    if (pathname.endsWith("/notebooks") && method === "GET") return route.fulfill({json: indexPath ? [{path: "indexed.ipynb", size: 12, modified_at: entity.updated_at}] : []});
    if (pathname.endsWith("/notebooks/file")) return route.fulfill({json: {path: "indexed.ipynb", revision: "r1", cell_revisions: {}, document: {nbformat: 4, nbformat_minor: 5, metadata: {}, cells: []}}});
    if (pathname.endsWith("/notebooks/runs") && method === "GET") return route.fulfill({json: []});
    return route.fallback();
  });
  await openWorkspace(page, "/?view=notebook", "Workbench");
  const panel = page.getByRole("region", {name: "Project notebook"});
  await panel.locator("summary", {hasText: "File index"}).click();
  await panel.getByRole("button", {name: "Browse index files"}).click();
  await page.getByRole("button", {name: "inventory.db"}).click();
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveValue("indexed.ipynb");
  await expect(panel.getByText("File index connected")).toBeVisible();
  await page.reload();
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveValue("indexed.ipynb");
  await panel.locator("summary", {hasText: "File index"}).click();
  await expect(panel.getByText("File index connected")).toBeVisible();
  await panel.getByRole("button", {name: "Remove index"}).click();
  await expect(panel.getByText("File index connected")).toHaveCount(0);
  await expect(panel.getByRole("combobox", {name: "Notebook"})).toHaveValue("indexed.ipynb");
});

reloadTest("assistant popup keeps Butler reply tables readable and contained after reload", async ({page}) => {
  await installTruthfulCore(page);
  const sessionId = "butler-table";
  const answer = [
    "Three assistants are active in this sample project.",
    "",
    "| Goal | What its assistants are checking |",
    "| --- | --- |",
    "| Sample Project | One is checking the next task and its owner. |",
    "| Documentation | One is checking the draft for open questions. |",
    "| Support | One is checking the request queue for updates. |",
    "",
    "| Goal | Long result | Owner | Revision |",
    "| --- | --- | --- | --- |",
    "| Sample Project | Checking the next task | Sample assistant | https://example.test/evidence/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa |",
  ].join("\n");
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat/control-assistant/session")) return route.fulfill({json: {
      ...entity, id: sessionId, engagement_id: "scratch-project", title: "Butler",
      backend: "harness", harness_profile_id: "local", model: "model", metadata: {control_assistant: true},
    }});
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) return route.fulfill({json: [{
      ...entity, id: "butler-table-answer", engagement_id: "scratch-project", session_id: sessionId,
      sequence: 1, role: "assistant", content: answer, citations: [], metadata: {},
    }]});
    return route.fallback();
  });

  await openWorkspace(page, "/settings", "Settings");
  await page.getByRole("button", {name: "Open Butler"}).click();
  const butler = page.getByRole("dialog", {name: "Butler"});
  const tables = butler.getByRole("region", {name: "Butler response table"});
  await expect(tables).toHaveCount(2);
  await expect(tables.first().getByRole("cell", {name: "Sample Project"})).toBeVisible();
  const verifyLayout = async () => {
    const goal = tables.first().getByRole("cell", {name: "Sample Project"});
    const width = await goal.evaluate(cell => cell.getBoundingClientRect().width);
    expect(width).toBeGreaterThanOrEqual(80);
    const overflow = await tables.last().evaluate(element => ({
      scroll: element.scrollWidth, client: element.clientWidth,
      right: element.getBoundingClientRect().right,
    }));
    expect(overflow.scroll).toBeGreaterThan(overflow.client);
    expect(overflow.right).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  };
  await verifyLayout();
  await tables.last().focus();
  await expect(tables.last()).toBeFocused();
  await tables.last().evaluate(element => { element.scrollLeft = element.scrollWidth; });
  expect(await tables.last().evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
  await page.reload();
  await page.getByRole("button", {name: "Open Butler"}).click();
  await expect(tables).toHaveCount(2);
  await verifyLayout();
});

reloadTest("assistant popup Butler long history keeps the composer and jump to latest usable", async ({page}) => {
  await installTruthfulCore(page);
  const sessionId = "butler-long-history";
  const history = Array.from({length: 80}, (_, index) => ({
    ...entity, id: `butler-message-${index}`, engagement_id: "scratch-project", session_id: sessionId,
    sequence: index + 1, role: index % 2 ? "assistant" : "user",
    content: `Saved response ${index}. ${"A detailed project update. ".repeat(5)}`,
    citations: [], metadata: {},
  }));
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/chat/control-assistant/session")) return route.fulfill({json: {
      ...entity, id: sessionId, engagement_id: "scratch-project", title: "Butler",
      backend: "harness", harness_profile_id: "local", model: "model", metadata: {control_assistant: true},
    }});
    if (path.endsWith(`/chat/sessions/${sessionId}/messages`)) return route.fulfill({json: history});
    return route.fallback();
  });

  await openWorkspace(page, "/settings", "Settings");
  await page.getByRole("button", {name: "Open Butler"}).click();
  const butler = page.getByRole("dialog", {name: "Butler"});
  const transcript = butler.getByRole("log", {name: "Butler conversation"});
  await expect(transcript.getByText(/Saved response 79/)).toBeVisible();
  await transcript.focus();
  await expect(transcript).toBeFocused();
  const composer = butler.getByRole("textbox", {name: "Ask Butler a question"});
  await composer.fill("A new question after a long conversation");
  await expect(composer).toHaveValue("A new question after a long conversation");
  const mobile = await page.evaluate(() => matchMedia("(max-width: 760px), (max-height: 500px) and (pointer: coarse)").matches);
  const surface = mobile ? transcript.locator("../..") : transcript;
  expect(await surface.evaluate(element => element.scrollHeight - element.clientHeight)).toBeGreaterThan(24);
  await surface.evaluate(element => { element.scrollTop = 0; element.dispatchEvent(new Event("scroll", {bubbles: true})); });
  const jump = butler.getByRole("button", {name: "Scroll to latest message"});
  await expect(jump).toBeVisible();
  expectTouchTarget((await jump.boundingBox())?.width, "Butler jump width");
  expectTouchTarget((await jump.boundingBox())?.height, "Butler jump height");
  await jump.focus();
  await expect(jump).toBeFocused();
  await jump.press("Enter");
  await expect.poll(async () => surface.evaluate((element, isMobile) => {
    if (!isMobile) return element.scrollHeight - element.scrollTop - element.clientHeight;
    const latest = element.querySelector('[role="log"] > :last-child');
    return latest ? latest.getBoundingClientRect().bottom - element.getBoundingClientRect().bottom : Infinity;
  }, mobile)).toBeLessThanOrEqual(24);
  await expect(jump).toHaveCount(0);
  const accessibility = await new AxeBuilder({page}).include("#nebula-assistant-panel").analyze();
  expect(accessibility.violations).toEqual([]);
});

reloadTest("iPhone assistant shell stays in desktop Butler mode and registers this phone for Butler notifications", async ({page}, testInfo) => {
  reloadTest.slow(); // One long journey: Butler mode layout, Butler-only routing, notifications.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "userAgent", {configurable: true, get: () => "Mozilla/5.0 (iPhone) AppleWebKit/605.1.15 NebulaShell/1.0"});
  });
  await page.addInitScript(() => {
    (window as unknown as {__nebulaShellPush: unknown}).__nebulaShellPush = {token: "ab".repeat(32), environment: "development", authorization: "authorized", bundleId: "com.berylliumsec.nebula.ios"};
  });
  await installTruthfulCore(page);
  const pushRegistrations: unknown[] = [];
  let pushConfigured = false;
  let pushEnabled = true;
  let testQueued = false;
  let lastSentAt: string | null = null;
  const pushDevice = () => ({id: "push-phone", label: "Operator iPhone", environment: "development", topic: "com.berylliumsec.nebula.ios", enabled: pushEnabled, this_device: true, created_at: "2026-11-27T10:00:00Z", last_sent_at: lastSentAt, last_error: null, test_pending: false, unregistered: false, revision: 1});
  const pushStatus = () => ({configured: pushConfigured, enabled: true, missing: pushConfigured ? [] : ["APNs key", "key ID", "team ID"], key_saved: pushConfigured, key_id: pushConfigured ? "ABC123DEFG" : null, team_id: pushConfigured ? "TEAM123456" : null, topic: "com.berylliumsec.nebula.ios", last_error: null, devices: pushRegistrations.length ? [pushDevice()] : [], revision: 1});
  await page.route(/\/api\/v1\/notifications\/push(?:\?|$)/, route => {
    if (testQueued) { testQueued = false; lastSentAt = new Date().toISOString(); }
    return route.fulfill({json: pushStatus()});
  });
  await page.route(/\/api\/v1\/notifications\/push\/devices$/, route => { pushRegistrations.push(route.request().postDataJSON()); return route.fulfill({json: pushDevice()}); });
  await page.route(/\/api\/v1\/notifications\/push\/devices\/push-phone\/test$/, route => { testQueued = true; return route.fulfill({status: 202, json: {...pushDevice(), test_pending: true}}); });
  await page.route(/\/api\/v1\/notifications\/push\/devices\/push-phone$/, route => { pushEnabled = (route.request().postDataJSON() as {enabled: boolean}).enabled; return route.fulfill({json: pushDevice()}); });
  const butlerAnswer = [
    "| Goal | ID | Status |\n| --- | --- | --- |\n| Example Security Research Project | 89851bf1-1f41-40e1-8a9d-437f131ab601 | Paused |",
    "| Goal | Owner | Status | Evidence |\n| --- | --- | --- | --- |\n| Research | Sample assistant | Paused | https://example.test/evidence/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa |",
    ...Array.from({length: 20}, (_, index) => `Saved research update ${index + 1}. The operator can continue reading the full conversation.`),
  ].join("\n\n");
  await page.route(/\/api\/v1\/chat\/control-assistant\/session(?:\?|$)/, route => route.fulfill({json: {
    ...entity, id: "iphone-butler", engagement_id: "scratch-project", title: "Butler",
    backend: "harness", harness_profile_id: "local", model: "model", metadata: {control_assistant: true},
  }}));
  await page.route(/\/api\/v1\/chat\/sessions\/iphone-butler\/messages(?:\?|$)/, route => route.fulfill({json: [{
    ...entity, id: "iphone-butler-answer", engagement_id: "scratch-project", session_id: "iphone-butler",
    sequence: 1, role: "assistant", content: butlerAnswer, citations: [], metadata: {},
  }]}));
  await page.route("**/api/v1/chat/attention", async route => {
    await route.fulfill({json: [{
      kind: "approval", action_id: "pending-approval", engagement_id: "scratch-project",
      engagement_name: "Scratch Project", session_id: "chat-pending", session_title: "Review request",
      requested_at: "2026-07-14T12:00:00Z",
    }]});
  });
  await page.route(/\/api\/v1\/chat-sessions\?engagement_id=scratch-project&/, route => route.fulfill({json: [
    {...entity, id: "chat-pending", engagement_id: "scratch-project", title: "Review request", backend: "provider", metadata: {}},
    {...entity, id: "chat-running", engagement_id: "scratch-project", title: "Recon sweep", backend: "provider", metadata: {}},
    {...entity, id: "iphone-butler", engagement_id: "scratch-project", title: "Butler", backend: "harness", metadata: {control_assistant: true}},
  ]}));
  await page.route(/\/api\/v1\/chat\/session-activity\?engagement_id=scratch-project$/, route => route.fulfill({json: [{session_id: "chat-running", state: "working", turn_id: "turn-1"}]}));
  const boardItem = {
    session_id: "chat-pending", title: "Review request", project: {id: "scratch-project", name: "Scratch Project"},
    section: "active", state: "waiting", backend: "provider", is_subagent: false, updated_at: "2026-07-14T12:00:00Z",
    attention: {kind: "approval", action_id: "pending-approval", summary: "Approve the review request", requested_at: "2026-07-14T12:00:00Z"},
    goal: {objective: "Review the request", status: "running", current_step: 1, plan_length: 3},
  };
  await page.route(/\/api\/v1\/butler\/board(?:\?|$)/, route => route.fulfill({json: {
    counts: {active: 1, idle: 0, completed: 0}, states: {waiting: 1, working: 0, failed: 0},
    projects: [{id: "scratch-project", name: "Scratch Project", counts: {active: 1, idle: 0, completed: 0}}],
    items: [boardItem], truncated: false, stages: [], no_stage: {active: 1, idle: 0, completed: 0},
  }}));
  await page.route(/\/api\/v1\/butler\/threads(?:\?|$)/, route => route.fulfill({json: {items: []}}));
  // An old project link (including the old /projects/<id>/butler) opens Butler mode, the page desktop shows, from that project.
  await page.goto("/projects/scratch-project/workbench?view=terminal");
  await expect(page).toHaveURL(/\/butler\?project=scratch-project$/, {timeout: 30_000});
  await expect(page.getByRole("heading", {name: "Butler", level: 1})).toBeVisible({timeout: 30_000});
  await expect(page.getByRole("dialog", {name: "Butler"})).toBeHidden();
  // Nothing sits behind Butler mode in the app: no exit, no workbench handoff.
  await expect(page.getByRole("button", {name: "Exit Butler mode"})).toHaveCount(0);
  const compactMode = await page.evaluate(() => matchMedia("(max-width: 760px)").matches);
  if (compactMode) {
    const modeTabs = page.getByRole("tablist", {name: "Butler mode"});
    for (const name of [/^Board/, /^Threads/, /^Oversight/, /More/]) await expect(modeTabs.getByRole("tab", {name})).toBeVisible();
    await expect(modeTabs.getByRole("tab", {name: /^Board/})).toHaveAttribute("aria-selected", "true");
  } else {
    await expect(page.getByRole("navigation", {name: "Butler sections"})).toBeVisible();
  }
  await expect(page.getByText("Review request").first()).toBeVisible({timeout: 15_000});
  await page.screenshot({path: testInfo.outputPath("iphone-butler-mode.png")});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/butler\?project=scratch-project/);
  // Butler mode only: no way out to Projects, and every other route lands back in Butler.
  await expect(page.getByRole("link", {name: "All projects"})).toHaveCount(0);
  if (compactMode) {
    await page.getByRole("tablist", {name: "Butler mode"}).getByRole("tab", {name: /More/}).click();
    const more = page.getByRole("dialog", {name: "More in Butler"});
    await expect(more.getByRole("button", {name: "Open full Nebula"})).toHaveCount(0);
    await expect(more.getByRole("link", {name: "All projects"})).toHaveCount(0);
    await page.keyboard.press("Escape");
  }
  for (const path of ["/projects", "/settings", "/library", "/storage"]) {
    await page.goto(path);
    await expect(page).toHaveURL(/\/butler\?project=scratch-project$/, {timeout: 30_000});
    await expect(page.getByRole("heading", {name: "Butler", level: 1})).toBeVisible();
    await expect(page.getByRole("navigation", {name: "Nebula app"})).toHaveCount(0);
  }
  // A tapped Butler alert opens its project's Oversight.
  await page.goto("/butler?project=scratch-project&section=oversight");
  await expect(page.getByRole("region", {name: "Oversight", exact: true})).toBeVisible({timeout: 30_000});

  // Butler notifications: the app hands the page its APNs token; the page registers it with Core.
  expect(pushRegistrations.at(-1)).toEqual({token: "ab".repeat(32), environment: "development", topic: "com.berylliumsec.nebula.ios", platform: "ios"});
  await page.goto("/butler?project=scratch-project&section=settings");
  const notifications = page.getByRole("region", {name: "Push notifications"});
  // Butler's own settings, lent into Butler mode, sit inside the screen (a phone-width
  // floating-panel transform once pushed them half off to the left).
  const embedded = page.locator("#nebula-assistant-panel");
  await expect(embedded).toBeVisible({timeout: 15_000});
  const within = async () => {
    const box = await embedded.boundingBox();
    const host = await page.locator("[class*='embedHost']").first().boundingBox();
    return box && host ? Math.round(Math.abs(box.x - host.x)) <= 1 && box.x >= 0 && box.x + box.width <= (page.viewportSize()?.width ?? 0) + 1 : false;
  };
  await expect.poll(within).toBe(true);
  // The app has no code editor.
  await expect(page.getByRole("button", {name: "Code & files"})).toHaveCount(0);
  await page.goto("/butler?project=scratch-project&section=code");
  await expect(page.getByRole("region", {name: "Status board"})).toBeVisible({timeout: 15_000});
  if (await page.evaluate(() => matchMedia("(max-width: 760px)").matches)) {
    await page.getByRole("tablist", {name: "Butler mode"}).getByRole("tab", {name: /More/}).click();
    await expect(page.getByRole("dialog", {name: "More in Butler"}).getByRole("button", {name: "Code & files"})).toHaveCount(0);
    await page.keyboard.press("Escape");
  }
  // A project thread lends Butler's chat the same way and also stays on screen.
  await page.goto("/butler?project=scratch-project&tab=threads&pthread=scratch-project");
  await expect(embedded).toBeVisible({timeout: 15_000});
  await expect.poll(within).toBe(true);
  await page.screenshot({path: testInfo.outputPath("iphone-project-thread.png")});
  await page.goto("/butler?project=scratch-project&section=settings");
  await expect(notifications.getByRole("status").first()).toContainText("Core has no Apple push key yet", {timeout: 15_000});
  pushConfigured = true;
  await notifications.getByRole("button", {name: "Refresh notification status"}).click();
  await expect(notifications.getByRole("status").first()).toContainText("On. Butler alerts this phone", {timeout: 15_000});
  await notifications.getByRole("button", {name: "Send test"}).click();
  await expect(notifications.getByText("Apple accepted the test alert")).toBeVisible({timeout: 20_000});
  await page.screenshot({path: testInfo.outputPath("iphone-butler-notifications.png")});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect((await new AxeBuilder({page}).include("section[aria-label='Push notifications']").analyze()).violations).toEqual([]);
  await page.bringToFront();
  await notifications.getByRole("button", {name: "Pause"}).click();
  await expect(notifications.getByRole("status").first()).toContainText("paused for this phone", {timeout: 15_000});
});
