import { listen } from "@tauri-apps/api/event";
import type { ApiClient } from "../api/client";
import type { SecurityBrowserAction } from "../api/types";
import { workbenchBrowser, type BrowserActionEvent } from "../api/workbenchBrowser";
import { logCaughtDiagnostic } from "../diagnostics";

/** Core settles an action it never heard about again after the same time and with the same words. */
const RESULT_WAIT_MS = 10 * 60_000;
/** A result the page sent just before its tab closed may still be on its way. */
const CLOSED_TAB_WAIT_MS = 5_000;
const UNKNOWN_RESULT = {
  state: "failed" as const,
  result: { result_unknown: true },
  error: "Result unknown; the action may have taken effect.",
};

type ActionApi = Pick<ApiClient, "startSecurityBrowserAction" | "finishSecurityBrowserAction">;
type Receipt = Parameters<ActionApi["finishSecurityBrowserAction"]>[1];
export type BrowserActionUpdate = { action: SecurityBrowserAction } | { error: string };

interface Execution {
  api: ActionApi;
  projectId: string;
  action: SecurityBrowserAction;
  started: boolean;
  /** Settled as unknown while its tab is still open: a late result is still taken. */
  unknown: boolean;
  timer?: number;
  stopListening?: () => void;
  /** Receipts reach Core one after another. */
  saving: Promise<void>;
}

// Held by the app, not by a browser: a project switch or closed panel must not
// lose the action that is running, which belongs to the project it began in.
const executions = new Map<string, Execution>();
const subscribers = new Map<(update: BrowserActionUpdate) => void, string>();

const message = (caught: unknown) => caught instanceof Error ? caught.message : String(caught);

export function subscribeBrowserActions(projectId: string, onUpdate: (update: BrowserActionUpdate) => void): () => void {
  subscribers.set(onUpdate, projectId);
  return () => { subscribers.delete(onUpdate); };
}

export function browserActionRunning(projectId: string): boolean {
  return [...executions.values()].some((execution) => execution.projectId === projectId && !execution.unknown);
}

function publish(execution: Execution, update: BrowserActionUpdate) {
  for (const [onUpdate, projectId] of subscribers) if (projectId === execution.projectId) onUpdate(update);
}

function forget(execution: Execution) {
  window.clearTimeout(execution.timer);
  execution.stopListening?.();
  if (executions.get(execution.action.id) === execution) executions.delete(execution.action.id);
}

function save(execution: Execution, receipt: Receipt): Promise<void> {
  execution.saving = execution.saving.then(async () => {
    try {
      execution.action = await execution.api.finishSecurityBrowserAction(execution.action, receipt);
      publish(execution, { action: execution.action });
    } catch (caught) {
      void logCaughtDiagnostic("interface.security_browser.action_receipt_failed", "A browser action receipt could not be persisted.", caught, "workbench_browser");
      publish(execution, { error: `${message(caught)} The native action result was not saved.` });
    }
  });
  return execution.saving;
}

function settle(execution: Execution, receipt: Receipt): Promise<void> {
  if (executions.get(execution.action.id) !== execution) return Promise.resolve();
  forget(execution);
  return save(execution, receipt);
}

/** Starts an approved action once and runs it in its tab. Rejects when it could not run. */
export async function executeBrowserAction(api: ActionApi, projectId: string, approved: SecurityBrowserAction): Promise<void> {
  // Claimed before Core answers: a second click must not start it again and drop the first run's result.
  if (executions.has(approved.id)) return;
  const execution: Execution = { api, projectId, action: approved, started: false, unknown: false, saving: Promise.resolve() };
  executions.set(approved.id, execution);
  try {
    execution.stopListening = await listen<BrowserActionEvent>("nebula-browser-action", ({ payload }) => {
      if (payload.actionId !== approved.id) return;
      void settle(execution, { state: payload.state, result: payload.result, error: payload.detail });
    });
    const action = execution.action = await api.startSecurityBrowserAction(approved);
    if (action.status !== "executing") {
      forget(execution);
      publish(execution, { action });
      throw new Error("The approval expired before the action started. Propose the action again.");
    }
    execution.started = true;
    publish(execution, { action });
    execution.timer = window.setTimeout(() => {
      execution.unknown = true;
      void save(execution, UNKNOWN_RESULT);
    }, RESULT_WAIT_MS);
    await workbenchBrowser.executeAction(action.tabId, projectId, {
      actionId: action.id,
      kind: action.kind,
      locator: action.locator,
      arguments: action.arguments,
      pageUrl: action.pageUrl,
    });
  } catch (caught) {
    if (execution.started) await settle(execution, { state: "failed", error: message(caught) });
    else forget(execution);
    throw caught;
  }
}

/** Closes a tab. An action still running in it can no longer report, so its result is unknown. */
export async function closeBrowserTab(tabId: string, projectId: string): Promise<void> {
  try {
    await workbenchBrowser.close(tabId, projectId);
  } catch (caught) {
    // diagnostic-expected: every caller reports the failed close; a tab that stayed open can still report its action.
    if (!/no longer open/i.test(message(caught))) throw caught;
    abandon(tabId, projectId);
    throw caught;
  }
  abandon(tabId, projectId);
}

function abandon(tabId: string, projectId: string) {
  for (const execution of executions.values()) {
    if (execution.projectId !== projectId || execution.action.tabId !== tabId || !execution.started) continue;
    if (execution.unknown) { forget(execution); continue; }
    window.clearTimeout(execution.timer);
    execution.timer = window.setTimeout(() => { void settle(execution, UNKNOWN_RESULT); }, CLOSED_TAB_WAIT_MS);
  }
}
