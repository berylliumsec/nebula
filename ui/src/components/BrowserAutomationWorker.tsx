import { useEffect, useRef } from "react";
import { listen } from "@tauri-apps/api/event";
import {
  evaluateBrowserScope,
  formatBrowserContextForAssistant,
  workbenchBrowser,
  type BrowserActionEvent,
  type BrowserContextEvent,
  type BrowserInterceptEvent,
} from "../api/workbenchBrowser";
import { ApiError, type ApiClient } from "../api/client";
import type {
  EngagementSummary,
  EngagementScopePolicy,
  SecurityBrowserAutomationStatus,
  SecurityBrowserCrawlJob,
  SecurityBrowserCommand,
  SecurityBrowserRepeaterTab,
  SecurityBrowserSession,
} from "../api/types";
import { desktopDeviceId, isTauriRuntime } from "../api/runtime";
import { logCaughtDiagnostic } from "../diagnostics";
import { useWorkspace } from "../state/WorkspaceContext";
import { clearBrowserInterceptListenerReady, markBrowserInterceptListenerReady } from "./browserInterceptReadiness";

const MAX_WAIT_MS = 5_000;

type CommandEntry = {
  command: SecurityBrowserCommand;
  claimToken: string;
};

type Receipt = {
  entry: CommandEntry;
  state: "complete" | "failed";
  result: Record<string, unknown>;
  evidenceIds?: string[];
  error?: string;
};

type ResearchEntry =
  | { kind: "repeater"; projectId: string; session: SecurityBrowserSession; tab: SecurityBrowserRepeaterTab }
  | { kind: "crawl"; projectId: string; session: SecurityBrowserSession; crawl: SecurityBrowserCrawlJob; url: string; depth: number; scope: EngagementScopePolicy };

/**
 * What the native browser answered, held until Core has saved it. Only the
 * save is ever repeated; the request itself is not sent again.
 */
type ResearchReceipt = {
  entry: ResearchEntry;
  result: NonNullable<BrowserActionEvent["result"]>;
  actionError?: string;
  artifactId?: string;
  bodySettled?: boolean;
  nodeSettled?: boolean;
  refusal?: string;
  saving?: boolean;
  saved?: boolean;
};

const receiptKey = (kind: ResearchEntry["kind"], id: string) => `${kind}:${id}`;

/** Core read the save and rejected it, so sending the same save again cannot succeed. */
function refusedByCore(error: unknown): boolean {
  return error instanceof ApiError && [400, 404, 413, 422].includes(error.status);
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function utf8Base64(value: string): string {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return btoa(binary);
}

function locatorArguments(value: Record<string, unknown>): Record<string, string> {
  const locator = value.locator;
  if (!locator || typeof locator !== "object" || Array.isArray(locator)) return {};
  return Object.fromEntries(
    Object.entries(locator).filter(([, item]) => typeof item === "string") as Array<[string, string]>,
  );
}

function signature(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    // diagnostic-expected: signatures fail closed to a stable sentinel and are retried from durable Core state.
    return "unserializable";
  }
}

/**
 * The desktop owns this worker, not the Browser page. It keeps the durable
 * Core-to-native command bridge alive while the operator changes routes or
 * closes the Browser panel. Mobile/LAN clients never mount it.
 */
