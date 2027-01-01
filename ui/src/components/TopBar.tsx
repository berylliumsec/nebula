import {
  Check,
  ChevronLeft,
  Search,
  Compass,
  Copy,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  RefreshCw,
  ShieldAlert,
  Wifi,
  WifiOff,
  X,
} from "lucide-react";
import { useCompactLayout } from "../hooks/useCompactLayout";
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { isProjectRuntimeUnavailable } from "../api/projectRuntime";
import { sameJson, startVisiblePoll } from "../api/visiblePoll";
import { logCaughtDiagnostic } from "../diagnostics";
import { navigationItemForPath } from "../navigation";
import { useWorkspace } from "../state/WorkspaceContext";
import type { ContainerTerminalPublicIpStatus } from "../api/types";
import { copySelectionText } from "./selection";
import { createPortal } from "react-dom";
import { ModalSurface } from "./DialogSystem";
import { useOptionalGuides } from "../guides/GuideProvider";
import { projectSurface } from "../resourceRoutes";
import { NebulaAssistantLauncherButton } from "./NebulaAssistantLauncher";
import { QuietLensHorizontalContour } from "./QuietLensHorizontalContour";

interface TopBarProps {
  activityOpen: boolean;
  approvalsCount: number;
  onToggleActivity: () => void;
  onToggleSidebar: () => void;
  onOpenPalette: () => void;
  setToolbarHost: (element: HTMLDivElement | null) => void;
  setWorkbenchMoreHost?: (element: HTMLDivElement | null) => void;
  setTrailingToolbarHost?: (element: HTMLDivElement | null) => void;
  sidebarCollapsed: boolean;
  variant?: "standard" | "zero";
  lensOpen?: boolean;
  onToggleLens?: () => void;
  onRevealLens?: () => void;
  onLeaveLens?: () => void;
}

// Hover reveals the Quiet Lens top menu only where the open bar leaves its
// handle reachable. Elsewhere a pointer opens it by click, and focus reveals it
// only for keyboard focus: revealing on a pointer's focus would cover the handle
// before the click lands. This matches the side handle.
const QUIET_LENS_HOVER_QUERY = "(min-width: 761px) and (hover: hover) and (pointer: fine)";

// Phone-width layouts hide the handle once the menu opens. The browser then
// drops focus from it; that is not the operator leaving the menu.
function handleHidSelf(target: EventTarget): boolean {
  return target instanceof HTMLElement && target.classList.contains("quiet-lens-top-handle") && getComputedStyle(target).display === "none";
}

