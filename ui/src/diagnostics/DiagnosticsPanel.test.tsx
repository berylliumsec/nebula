import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { DiagnosticsPanel } from "./DiagnosticsPanel";

const mocks = vi.hoisted(() => ({
  confirm: vi.fn(),
  log: vi.fn(),
  logCaught: vi.fn(),
  reveal: vi.fn(),
  updateNative: vi.fn(),
  nativeSettings: vi.fn(),
  nativeStatus: vi.fn(),
  nativeFiles: vi.fn(),
  nativeErrors: vi.fn(),
  nativeSensitiveDetail: vi.fn(),
  clipboard: vi.fn(),
  api: {
    diagnosticsSettings: vi.fn(),
    diagnosticsFiles: vi.fn(),
    diagnosticErrors: vi.fn(),
    updateDiagnosticsSettings: vi.fn(),
    exportDiagnostics: vi.fn(),
    diagnosticSensitiveDetail: vi.fn(),
    runDiagnosticAction: vi.fn(),
    health: vi.fn(),
    setupStatus: vi.fn(),
  },
  workspace: {} as {
    api?: unknown;
    coreError?: string;
    health?: unknown;
    setupStatus?: unknown;
    workspaceState: string;
  },
}));

vi.mock("../components/DialogSystem", () => ({
  useConfirmation: () => mocks.confirm,
}));

vi.mock("../state/WorkspaceContext", () => ({
  useWorkspace: () => mocks.workspace,
}));

vi.mock("./PerformancePanel", () => ({ PerformancePanel: () => null }));

vi.mock("./logger", () => ({
  rememberDiagnosticErrorPresentation: () => undefined,
  diagnosticErrorPresentation: () => undefined,
  diagnosticsFallbackErrors: () => [],
  isDiagnosticsAvailable: () => true,
  logCaughtDiagnostic: mocks.logCaught,
  logDiagnostic: mocks.log,
  nativeDiagnosticFiles: mocks.nativeFiles,
  nativeDiagnosticSettings: mocks.nativeSettings,
  nativeDiagnosticStatus: mocks.nativeStatus,
  nativeRecentErrors: mocks.nativeErrors,
  nativeSensitiveDiagnosticDetail: mocks.nativeSensitiveDetail,
  normalizeDiagnosticSettings: (value: unknown) => {
    const candidate = value && typeof value === "object" ? value as Record<string, unknown> : {};
    return {
      schema: "nebula.diagnostics-settings/v1",
      global_level: candidate.global_level ?? "error",
      feature_levels: candidate.feature_levels ?? {},
      sensitive_detail_capture: candidate.sensitive_detail_capture === true,
    };
  },
  revealNativeLogs: mocks.reveal,
  setDiagnosticSettings: vi.fn(),
  updateNativeDiagnosticSettings: mocks.updateNative,
}));

const settings = {
  schema: "nebula.diagnostics-settings/v1" as const,
  global_level: "error" as const,
  feature_levels: {},
  sensitive_detail_capture: false,
};

const status = {
  schema: "nebula.diagnostics-status/v1" as const,
  writable: true,
  degraded: false,
  global_level: "error" as const,
  feature_levels: {},
  disk_usage_bytes: 1024,
  dropped_record_count: 0,
};

const health = {
  status: "ok" as const,
  version: "3.0.0",
  mode: "local" as const,
  runner: "ready" as const,
  containerTerminal: "configured" as const,
};

const setup = {
  core: { status: "ready" as const, detail: "Core is ready." },
  terminal: {
    status: "ready" as const,
    candidates: [],
    imagePreparation: {
      phase: "ready" as const,
      progressIndeterminate: false,
      canCancel: false,
      canRetry: false,
    },
    detail: "Podman is ready.",
  },
  assistant: { status: "configured" as const },
};