export function BrowserAutomationWorker() {
  const { api, engagements, workspaceState } = useWorkspace();
  const pending = useRef(new Map<string, CommandEntry>());
  const receipts = useRef(new Map<string, Receipt>());
  const claimedIds = useRef(new Set<string>());
  const appliedRules = useRef(new Map<string, string>());
  const appliedScopes = useRef(new Map<string, string>());
  const appliedProxyConfigs = useRef(new Map<string, string>());
  const proxyInstances = useRef(new Map<string, string>());
  const observedLeaseStates = useRef(new Map<string, string>());
  const researchPending = useRef(new Map<string, ResearchEntry>());
  const researchReceipts = useRef(new Map<string, ResearchReceipt>());
  const resolvedIntercepts = useRef(new Set<string>());
  const apiRef = useRef(api);
  const engagementsRef = useRef(engagements);

  apiRef.current = api;
  engagementsRef.current = engagements;

  useEffect(() => {
    if (!isTauriRuntime() || !api || workspaceState === "failed") return;
    let disposed = false;
    let deviceId = "desktop";
    const stops: Array<() => void> = [];
    let handling = false;

    const queueReceipt = (receipt: Receipt) => {
      receipts.current.set(receipt.entry.command.id, receipt);
    };

    const flushReceipts = async () => {
      const currentApi = apiRef.current;
      if (!currentApi) return;
      for (const [commandId, receipt] of receipts.current) {
        try {
          await currentApi.finishSecurityBrowserCommand(receipt.entry.command, {
            deviceId,
            claimToken: receipt.entry.claimToken,
            state: receipt.state,
            result: receipt.result,
            evidenceIds: receipt.evidenceIds,
            error: receipt.error,
          });
          receipts.current.delete(commandId);
          pending.current.delete(commandId);
          claimedIds.current.delete(commandId);
        } catch (caught) {
          // Keep the claim and retry the durable receipt on the next poll. This
          // avoids re-running a click or replay merely because Core was briefly
          // unavailable after the native action completed.
          void logCaughtDiagnostic(
            "interface.security_browser.automation_receipt_retry",
            "A native browser command receipt could not be recorded yet; it will be retried.",
            caught,
            "browser-automation-worker",
          );
        }
      }
    };

    const fail = (entry: CommandEntry, error: unknown) => {
      queueReceipt({
        entry,
        state: "failed",
        result: {},
        error: errorMessage(error).slice(0, 4_000),
      });
    };

    const finishNativeAction = (entry: CommandEntry, event: BrowserActionEvent) => {
      queueReceipt({
        entry,
        state: event.state,
        result: { ...(event.result ?? {}) },
        error: event.detail,
      });
    };

    const finishContextCommand = async (entry: CommandEntry, event: BrowserContextEvent) => {
      if (event.state !== "ready" || !event.context) {
        fail(entry, event.detail ?? "The native browser could not observe the page.");
        return;
      }
      const context = event.context;
      const result: Record<string, unknown> = {
        url: context.url,
        title: context.title,
        text: context.text.slice(0, 16_000),
        selected_text: context.selectedText.slice(0, 4_000),
        forms: context.forms,
        links: context.links,
        truncated: context.truncated,
      };
      if (entry.command.kind !== "browser.capture_evidence") {
        queueReceipt({ entry, state: "complete", result });
        return;
      }

      const currentApi = apiRef.current;
      if (!currentApi) {
        fail(entry, "Core is unavailable while saving browser Evidence.");
        return;
      }
      try {
        const [scope, workspace] = await Promise.all([
          currentApi.getEngagementScope(entry.command.engagementId),
          currentApi.getSecurityBrowserWorkspace(entry.command.engagementId),
        ]);
        const decision = evaluateBrowserScope(context.url, scope);
        if (decision.state !== "in_scope") {
          fail(entry, `The observed page is outside the frozen Project scope: ${decision.detail}`);
          return;
        }
        const session = workspace.sessions.find((item) => item.id === entry.command.sessionId);
        const captured = formatBrowserContextForAssistant(context, decision);
        const hostname = new URL(context.url).hostname;
        const evidence = await currentApi.uploadEvidence({
          engagementId: entry.command.engagementId,
          filename: `autonomous-browser-${hostname.replace(/[^a-z0-9.-]/gi, "-")}-${new Date().toISOString().replace(/[:.]/g, "-")}.txt`,
          title: `Autonomous browser capture · ${context.title || hostname}`,
          evidenceType: "browser-page-capture",
          contentBase64: utf8Base64(captured.text),
          mediaType: "text/plain; charset=utf-8",
          description: "Browser capture. Cookies, storage, and form values are excluded.",
          source: "security-browser-autonomous",
          capturedBy: "desktop-browser-worker",
          sourceVersion: "browser-autonomous-context-v1",
          sourceContext: {
            project_id: entry.command.engagementId,
            browser_session_id: entry.command.sessionId,
            browser_tab_id: entry.command.tabId,
            browser_identity_id: session?.identityId,
            url: context.url,
            scope_revision: decision.revision,
            captured_at: new Date().toISOString(),
            truncated: captured.truncated,
          },
          metadata: {
            browser_session_id: entry.command.sessionId,
            browser_identity_id: session?.identityId,
            url: context.url,
          },
        });
        queueReceipt({ entry, state: "complete", result, evidenceIds: [evidence.id] });
      } catch (caught) {
        void logCaughtDiagnostic(
          "interface.security_browser.evidence_capture_failed",
          "An autonomous browser capture could not be saved as Evidence.",
          caught,
          "browser-automation-worker",
        );
        fail(entry, `The browser capture could not be saved as Evidence: ${errorMessage(caught)}`);
      }
    };

    const saveRepeaterReceipt = async (receipt: ResearchReceipt, entry: Extract<ResearchEntry, { kind: "repeater" }>, currentApi: ApiClient) => {
      const { result } = receipt;
      const responseText = typeof result.responseText === "string" ? result.responseText : "";
      if (responseText && entry.session.captureMode === "bodies" && !receipt.bodySettled) {
        try {
          const artifact = await currentApi.uploadSecurityBrowserBodyArtifact(entry.session.id, {
            direction: "response",
            contentBase64: utf8Base64(responseText),
            mediaType: typeof result.contentType === "string" ? result.contentType : "text/plain",
            filename: `repeater-${entry.tab.id}-${entry.tab.requestCount}.txt`,
            truncated: result.responseTruncated === true,
          });
          receipt.artifactId = artifact.id;
        } catch (caught) {
          if (!refusedByCore(caught)) throw caught;
          void logCaughtDiagnostic("interface.security_browser.repeater_body_refused", "Core refused a Repeater response body; the rest of the response is still saved.", caught, "browser-automation-worker");
        }
        receipt.bodySettled = true;
      }
      const statusCode = typeof result.status === "number" ? result.status : undefined;
      try {
        await currentApi.recordSecurityBrowserRepeaterResult(entry.tab, {
          statusCode,
          responseHeaders: result.responseHeaders && typeof result.responseHeaders === "object"
            ? Object.entries(result.responseHeaders).filter((pair): pair is [string, string] => typeof pair[1] === "string")
            : [],
          responseBytes: typeof result.responseBytes === "number" ? result.responseBytes : undefined,
          durationMs: typeof result.durationMs === "number" ? result.durationMs : undefined,
          responseBodyArtifactId: receipt.artifactId,
          error: receipt.actionError,
        });
      } catch (caught) {
        if (!refusedByCore(caught)) throw caught;
        void logCaughtDiagnostic("interface.security_browser.repeater_result_refused", "Core refused a Repeater result.", caught, "browser-automation-worker");
        const outcome = receipt.actionError ?? `The request was sent and answered${statusCode === undefined ? "" : ` (HTTP ${statusCode})`}, but Core refused to save the response.`;
        await currentApi.transitionSecurityBrowserRepeaterTab(entry.tab, "fail", "desktop-browser-worker", `${outcome} ${errorMessage(caught)}`.slice(0, 4_000));
      }
    };

    const saveCrawlReceipt = async (receipt: ResearchReceipt, entry: Extract<ResearchEntry, { kind: "crawl" }>, currentApi: ApiClient) => {
      const { crawl, url, depth, scope } = entry;
      const { result } = receipt;
      // The request was made whatever its outcome, so it always uses the budget.
      const requestsCompleted = crawl.requestsCompleted + 1;
      const checkpoint = crawl.checkpoint + 1;
      if (receipt.actionError) {
        await currentApi.transitionSecurityBrowserCrawl(crawl, "fail", "desktop-browser-worker", { requestsCompleted, checkpoint, error: receipt.actionError });
        return;
      }
      if (!receipt.nodeSettled) {
        try {
          await currentApi.recordSecurityBrowserSiteNode(entry.projectId, {
            sessionId: entry.session.id,
            url,
            discoverySource: "crawl",
            statusCode: typeof result.status === "number" ? result.status : undefined,
            contentType: typeof result.contentType === "string" ? result.contentType : undefined,
          });
        } catch (caught) {
          if (!refusedByCore(caught)) throw caught;
          void logCaughtDiagnostic("interface.security_browser.crawl_result_refused", "Core refused a crawled page; the crawl continues without it.", caught, "browser-automation-worker");
          receipt.refusal = `Core refused to save ${url.slice(0, 500)}: ${errorMessage(caught)}`.slice(0, 4_000);
        }
        receipt.nodeSettled = true;
      }
      const visited = Array.from(new Set([...crawl.visitedUrls, url])).slice(-10_000);
      const nextLinks = !receipt.refusal && depth < crawl.maxDepth && Array.isArray(result.links)
        ? result.links.filter((value): value is string => typeof value === "string")
            .filter((link) => evaluateBrowserScope(link, scope).state === "in_scope")
            .filter((link) => !visited.includes(link) && !crawl.frontier.some(([queued]) => queued === link))
            .slice(0, Math.max(0, crawl.maxRequests - visited.length))
            .map((link): [string, number] => [link, depth + 1])
        : [];
      const frontier = [...crawl.frontier.slice(1), ...nextLinks].slice(0, 10_000);
      const complete = !frontier.length || requestsCompleted >= crawl.maxRequests;
      await currentApi.transitionSecurityBrowserCrawl(
        crawl,
        complete ? "complete" : "progress",
        "desktop-browser-worker",
        {
          requestsCompleted,
          nodesDiscovered: crawl.nodesDiscovered + (receipt.refusal ? 0 : 1),
          checkpoint,
          frontier,
          visitedUrls: visited,
          error: receipt.refusal ?? crawl.error,
        },
      );
    };

    const saveResearchReceipt = async (receipt: ResearchReceipt) => {
      const currentApi = apiRef.current;
      if (!currentApi || receipt.saving || receipt.saved) return;
      receipt.saving = true;
      try {
        if (receipt.entry.kind === "repeater") await saveRepeaterReceipt(receipt, receipt.entry, currentApi);
        else await saveCrawlReceipt(receipt, receipt.entry, currentApi);
        // Kept until a later read shows Core moved on, so an older read that
        // is still being processed cannot send the request again.
        receipt.saved = true;
      } catch (caught) {
        void logCaughtDiagnostic(
          "interface.security_browser.research_receipt_failed",
          "A native browser research result could not be saved yet; the save will be retried without repeating the request.",
          caught,
          "browser-automation-worker",
        );
      } finally {
        receipt.saving = false;
      }
    };

    const finishResearchAction = async (event: BrowserActionEvent) => {
      const entry = researchPending.current.get(event.actionId);
      if (!entry) return;
      const receipt: ResearchReceipt = {
        entry,
        result: event.result ?? {},
        actionError: event.state === "failed"
          ? (event.detail ?? "The native browser request failed.").slice(0, 4_000)
          : undefined,
      };
      researchReceipts.current.set(receiptKey(entry.kind, entry.kind === "repeater" ? entry.tab.id : entry.crawl.id), receipt);
      researchPending.current.delete(event.actionId);
      await saveResearchReceipt(receipt);
    };

    const registerListeners = async () => {
      const contextStop = await listen<BrowserContextEvent>("nebula-browser-context", ({ payload }) => {
        const entry = pending.current.get(payload.requestId);
        if (entry) void finishContextCommand(entry, payload);
      });
      const actionStop = await listen<BrowserActionEvent>("nebula-browser-action", ({ payload }) => {
        if (payload.actionId.startsWith("automation:")) {
          const entry = pending.current.get(payload.actionId.slice("automation:".length));
          if (entry) finishNativeAction(entry, payload);
          return;
        }
        if (payload.actionId.startsWith("research-")) void finishResearchAction(payload);
      });
      const interceptStop = await listen<BrowserInterceptEvent>("nebula-browser-intercept", ({ payload }) => {
        const currentApi = apiRef.current;
        if (!currentApi) {
          void workbenchBrowser.decideProxyIntercept(payload.projectId, payload.sessionId, payload.transactionId, "drop").catch((caught) => {
            void logCaughtDiagnostic("interface.security_browser.intercept_drop_failed", "A paused native request could not be failed closed after Core disconnected.", caught, "browser-automation-worker");
          });
          return;
        }
        void currentApi.createSecurityBrowserIntercept(payload.sessionId, payload).catch((caught) => {
          void logCaughtDiagnostic(
            "interface.security_browser.intercept_persist_failed",
            "A paused native request could not be persisted and was failed closed.",
            caught,
            "browser-automation-worker",
          );
          void workbenchBrowser.decideProxyIntercept(payload.projectId, payload.sessionId, payload.transactionId, "drop").catch((dropError) => {
            void logCaughtDiagnostic("interface.security_browser.intercept_recovery_drop_failed", "A paused native request could not be failed closed after persistence failed.", dropError, "browser-automation-worker");
          });
        });
      });
      markBrowserInterceptListenerReady();
      if (disposed) {
        contextStop();
        actionStop();
        interceptStop();
        clearBrowserInterceptListenerReady();
      } else {
        stops.push(contextStop, actionStop, interceptStop);
      }
    };
    void registerListeners().catch((caught) => {
      void logCaughtDiagnostic(
        "interface.security_browser.automation_listener_failed",
        "The desktop browser worker could not subscribe to native command receipts.",
        caught,
        "browser-automation-worker",
      );
    });

    /** A native proxy that is gone took its rules, scope and settings with it. */
    const forgetNativeProxy = (sessionId: string) => {
      proxyInstances.current.delete(sessionId);
      appliedScopes.current.delete(sessionId);
      appliedProxyConfigs.current.delete(sessionId);
      for (const [ruleId, ruleSignature] of appliedRules.current) {
        if (ruleSignature.startsWith(`${sessionId}:`)) appliedRules.current.delete(ruleId);
      }
    };

    const syncNativeSession = async (
      projectId: string,
      session: SecurityBrowserSession,
      scope: EngagementScopePolicy | undefined,
      status: SecurityBrowserAutomationStatus,
    ) => {
      if (!session.proxyEnabled) {
        forgetNativeProxy(session.id);
        await workbenchBrowser.stopProxy(projectId, session.id).catch(() => {
          // diagnostic-expected: stopping an already-absent native proxy is idempotent cleanup.
          return undefined;
        });
        return;
      }
      const instance = await workbenchBrowser.proxyInstance(projectId, session.id).catch(() => {
        // diagnostic-expected: without an answer the settings applied before stay as they are.
        return proxyInstances.current.get(session.id) ?? "unknown";
      });
      if (proxyInstances.current.get(session.id) !== instance) forgetNativeProxy(session.id);
      // The proxy starts with the first captured tab; the next poll sees it.
      if (!instance) return;
      proxyInstances.current.set(session.id, instance);
      const proxySignature = signature({
        enabled: session.upstreamProxyEnabled,
        url: session.upstreamProxyUrl,
        credentialRef: session.upstreamProxyCredentialRef,
        captureBodies: session.captureMode === "bodies",
        interceptionEnabled: session.interceptionEnabled,
      });
      if (appliedProxyConfigs.current.get(session.id) !== proxySignature) {
        try {
          await workbenchBrowser.configureProxy(projectId, session.id, {
            enabled: session.upstreamProxyEnabled,
            url: session.upstreamProxyUrl,
            credentialRef: session.upstreamProxyCredentialRef,
          }, session.captureMode === "bodies", session.interceptionEnabled);
          appliedProxyConfigs.current.set(session.id, proxySignature);
        } catch (caught) {
          void logCaughtDiagnostic(
            "interface.security_browser.proxy_reconcile_failed",
            "The durable browser proxy settings could not be applied to a live native tab.",
            caught,
            "browser-automation-worker",
          );
          // A session without an open native proxy handle is configured when
          // the visible tab is created; the next poll retries this update.
        }
      }
      if (!scope) {
        appliedScopes.current.delete(session.id);
        await workbenchBrowser.clearProxyScope(projectId, session.id).catch(() => {
          // diagnostic-expected: clearing an already-absent native proxy scope is idempotent cleanup.
          return undefined;
        });
        return;
      }
      const scopeSignature = signature(scope);
      if (appliedScopes.current.get(session.id) !== scopeSignature) {
        try {
          await workbenchBrowser.applyProxyScope(projectId, session.id, scope);
          appliedScopes.current.set(session.id, scopeSignature);
        } catch {
          // diagnostic-expected: a missing native proxy handle is reconciled on the next durable-state poll.
          // A session without an open native tab has no proxy handle yet. The
          // next poll retries after the Browser surface creates one.
        }
      }
      const sessionRules = status.rules.filter((rule) => rule.sessionId === session.id);
      for (const rule of sessionRules) {
        const ruleSignature = `${session.id}:${signature({ match: rule.match, action: rule.action, priority: rule.priority, expiresAt: rule.expiresAt, enabled: rule.enabled })}`;
        if (appliedRules.current.get(rule.id) === ruleSignature) continue;
        try {
          await workbenchBrowser.applyProxyRule(projectId, session.id, rule);
          appliedRules.current.set(rule.id, ruleSignature);
        } catch {
          // diagnostic-expected: durable rules remain authoritative and are retried after a native tab exists.
          // See the scope retry note above; durable rules remain visible in Core.
        }
      }
    };

    /** Core decides addresses the interface cannot, such as IPv6 ranges. */
    const coreAllowsUrl = async (currentApi: ApiClient, projectId: string, url: string): Promise<boolean> => {
      try {
        await currentApi.checkSecurityBrowserNavigation(projectId, url);
        return true;
      } catch (caught) {
        // diagnostic-expected: a 403 is Core's scope decision; the crawl records the skipped URL.
        if (caught instanceof ApiError && [403, 422].includes(caught.status)) return false;
        throw caught;
      }
    };

    const processProject = async (engagement: EngagementSummary, currentApi: ApiClient) => {
      const [status, workspace, scope, research] = await Promise.all([
        currentApi.getSecurityBrowserAutomation(engagement.id),
        currentApi.getSecurityBrowserWorkspace(engagement.id),
        currentApi.getEngagementScope(engagement.id).catch(() => {
          // diagnostic-expected: absent scope fails closed in syncNativeSession and is retried on the next poll.
          return undefined;
        }),
        currentApi.getSecurityBrowserResearch(engagement.id),
      ]);
      const sessions = workspace.sessions;
      for (const session of sessions) {
        await syncNativeSession(engagement.id, session, scope, status);
      }
      const researchSessionBusy = (sessionId: string) => Array.from(researchPending.current.values())
        .some((entry) => entry.session.id === sessionId);
      for (const intercept of research.intercepts) {
        if (intercept.state === "paused" || resolvedIntercepts.current.has(intercept.transactionId)) continue;
        const session = sessions.find((item) => item.id === intercept.sessionId);
        if (!session || session.deviceOwner !== deviceId) continue;
        const decision = intercept.state === "forwarded" ? "forward" : "drop";
        try {
          await workbenchBrowser.decideProxyIntercept(engagement.id, session.id, intercept.transactionId, decision, decision === "forward" ? {
            method: intercept.editedMethod,
            url: intercept.editedUrl,
            headers: intercept.editedHeaders.filter(([name, value]) => !/authorization|cookie|csrf|xsrf|api[-_]?key|token/i.test(name) && !value.startsWith("<redacted:")),
          } : undefined);
          resolvedIntercepts.current.add(intercept.transactionId);
        } catch (caught) {
          if (!/no longer paused|expired/i.test(errorMessage(caught))) {
            void logCaughtDiagnostic("interface.security_browser.intercept_delivery_failed", "A durable intercept decision could not reach the native proxy and will be retried.", caught, "browser-automation-worker");
          } else {
            resolvedIntercepts.current.add(intercept.transactionId);
          }
        }
      }
      for (const [key, receipt] of researchReceipts.current) {
        const { entry } = receipt;
        const exists = entry.kind === "repeater"
          ? research.repeaterTabs.some((item) => item.id === entry.tab.id)
          : research.crawlJobs.some((item) => item.id === entry.crawl.id);
        if (entry.projectId === engagement.id && !exists) researchReceipts.current.delete(key);
      }
      for (const durableTab of research.repeaterTabs) {
        const key = receiptKey("repeater", durableTab.id);
        const receipt = researchReceipts.current.get(key);
        if (receipt?.entry.kind === "repeater") {
          if (durableTab.state === "running" && durableTab.requestCount <= receipt.entry.tab.requestCount) {
            if (receipt.saving || receipt.saved) continue;
            receipt.entry.tab = durableTab;
            await saveResearchReceipt(receipt);
            continue;
          }
          researchReceipts.current.delete(key);
        }
        if (researchSessionBusy(durableTab.sessionId)) continue;
        const session = sessions.find((item) => item.id === durableTab.sessionId);
        if (!session || session.deviceOwner !== deviceId) continue;
        const nativeTab = session.tabs.find((item) => item.id === session.activeTabId) ?? session.tabs[0];
        if (!nativeTab?.url) continue;
        let tab = durableTab;
        if (tab.state === "running") {
          await currentApi.transitionSecurityBrowserRepeaterTab(
            tab,
            "fail",
            "desktop-browser-worker",
            "The desktop restarted before the request receipt was saved. Retry explicitly to avoid an ambiguous duplicate request.",
          ).catch((caught) => {
            void logCaughtDiagnostic("interface.security_browser.repeater_recovery_failed", "An interrupted Repeater request could not be moved to its durable failed state.", caught, "browser-automation-worker");
          });
          continue;
        }
        if (tab.state !== "queued") continue;
        try {
          tab = await currentApi.transitionSecurityBrowserRepeaterTab(tab, "start", "desktop-browser-worker");
          const actionId = `research-repeater-${tab.id}-${tab.requestCount}`;
          researchPending.current.set(actionId, { kind: "repeater", projectId: engagement.id, session, tab });
          await workbenchBrowser.executeAction(nativeTab.id, engagement.id, {
            actionId,
            kind: "research_request",
            locator: {},
            arguments: {
              method: tab.method,
              url: tab.url,
              headers: Object.fromEntries(tab.headers),
              body: tab.bodyTemplate,
            },
            pageUrl: nativeTab.url,
          });
        } catch (caught) {
          researchPending.current.forEach((entry, id) => { if (entry.kind === "repeater" && entry.tab.id === tab.id) researchPending.current.delete(id); });
          await currentApi.transitionSecurityBrowserRepeaterTab(tab, "fail", "desktop-browser-worker", errorMessage(caught)).catch((transitionError) => {
            void logCaughtDiagnostic("interface.security_browser.repeater_failure_persist_failed", "A failed Repeater request could not save its durable terminal state.", transitionError, "browser-automation-worker");
          });
          void logCaughtDiagnostic("interface.security_browser.repeater_execution_failed", "A queued Repeater request could not execute.", caught, "browser-automation-worker");
        }
      }
      if (scope) for (const durableCrawl of research.crawlJobs) {
        if (researchSessionBusy(durableCrawl.sessionId)) continue;
        const session = sessions.find((item) => item.id === durableCrawl.sessionId);
        if (!session || session.deviceOwner !== deviceId) continue;
        const nativeTab = session.tabs.find((item) => item.id === session.activeTabId) ?? session.tabs[0];
        if (!nativeTab?.url) continue;
        const receiptId = receiptKey("crawl", durableCrawl.id);
        let receipt = researchReceipts.current.get(receiptId);
        if (receipt?.entry.kind === "crawl" && (durableCrawl.state === "complete" || durableCrawl.checkpoint > receipt.entry.crawl.checkpoint)) {
          researchReceipts.current.delete(receiptId);
          receipt = undefined;
        }
        if (receipt?.saving || receipt?.saved) continue;
        let crawl = durableCrawl;
        let sending = false;
        try {
          if (crawl.state === "queued") crawl = await currentApi.transitionSecurityBrowserCrawl(crawl, "start", "desktop-browser-worker");
          if (crawl.state !== "running") continue;
          if (receipt?.entry.kind === "crawl") {
            // Save the answer already received before asking for another page.
            receipt.entry.crawl = crawl;
            receipt.entry.scope = scope;
            await saveResearchReceipt(receipt);
            continue;
          }
          const [url, depth] = crawl.frontier[0] ?? [];
          if (!url || crawl.requestsCompleted >= crawl.maxRequests) {
            await currentApi.transitionSecurityBrowserCrawl(crawl, "complete", "desktop-browser-worker", { error: crawl.error });
            continue;
          }
          // Scope can change after a URL was queued, so it is checked again here.
          const decision = evaluateBrowserScope(url, scope);
          if (decision.state === "inactive" || decision.state === "unconfigured") {
            await currentApi.transitionSecurityBrowserCrawl(crawl, "fail", "desktop-browser-worker", { error: `Crawl stopped before its next request. ${decision.detail}` });
            continue;
          }
          const refusedByScope = decision.state === "unknown" && !await coreAllowsUrl(currentApi, engagement.id, url);
          const isOutside = (candidate: string) => (refusedByScope && candidate === url) || evaluateBrowserScope(candidate, scope).state === "out_of_scope";
          const skipped = crawl.frontier.filter(([candidate]) => isOutside(candidate));
          if (skipped.length) {
            const frontier = crawl.frontier.filter(([candidate]) => !isOutside(candidate));
            const example = skipped[0][0].slice(0, 500);
            await currentApi.transitionSecurityBrowserCrawl(crawl, frontier.length ? "progress" : "complete", "desktop-browser-worker", {
              checkpoint: crawl.checkpoint + 1,
              frontier,
              error: skipped.length === 1
                ? `Skipped 1 URL outside Project scope: ${example}`
                : `Skipped ${skipped.length} URLs outside Project scope, including ${example}`,
            });
            continue;
          }
          const actionId = `research-crawl-${crawl.id}-${crawl.checkpoint}`;
          researchPending.current.set(actionId, { kind: "crawl", projectId: engagement.id, session, crawl, url, depth, scope });
          sending = true;
          await workbenchBrowser.executeAction(nativeTab.id, engagement.id, {
            actionId,
            kind: "research_request",
            locator: {},
            arguments: { method: "GET", url, headers: {}, body: "" },
            pageUrl: nativeTab.url,
          });
        } catch (caught) {
          if (!sending && !refusedByCore(caught)) {
            // Nothing was requested; the next poll reads the crawl again.
            void logCaughtDiagnostic("interface.security_browser.crawl_step_retry", "A crawl step could not reach Core yet; it will be retried.", caught, "browser-automation-worker");
            continue;
          }
          researchPending.current.forEach((entry, id) => { if (entry.kind === "crawl" && entry.crawl.id === crawl.id) researchPending.current.delete(id); });
          await currentApi.transitionSecurityBrowserCrawl(crawl, "fail", "desktop-browser-worker", { error: errorMessage(caught) }).catch((transitionError) => {
            void logCaughtDiagnostic("interface.security_browser.crawl_failure_persist_failed", "A failed crawl request could not save its durable terminal state.", transitionError, "browser-automation-worker");
          });
          void logCaughtDiagnostic("interface.security_browser.crawl_execution_failed", "A bounded crawl request could not execute.", caught, "browser-automation-worker");
        }
      }
      for (const lease of status.leases) {
        const previous = observedLeaseStates.current.get(lease.id);
        observedLeaseStates.current.set(lease.id, lease.status);
        if (previous === "active" && lease.status !== "active") {
          await workbenchBrowser.stopProxy(engagement.id, lease.sessionId).catch(() => {
            // diagnostic-expected: lease revocation cleanup is idempotent when no native proxy handle remains.
            return undefined;
          });
          forgetNativeProxy(lease.sessionId);
        }
      }
      for (const command of status.commands.filter((item) => item.status === "queued")) {
        if (claimedIds.current.has(command.id)) continue;
        claimedIds.current.add(command.id);
        try {
          const claimed = await currentApi.claimSecurityBrowserCommand(command.id, deviceId);
          if (claimed.status !== "claimed" || claimed.claimedByDeviceId !== deviceId || !claimed.claimToken) {
            claimedIds.current.delete(command.id);
            continue;
          }
          const entry = { command: claimed, claimToken: claimed.claimToken } satisfies CommandEntry;
          pending.current.set(command.id, entry);
          const args = claimed.arguments ?? {};
          const session = sessions.find((item) => item.id === claimed.sessionId);
          const tab = session?.tabs.find((item) => item.id === claimed.tabId);
          const expectedPageUrl = claimed.expectedPageUrl
            ?? (typeof args.page_url === "string" ? args.page_url : tab?.url);
          if (!tab && claimed.kind !== "proxy.observe") {
            throw new Error("The leased browser tab is not present in durable desktop state; the command was not executed.");
          }
          if (claimed.kind === "proxy.observe") {
            queueReceipt({
              entry,
              state: "complete",
              result: {
                session_id: claimed.sessionId,
                captured_exchange_count: workspace.traffic.filter((item) => item.sessionId === claimed.sessionId).length,
                active_rule_count: status.rules.filter((item) => item.sessionId === claimed.sessionId && item.enabled).length,
              },
            });
          } else if (claimed.kind === "proxy.configure") {
            const upstream = args.upstream_proxy;
            if (upstream !== null && upstream !== undefined && typeof upstream !== "object") {
              throw new Error("proxy.configure upstream_proxy must be an object or null");
            }
            queueReceipt({
              entry,
              state: "complete",
              result: {
                status: "accepted",
                note: "The durable proxy configuration is applied by the desktop session worker; secrets remain credential references.",
              },
            });
          } else if ((claimed.kind === "browser.control" && args.action === "wait") || (claimed.kind === "browser.interact" && args.operation === "wait")) {
            const waitMs = Math.min(MAX_WAIT_MS, Math.max(50, Number(args.milliseconds ?? args.duration_ms ?? 500)) || 500);
            window.setTimeout(() => queueReceipt({ entry, state: "complete", result: { action: "wait", waited_ms: waitMs } }), waitMs);
          } else if (!expectedPageUrl && claimed.kind !== "browser.control") {
            throw new Error("The native browser command requires an exact current page URL.");
          } else {
            await workbenchBrowser.executeAutomationCommand(claimed.tabId, engagement.id, {
              commandId: claimed.id,
              kind: claimed.kind,
              locator: locatorArguments(args),
              arguments: args,
              pageUrl: expectedPageUrl,
            });
            if (claimed.kind === "browser.control") {
              queueReceipt({ entry, state: "complete", result: { action: args.action ?? "control" } });
            }
          }
        } catch (caught) {
          const entry = pending.current.get(command.id);
          if (entry) fail(entry, caught);
          else claimedIds.current.delete(command.id);
          void logCaughtDiagnostic(
            "interface.security_browser.automation_execution_failed",
            "A claimed autonomous browser command could not execute.",
            caught,
            "browser-automation-worker",
          );
        }
      }
    };

    const process = async () => {
      if (disposed || handling) return;
      handling = true;
      try {
        await flushReceipts();
        const currentApi = apiRef.current;
        if (!currentApi) return;
        for (const engagement of engagementsRef.current) {
          if (disposed) return;
          try {
            await processProject(engagement, currentApi);
          } catch (caught) {
            // One project's failed read never holds back the others.
            void logCaughtDiagnostic(
              "interface.security_browser.automation_poll_failed",
              "Browser work could not be synchronized for one Project; it is read again on the next poll.",
              caught,
              "browser-automation-worker",
            );
          }
        }
      } finally {
        handling = false;
      }
    };

    void desktopDeviceId().then((value) => {
      deviceId = value;
      return process();
    }).catch((caught) => {
      void logCaughtDiagnostic("interface.security_browser.device_identity_unavailable", "The desktop browser identity could not be loaded.", caught, "browser-automation-worker");
    });
    const timer = window.setInterval(() => void process(), 1500);
    return () => {
      disposed = true;
      clearBrowserInterceptListenerReady();
      window.clearInterval(timer);
      stops.forEach((stop) => stop());
    };
  }, [api, workspaceState]);

  return null;
}
