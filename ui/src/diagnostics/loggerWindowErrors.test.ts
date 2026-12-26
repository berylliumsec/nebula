import { expect, it, vi } from "vitest";

it("names the cause of a window error, and does not call a deferred layout measurement one", async () => {
  const sent: { level: string; event_code: string; safe_failure_cause?: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    for (const record of JSON.parse(String(init?.body)).events) sent.push(record);
    return new Response(JSON.stringify({ accepted: 1, error_ids: [] }), { status: 202 });
  }));
  try {
    const logger = await import("./logger");
    logger.configureBrowserDiagnostics("/api/v1");
    logger.setCoreDiagnosticsHealth({ diagnosticsDegraded: false, browserDiagnosticIngress: "enabled" });
    logger.setDiagnosticSettings({ schema: "nebula.diagnostics-settings/v1", global_level: "info", feature_levels: {}, sensitive_detail_capture: false });
    logger.installGlobalDiagnosticHandlers();
    window.dispatchEvent(new ErrorEvent("error", { message: "ResizeObserver loop completed with undelivered notifications." }));
    window.dispatchEvent(new ErrorEvent("error", { message: "Uncaught TypeError: secret", error: new TypeError("secret"), filename: "http://127.0.0.1/assets/SessionsPage-a1.js?v=2", lineno: 3, colno: 42 }));
    await vi.waitFor(() => expect(sent.length).toBeGreaterThan(0));
    expect(sent.map(record => `${record.event_code}: ${record.safe_failure_cause}`)).toEqual([
      "interface.window.unhandled_error: Uncaught TypeError in SessionsPage-a1.js:3:42.",
    ]);
  } finally {
    vi.unstubAllGlobals();
  }
});