const errorRecord = {
  schema: "nebula.diagnostic/v1" as const,
  timestamp: "2026-07-14T12:00:00Z",
  level: "ERROR" as const,
  feature: "chat" as const,
  event_code: "chat.stream.failed",
  message: "A chat stream could not complete.",
  safe_failure_cause: "The configured model provider stopped the stream.",
  error_id: "err_visible_123",
  request_id: "req_visible_123",
  operation_id: "op_visible_123",
  stage: "stream",
  outcome: "failure",
  retryable: true,
  exception_type: "ProviderError",
  exception_chain: ["ProviderError", "TimeoutError"],
  stack_frames: [{ module: "chat", function: "stream", line: 42 }],
  metadata: { provider: "local", component: "response_stream" },
};

describe("DiagnosticsPanel", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/settings#diagnostics-settings");
    delete (window as Window & { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
    mocks.workspace.api = mocks.api;
    mocks.workspace.coreError = undefined;
    mocks.workspace.health = health;
    mocks.workspace.setupStatus = setup;
    mocks.workspace.workspaceState = "ready";
    mocks.api.diagnosticsSettings.mockResolvedValue(settings);
    mocks.api.diagnosticsFiles.mockResolvedValue({
      files: [{ name: "chat.log", size_bytes: 1024, modified_at: "2026-07-14T12:00:00Z" }],
      health: status,
    });
    mocks.api.diagnosticErrors.mockResolvedValue([errorRecord]);
    mocks.api.health.mockResolvedValue(health);
    mocks.api.setupStatus.mockResolvedValue(setup);
    mocks.api.updateDiagnosticsSettings.mockImplementation(async (value: unknown) => value);
    mocks.api.exportDiagnostics.mockResolvedValue(new Blob(["zip"]));
    mocks.api.diagnosticSensitiveDetail.mockResolvedValue({
      error_id: "err_visible_123",
      action: "reveal",
      detail: "protected transport detail",
    });
    mocks.api.runDiagnosticAction.mockResolvedValue({
      error_id: "err_visible_123",
      action_id: "run_health_check",
      result: { status: "ok" },
    });
    mocks.confirm.mockResolvedValue(true);
    mocks.clipboard.mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: mocks.clipboard } });
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:test") });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  });

  it("leads with live status and explains failures before technical identifiers", async () => {
    const user = userEvent.setup();
    const clipboard = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    render(<DiagnosticsPanel />);

    expect(await screen.findByText("Core is responding")).toBeVisible();
    expect(screen.getByText("Terminal runtime is ready")).toBeVisible();
    expect(screen.getByText("Local logging is healthy")).toBeVisible();
    expect(screen.getByText("A chat stream could not complete.")).toBeVisible();
    expect(screen.getByText("Assistant chat · Response stream")).toBeVisible();
    expect(screen.getByText("The configured model provider stopped the stream.")).toBeVisible();
    expect(screen.getByText("Review the technical evidence and correlation identifiers in this incident.")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open Assistant chat" })).toHaveAttribute("href", "/?view=chat");

    expect(screen.getByText("err_visible_123")).not.toBeVisible();
    await user.click(screen.getByText("Technical details"));
    expect(screen.getByText("err_visible_123")).toBeVisible();
    expect(screen.getByText("ProviderError → TimeoutError")).toBeVisible();
    expect(screen.getByText("chat.stream:42")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Copy technical details" }));
    expect(clipboard).toHaveBeenCalledWith(expect.stringContaining('"event_code": "chat.stream.failed"'));
  });

  it("keeps logging controls and support files in the advanced section", async () => {
    const user = userEvent.setup();
    render(<DiagnosticsPanel />);
    await screen.findByText("A chat stream could not complete.");

    expect(screen.getByText("chat.log")).not.toBeVisible();
    await user.click(screen.getByText("Advanced diagnostics and logging"));
    expect(screen.getByText("chat.log")).toBeVisible();
    await user.selectOptions(screen.getByLabelText("Global level"), "info");
    await user.click(screen.getByText(/Per-feature overrides/));
    await user.selectOptions(screen.getByLabelText("chat"), "debug");
    await user.click(screen.getByRole("button", { name: "Save logging levels" }));
    await waitFor(() => expect(mocks.api.updateDiagnosticsSettings).toHaveBeenCalledWith({
      ...settings,
      global_level: "info",
      feature_levels: { chat: "debug" },
    }, settings));

    await user.selectOptions(screen.getByLabelText("Filter diagnostic errors by feature"), "chat");
    await waitFor(() => expect(mocks.api.diagnosticErrors).toHaveBeenCalledWith("chat"));
    await user.click(screen.getByRole("button", { name: "Export diagnostics ZIP" }));
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
      title: "Export local diagnostics?",
      confirmLabel: "Export diagnostics",
    }));
    await waitFor(() => expect(mocks.api.exportDiagnostics).toHaveBeenCalledOnce());
  });

  it("keeps another window's settings and this one's changes when both save", async () => {
    const user = userEvent.setup();
    render(<DiagnosticsPanel />);
    await screen.findByText("A chat stream could not complete.");
    await user.click(screen.getByText("Advanced diagnostics and logging"));
    await user.selectOptions(screen.getByLabelText("Global level"), "debug");
    const saved = { ...settings, feature_levels: { storage: "info" } };
    mocks.api.diagnosticsSettings.mockResolvedValue(saved);
    mocks.api.updateDiagnosticsSettings.mockRejectedValueOnce(new ApiError("The diagnostics settings changed in another window.", 409));
    await user.click(screen.getByRole("button", { name: "Save logging levels" }));
    const refused = await screen.findByText(/changed in another window/);
    expect(refused).toBeVisible();
    expect(refused.closest("article")).toContainElement(screen.getByRole("button", { name: "Save logging levels" }));
    await waitFor(() => expect(screen.getByLabelText("storage")).toHaveValue("info"));
    expect(screen.getByLabelText("Global level")).toHaveValue("debug");
    await user.click(screen.getByRole("button", { name: "Save logging levels" }));
    await waitFor(() => expect(mocks.api.updateDiagnosticsSettings).toHaveBeenLastCalledWith({ ...saved, global_level: "debug" }, saved));
  });

  it("keeps an unsaved log level when the failure filter changes", async () => {
    const user = userEvent.setup();
    render(<DiagnosticsPanel />);
    await screen.findByText("A chat stream could not complete.");
    await user.click(screen.getByText("Advanced diagnostics and logging"));
    await user.selectOptions(screen.getByLabelText("Global level"), "debug");
    await user.selectOptions(screen.getByLabelText("Filter diagnostic errors by feature"), "chat");
    await waitFor(() => expect(mocks.api.diagnosticErrors).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByLabelText("Global level")).toBeEnabled());
    expect(screen.getByLabelText("Global level")).toHaveValue("debug");
  });

  it("confirms every protected reveal and copy and keeps detail out of exports", async () => {
    const user = userEvent.setup();
    const clipboard = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    mocks.api.diagnosticErrors.mockResolvedValue([{
      ...errorRecord,
      reason_code: "transport_closed",
      sensitive_detail_available: true,
      sensitive_detail_expires_at: "2026-07-15T12:00:00Z",
    }]);
    render(<DiagnosticsPanel />);

    await user.click(await screen.findByRole("button", { name: "Reveal sensitive detail" }));
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
      title: "Reveal sensitive detail?",
    }));
    expect(mocks.api.diagnosticSensitiveDetail).toHaveBeenCalledWith("err_visible_123", "reveal");
    expect(await screen.findByLabelText("Sensitive diagnostic detail")).toHaveTextContent("protected transport detail");

    mocks.api.diagnosticSensitiveDetail.mockResolvedValueOnce({
      error_id: "err_visible_123",
      action: "copy",
      detail: "protected transport detail",
    });
    const copyButton = screen.getByRole("button", { name: "Copy sensitive detail" });
    await waitFor(() => expect(copyButton).toBeEnabled());
    await user.click(copyButton);
    expect(mocks.confirm).toHaveBeenLastCalledWith(expect.objectContaining({
      title: "Copy sensitive detail?",
    }));
    await waitFor(() => {
      expect(mocks.api.diagnosticSensitiveDetail).toHaveBeenCalledWith("err_visible_123", "copy");
      expect(clipboard).toHaveBeenCalledWith("protected transport detail");
    });
    expect(mocks.api.exportDiagnostics).not.toHaveBeenCalled();
  });

  it("names the worker of a project failure and why its detail cannot be opened", async () => {
    const user = userEvent.setup();
    mocks.api.diagnosticErrors.mockResolvedValue([{ ...errorRecord, worker: "exec-1" }]);
    render(<DiagnosticsPanel />);
    await user.click(await screen.findByText("Technical details"));
    expect(screen.getByText("Worker reference").nextSibling).toHaveTextContent("exec-1");
    expect(screen.getByText(/only when it was saved to the encrypted vault/)).toBeVisible();
  });

  it("groups Core and handled interface records and confirms allowlisted recovery actions", async () => {
    const user = userEvent.setup();
    mocks.api.diagnosticErrors.mockResolvedValue([
      { ...errorRecord, source: "interface", event_code: "interface.api.handled_failure" },
      {
        ...errorRecord,
        source: "core",
        event_code: "chat.transport.closed",
        reason_code: "transport_closed",
        operator_detail: "The provider closed the response stream before completion.",
      },
    ]);
    render(<DiagnosticsPanel />);

    await screen.findByText("The provider closed the response stream before completion.");
    expect(document.querySelectorAll(".diagnostic-failure-card")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Run health check" }));
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
      title: "Run health check?",
    }));
    await waitFor(() => expect(mocks.api.runDiagnosticAction).toHaveBeenCalledWith(
      "err_visible_123",
      "run_health_check",
      true,
    ));
  });

  it("shows the newest refresh when an older one resolves later", async () => {
    const user = userEvent.setup();
    let resolveFirst: (records: Array<typeof errorRecord>) => void = () => undefined;
    mocks.api.diagnosticErrors
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve; }))
      .mockResolvedValue([{ ...errorRecord, error_id: "err_newer_456", message: "The newer failure." }]);
    render(<DiagnosticsPanel />);
    await waitFor(() => expect(mocks.api.diagnosticErrors).toHaveBeenCalledTimes(1));

    await user.selectOptions(screen.getByLabelText("Filter diagnostic errors by feature"), "chat");
    expect(await screen.findByText("The newer failure.")).toBeVisible();

    await act(async () => { resolveFirst([errorRecord]); });
    expect(screen.getByText("The newer failure.")).toBeVisible();
    expect(screen.queryByText("A chat stream could not complete.")).not.toBeInTheDocument();
  });

  it("shows a visible failure when protected detail cannot be accessed", async () => {
    const user = userEvent.setup();
    mocks.api.diagnosticErrors.mockResolvedValue([{ ...errorRecord, sensitive_detail_available: true }]);
    mocks.api.diagnosticSensitiveDetail.mockRejectedValueOnce(new Error("The protected detail has expired."));
    render(<DiagnosticsPanel />);

    await user.click(await screen.findByRole("button", { name: "Reveal sensitive detail" }));
    expect(await screen.findByText("The protected detail has expired.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Reveal sensitive detail" })).toBeEnabled();
  });

  it("keeps available failures visible when an independent source fails", async () => {
    mocks.api.diagnosticsSettings.mockRejectedValue(new Error("settings unavailable"));
    render(<DiagnosticsPanel />);

    expect(await screen.findByText("A chat stream could not complete.")).toBeVisible();
    expect(screen.getByText("Some diagnostic details are unavailable.")).toBeVisible();
    expect(screen.getByText(/logging preferences/)).toBeVisible();
    expect(mocks.log).toHaveBeenCalledWith(expect.objectContaining({
      eventCode: "interface.diagnostics.viewer_load_failed",
      outcome: "degraded",
    }));
  });

  it("keeps native failures and fixed folder access available without Core", async () => {
    const user = userEvent.setup();
    (window as Window & { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__ = {};
    mocks.workspace.api = undefined;
    mocks.workspace.workspaceState = "failed";
    mocks.workspace.coreError = "The Core sidecar stopped.";
    mocks.nativeSettings.mockResolvedValue(settings);
    mocks.nativeStatus.mockResolvedValue(status);
    mocks.nativeFiles.mockResolvedValue([
      { name: "desktop.log", size_bytes: 12, modified_at: "2026-07-14T12:00:00Z" },
    ]);
    mocks.nativeErrors.mockResolvedValue([{ ...errorRecord, feature: "desktop" }]);
    mocks.reveal.mockResolvedValue(undefined);

    render(<DiagnosticsPanel />);

    expect(screen.getByText("Core is unavailable")).toBeVisible();
    expect(screen.getByText("The Core sidecar stopped.")).toBeVisible();
    expect(await screen.findByText("A chat stream could not complete.")).toBeVisible();
    await user.click(screen.getByText("Advanced diagnostics and logging"));
    expect(await screen.findByText("desktop.log")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Open logs folder" }));
    expect(mocks.reveal).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Export diagnostics ZIP" })).toBeDisabled();
  });

  it("shows runtime and logger degradation as active status", async () => {
    (window as Window & { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__ = {};
    mocks.nativeSettings.mockResolvedValue(settings);
    mocks.nativeStatus.mockResolvedValue(status);
    mocks.nativeFiles.mockResolvedValue([]);
    mocks.nativeErrors.mockResolvedValue([]);
    mocks.api.setupStatus.mockResolvedValue({
      ...setup,
      terminal: { ...setup.terminal, status: "needs_runner", detail: "No supported rootless runner is ready." },
    });
    mocks.api.diagnosticsFiles.mockResolvedValue({
      files: [],
      health: {
        ...status,
        writable: false,
        degraded: true,
        dropped_record_count: 3,
        last_failure: { message: "Core diagnostic storage is unavailable." },
      },
    });

    render(<DiagnosticsPanel />);

    expect(await screen.findByText("Terminal runtime needs attention")).toBeVisible();
    expect(screen.getByText("No supported rootless runner is ready.")).toBeVisible();
    expect(screen.getByText("Local logging needs attention")).toBeVisible();
    expect(screen.getByText("Core diagnostic storage is unavailable.")).toBeVisible();
  });

  it("opens and focuses a requested failure reference", async () => {
    window.history.replaceState(null, "", "/settings?diagnostic=req_visible_123#diagnostics-settings");
    render(<DiagnosticsPanel />);

    expect(await screen.findByText(/Showing requested failure/)).toBeVisible();
    expect(screen.getByText("req_visible_123", { selector: ".diagnostic-target-notice code" })).toBeVisible();
    expect(screen.getByText("err_visible_123")).toBeVisible();
    await waitFor(() => expect(document.activeElement).toHaveClass("diagnostic-failure-card", "targeted"));
  });

  it("reports an expired deep link without inventing recovery guidance", async () => {
    window.history.replaceState(null, "", "/settings?diagnostic=err_expired_123#diagnostics-settings");
    mocks.api.diagnosticErrors.mockResolvedValue([{ ...errorRecord, retryable: undefined, safe_failure_cause: undefined }]);
    render(<DiagnosticsPanel />);

    expect(await screen.findByText(/is no longer in recent diagnostics/)).toBeVisible();
    expect(screen.getByText("Nebula recorded an internal failure but the available sanitized evidence does not identify a verified root cause.")).toBeVisible();
    expect(screen.getByText("Review the technical evidence and correlation identifiers in this incident.")).toBeVisible();
  });

  it("keeps the export URL alive until the browser has started the download", async () => {
    const user = userEvent.setup();
    const revoke = URL.revokeObjectURL as ReturnType<typeof vi.fn>;
    let revokedDuringClick: number | undefined;
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {
      queueMicrotask(() => { revokedDuringClick = revoke.mock.calls.length; });
    });
    render(<DiagnosticsPanel />);
    await screen.findByText("A chat stream could not complete.");
    await user.click(screen.getByText("Advanced diagnostics and logging"));

    await user.click(screen.getByRole("button", { name: "Export diagnostics ZIP" }));

    await waitFor(() => expect(revoke).toHaveBeenCalledWith("blob:test"));
    expect(revokedDuringClick).toBe(0);
  });
});