export function TopBar({
  activityOpen,
  approvalsCount,
  onToggleActivity,
  onToggleSidebar,
  onOpenPalette,
  setToolbarHost,
  setWorkbenchMoreHost,
  setTrailingToolbarHost,
  sidebarCollapsed,
  variant = "standard",
  lensOpen = false,
  onToggleLens,
  onRevealLens,
  onLeaveLens,
}: TopBarProps) {
  const location = useLocation();
  const navigate = useNavigate();
  const page = navigationItemForPath(location.pathname);
  const { api, coreError, engagement, reconnect, workspaceState } = useWorkspace();
  const [publicIp, setPublicIp] = useState<ContainerTerminalPublicIpStatus>();
  const [publicIpCopied, setPublicIpCopied] = useState(false);
  const [copyError, setCopyError] = useState("");
  const [addressOpen, setAddressOpen] = useState(false);
  const canRetry = workspaceState === "failed" || workspaceState === "degraded";
  const guides = useOptionalGuides();

  // The address belongs to one project: never show it while the next one loads.
  useEffect(() => { setPublicIp(undefined); setAddressOpen(false); setCopyError(""); setPublicIpCopied(false); }, [engagement?.id]);

  useEffect(() => {
    if (!api || typeof api.engagementContainerTerminalPublicIp !== "function" || !engagement || !["ready", "degraded"].includes(workspaceState)) {
      setPublicIp(undefined);
      return;
    }
    const controller = new AbortController();
    // A background tab does not read the address; it reads again on return.
    startVisiblePoll({
      intervalMs: 15_000,
      signal: controller.signal,
      read: async (signal) => {
        try {
          const status = await api.engagementContainerTerminalPublicIp(engagement.id, signal);
          if (!signal.aborted) setPublicIp((current) => sameJson(current, status) ? current : status);
        } catch (caught) {
          if (!signal.aborted) {
            setPublicIp(undefined);
            // diagnostic-expected: an idle project, or one without a running terminal, has no address to read.
            if (isProjectRuntimeUnavailable(caught) || (caught as {code?: string}).code === "public_ip_unavailable") return;
            void logCaughtDiagnostic(
              "interface.container_terminal.public_ip_load_failed",
              "The terminal container public IP could not be refreshed.",
              caught,
              "container_terminal",
            );
          }
        }
      },
    });
    return () => controller.abort();
  }, [api, engagement, workspaceState]);

  const copyPublicIp = async () => {
    if (!publicIp) return;
    try {
      await copySelectionText(publicIp.address);
      setCopyError("");
      setPublicIpCopied(true);
      globalThis.setTimeout(() => setPublicIpCopied(false), 1_500);
    } catch (error) {
      // diagnostic-expected: copy denial is surfaced with manual recovery guidance.
      setCopyError(error instanceof Error ? error.message : "Select the address and copy it manually.");
    }
  };

  const compact = useCompactLayout();
  const useOverflow = Boolean(setWorkbenchMoreHost) && !compact;
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dismissMore = useCallback(() => {
    setMoreOpen(false);
    triggerRef.current?.focus({ preventScroll: true });
  }, []);
  useEffect(() => {
    // Secondary views render from SessionsPage through a portal. Listen on
    // the shared DOM parent so those buttons and the local tools close alike.
    const group = moreRef.current;
    if (!group || !moreOpen) return;
    const close = (event: MouseEvent) => {
      if (event.target instanceof Element && event.target.closest("#workbench-more button")) dismissMore();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      dismissMore();
    };
    group.addEventListener("click", close);
    group.addEventListener("keydown", escape);
    return () => {
      group.removeEventListener("click", close);
      group.removeEventListener("keydown", escape);
    };
  }, [moreOpen, dismissMore]);
  useEffect(() => {
    if (!lensOpen || !useOverflow) setMoreOpen(false);
  }, [lensOpen, useOverflow]);
  const connection = (
    <button
      className={`connection-chip ${workspaceState}`}
      type="button"
      onClick={canRetry ? reconnect : undefined}
      disabled={!canRetry}
      title={coreError}
      aria-label={canRetry ? `Nebula Core ${workspaceState}. Retry connection` : `Nebula Core ${workspaceState}`}
    >
      {workspaceState === "starting" ? (
        <RefreshCw className="spin" size={14} aria-hidden="true" />
      ) : workspaceState === "ready" ? (
        <Wifi size={14} aria-hidden="true" />
      ) : (
        <WifiOff size={14} aria-hidden="true" />
      )}
      <span>{workspaceState === "degraded" ? "Limited" : workspaceState}</span>
    </button>
  );
  const networkAddress = (
    <button className={`top-bar-public-ip${publicIp?.stale ? " stale" : ""}`} type="button" disabled={!publicIp} onClick={() => { setCopyError(""); setPublicIpCopied(false); setAddressOpen(true); }} aria-haspopup="dialog" title={publicIp ? `Terminal container public IP ${publicIp.address} · observed ${new Date(publicIp.observedAt).toLocaleString()}` : "Start a terminal to observe its container public IP"} aria-label={publicIp ? `Terminal container public IP ${publicIp.address}. Show details` : "Terminal container public IP unavailable"}>
      <span>{useOverflow ? "Terminal IP" : "IP"}</span><code>{publicIp?.address ?? "—"}</code>{publicIp && (publicIpCopied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />)}
    </button>
  );
  const guideButton = guides && <button className="command-trigger guides-trigger" type="button" data-guide="guides-button" onClick={guides.openHub} aria-haspopup="dialog" aria-expanded={guides.hubOpen} aria-label="Guides" title="Interactive guides">
    <Compass size={15} aria-hidden="true" />
    <span>Guides</span>
  </button>;

  return (
    <><header className={`top-bar${variant === "zero" ? " zero-status-band" : ""}`} data-shell="shared" data-lens-open={lensOpen ? "true" : "false"} onMouseLeave={(event) => { if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return; if (event.currentTarget.contains(document.activeElement)) return; if (window.matchMedia(QUIET_LENS_HOVER_QUERY).matches) onLeaveLens?.(); }} onBlur={(event) => { if (handleHidSelf(event.target)) return; if (window.matchMedia("(hover: hover) and (pointer: fine)").matches && !event.currentTarget.contains(event.relatedTarget)) onLeaveLens?.(); }}>
      {onToggleLens && <button className="quiet-lens-handle quiet-lens-top-handle" type="button" aria-label="Open top menu" aria-expanded={lensOpen} title="Open top menu" onMouseEnter={() => { if (window.matchMedia(QUIET_LENS_HOVER_QUERY).matches) onRevealLens?.(); }} onFocus={(event) => { if (event.currentTarget.matches(":focus-visible")) onRevealLens?.(); }} onClick={onToggleLens}>
        <QuietLensHorizontalContour />
      </button>}
      <div className="top-bar-leading">
        {/* Phones reach these pages from the Workbench More tab; this is the way back. */}
        <button className="button quiet top-bar-back" type="button" aria-label="Workbench" title="Back to Workbench" onClick={() => navigate(engagement ? projectSurface(engagement.id, "workbench") : "/")}>
          <ChevronLeft size={20} aria-hidden="true" /><span>Workbench</span>
        </button>
        <button
          className="icon-button toolbar-button"
          type="button"
          onClick={onToggleSidebar}
          aria-label={sidebarCollapsed ? "Show sidebar" : "Hide sidebar"}
          aria-expanded={!sidebarCollapsed}
          title={`${sidebarCollapsed ? "Show" : "Hide"} sidebar (⌥⌘S)`}
        >
          {sidebarCollapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
        </button>
        <div className="top-bar-title">
          <span>Project</span>
          <span aria-hidden="true">/</span>
          <strong>{page.label}</strong>
        </div>
      </div>
      <div className="top-bar-page-actions" ref={setToolbarHost} role="group" aria-label={`${page.label} actions`} />
      <div className="top-bar-actions">
        {(!useOverflow || workspaceState !== "ready") && connection}
        {useOverflow ? <div className="lens-more" ref={moreRef} onBlur={event => {
          if (!event.currentTarget.contains(event.relatedTarget)) setMoreOpen(false);
        }} onMouseDown={event => {
          if (event.target instanceof Element && event.target.closest("button")) event.preventDefault();
        }}>
          <button type="button" className="lens-more-trigger" aria-label="More" title="More" aria-expanded={moreOpen} aria-controls="workbench-more" ref={triggerRef}
            onClick={event => { event.currentTarget.focus(); setMoreOpen(!moreOpen); }}>
            <MoreHorizontal size={26} aria-hidden="true" />
          </button>
          <div hidden={!moreOpen} id="workbench-more" role="group" aria-label="More Workbench tools">
            <div className="lens-more-views" ref={setWorkbenchMoreHost} />
            {guideButton}
            {networkAddress}
            {workspaceState === "ready" && connection}
          </div>
        </div> : <>{networkAddress}{guideButton}</>}
        <NebulaAssistantLauncherButton />
        <button className="command-trigger search-trigger" type="button" data-guide="command-palette" onClick={onOpenPalette}
          aria-label="Search pages, actions, and settings" aria-haspopup="dialog" title="Search (⌘K or Ctrl+K)">
          <Search size={17} aria-hidden="true" />
          <span>Search</span>
        </button>
        {approvalsCount > 0 && <button
          className={`icon-button approval-trigger${approvalsCount > 0 ? " has-approvals" : ""}`}
          type="button"
          onClick={onToggleActivity}
          aria-expanded={activityOpen}
          aria-controls="activity-center"
          aria-label={`${activityOpen ? "Hide" : "Show"} activity inspector${approvalsCount ? `, ${approvalsCount} pending approval${approvalsCount === 1 ? "" : "s"}` : ""}`}
          title={`${activityOpen ? "Hide" : "Show"} activity inspector (⌥⌘I)`}
        >
          <ShieldAlert size={18} aria-hidden="true" />
          {approvalsCount > 0 && <span className="notification-count" aria-hidden="true">{approvalsCount}</span>}
        </button>}
      </div>
      <div className="top-bar-trailing-actions" ref={setTrailingToolbarHost} role="group" aria-label={`${page.label} primary action`} />
    </header>
    {addressOpen && createPortal(<ModalSurface labelledBy="terminal-address-title" onClose={() => setAddressOpen(false)}>
      <div className="dialog-heading"><h2 id="terminal-address-title">Terminal network address</h2><button className="icon-button subtle" type="button" aria-label="Close network address" onClick={() => setAddressOpen(false)}><X size={18} aria-hidden="true" /></button></div>
      <p>The observed address belongs to the terminal container, not this browser device.</p>
      {publicIp ? <><label>Public IP address<input readOnly value={publicIp.address} onFocus={event => event.currentTarget.select()} /></label><p>{publicIp.stale ? "Last known address" : "Observed"} · {new Date(publicIp.observedAt).toLocaleString()}</p><button className="button secondary" type="button" onClick={() => void copyPublicIp()}><Copy size={16} aria-hidden="true" /> Copy address</button></> : <p role="status">The address is no longer available. Saved work is unchanged.</p>}
      {publicIpCopied && <p role="status">Address copied.</p>}
      {copyError && <p role="alert">{copyError}. Select the address above and copy it manually.</p>}
    </ModalSurface>, document.body)}
    </>
  );
}
