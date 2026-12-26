import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { ChevronRight, Command, Compass, FileSearch, PanelLeft, PanelRight, Search, SlidersHorizontal, X } from "lucide-react";
import { useNavigate } from "react-router-dom";
import type { ApiClient } from "../api/client";
import type { ActionDescriptor, SearchResponse, SearchResult } from "../api/types";
import { navigationItems } from "../navigation";
import { resourcePath } from "../resourceRoutes";
import { logCaughtDiagnostic } from "../diagnostics";
import { settingCatalog, settingCatalogText, type SettingCatalogEntry } from "../settingsCatalog";
import type { ContextualCommand } from "../state/ChromeContext";
import { useOptionalGuides } from "../guides/GuideProvider";
import { shortcutHint } from "./shortcutLabel";

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  onToggleActivity: () => void;
  onToggleSidebar: () => void;
  onOpenSetting: (entry: SettingCatalogEntry, returnFocus: HTMLElement | null) => void;
  contextualCommands?: ContextualCommand[];
  api?: ApiClient;
  activeProjectId?: string;
}

interface PaletteAction {
  id: string;
  label: string;
  description: string;
  icon: typeof Command;
  keywords: string;
  shortcut?: string;
  meta?: string;
  kind?: "command" | "setting";
  resource?: SearchResult;
  disabled?: boolean;
  run: () => void;
}

const FOCUSABLE = [
  "button:not([disabled])",
  "input:not([disabled])",
  "[href]",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

const NO_CONTEXTUAL_COMMANDS: ContextualCommand[] = [];

export function CommandPalette({ open, onClose, onToggleActivity, onToggleSidebar, onOpenSetting, contextualCommands = NO_CONTEXTUAL_COMMANDS, api, activeProjectId }: CommandPaletteProps) {
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState<string>();
  const keyboardSelection = useRef(false);
  const [scope, setScope] = useState<"active" | "all">("active");
  const [resourceSearch, setResourceSearch] = useState<{
    api: ApiClient;
    term: string;
    projectId?: string;
    scope: "active" | "all";
    response: SearchResponse | null;
  }>();
  const [actionResult, setActionResult] = useState<SearchResult>();
  const inputRef = useRef<HTMLInputElement>(null);
  const backdropRef = useRef<HTMLDivElement>(null);
  const paletteRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const guides = useOptionalGuides();

  const actions = useMemo<PaletteAction[]>(
    () => [
      ...navigationItems.map((item) => ({
        id: item.commandId,
        label: `Go to ${item.label}`,
        description: item.description,
        icon: item.icon,
        keywords: `${item.label} ${item.legacyLabel ?? ""} ${item.aliases.join(" ")} ${item.description}`,
        shortcut: item.shortcut,
        run: () => navigate(item.path),
      })),
      ...(guides ? [{
        id: "guides.open",
        label: "Open guides",
        description: "Interactive walkthroughs that take you to each feature",
        icon: Compass,
        keywords: "guides help tour walkthrough how to learn tutorial",
        run: guides.openHub,
      }, ...guides.guides.map(guide => ({
        id: `guide:${guide.id}`,
        label: `Guide: ${guide.title}`,
        description: guide.summary,
        icon: Compass,
        keywords: `guide help how ${guide.keywords} ${guide.summary}`,
        meta: `${guide.steps.length} step${guide.steps.length === 1 ? "" : "s"}`,
        run: () => guides.start(guide.id),
      }))] : []),
      ...settingCatalog.map((entry) => ({
        id: entry.id,
        label: entry.label,
        description: entry.description,
        icon: SlidersHorizontal,
        keywords: settingCatalogText(entry),
        meta: `${entry.category} · ${entry.scope}`,
        kind: "setting" as const,
        run: () => onOpenSetting(entry, returnFocusRef.current),
      })),
      {
        id: "sidebar",
        label: "Toggle sidebar",
        description: "Show or hide workspace navigation",
        icon: PanelLeft,
        keywords: "sidebar navigation hide show",
        run: onToggleSidebar,
      },
      {
        id: "activity",
        label: "Toggle activity inspector",
        description: "Show run events and approval requests",
        icon: PanelRight,
        keywords: "activity approvals inspector drawer panel",
        run: onToggleActivity,
      },
      ...contextualCommands.map((command) => ({
        ...command,
        icon: Command,
        keywords: `${command.keywords ?? ""} editor code`,
      })),
    ],
    [contextualCommands, guides, navigate, onOpenSetting, onToggleActivity, onToggleSidebar],
  );

  const term = query.trim();
  const currentSearch = resourceSearch && resourceSearch.api === api && resourceSearch.term === term
    && resourceSearch.projectId === activeProjectId && resourceSearch.scope === scope ? resourceSearch : undefined;
  const searching = Boolean(api && term.length >= 2 && !currentSearch);
  const response = currentSearch?.response;

  const results = useMemo(() => {
    const needle = term.toLowerCase();
    if (!needle) return actions;
    const terms = needle.split(/\s+/).filter(Boolean);
    const local = actions
      .filter((action) => {
        const haystack = `${action.label} ${action.keywords}`.toLowerCase();
        return terms.every((term) => haystack.includes(term));
      })
      .sort((left, right) => {
        const leftLabel = left.label.toLowerCase();
        const rightLabel = right.label.toLowerCase();
        const leftScore = leftLabel.startsWith(needle) ? 0 : left.kind === "setting" ? 1 : 2;
        const rightScore = rightLabel.startsWith(needle) ? 0 : right.kind === "setting" ? 1 : 2;
        return leftScore - rightScore;
      });
    const resources: PaletteAction[] = (response?.items ?? []).map((result) => ({
      id: `resource:${result.ref.projectId}:${result.ref.kind}:${result.ref.id}`,
      label: result.label,
      description: result.description || result.snippet || result.breadcrumb,
      icon: FileSearch,
      keywords: `${result.label} ${result.description} ${result.snippet}`,
      meta: `${result.project} · ${result.breadcrumb}`,
      resource: result,
      run: () => navigate(resourcePath(result.ref.projectId, result.ref.kind, result.ref.id)),
    }));
    const fileSearch: PaletteAction[] = activeProjectId && needle.length >= 2 ? [{
      id: "workspace-file-search",
      label: `Search project files for “${term}”`,
      description: "Run the bounded workspace-content search in Code",
      icon: FileSearch,
      keywords: term,
      meta: "Current project · Files",
      run: () => {
        const parameters = new URLSearchParams({ view: "code", workspaceSearch: term });
        navigate(`/projects/${encodeURIComponent(activeProjectId)}/workbench?${parameters}`);
      },
    }] : [];
    return [...resources, ...fileSearch, ...local];
  }, [actions, activeProjectId, navigate, response, term]);

  const selected = Math.max(0, results.findIndex((action) => action.id === selectedId));

  useEffect(() => {
    if (!open || !api || term.length < 2) return;
    const controller = new AbortController();
    const settle = (response: SearchResponse | null) => {
      if (!controller.signal.aborted) setResourceSearch({ api, term, projectId: activeProjectId, scope, response });
    };
    const timer = window.setTimeout(() => {
      void api.searchResources({ query: term, activeProject: activeProjectId, scope }, controller.signal)
        .then(settle)
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          void logCaughtDiagnostic("interface.omnibox.search_failed", "Federated omnibox search could not reach Core.", error, "omnibox");
          settle(null);
        });
    }, 160);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [activeProjectId, api, open, scope, term]);

  useLayoutEffect(() => {
    const backdrop = backdropRef.current;
    const viewport = window.visualViewport;
    if (!open || !backdrop || !viewport) return;
    const fit = () => {
      backdrop.style.setProperty("--palette-viewport-height", `${viewport.height}px`);
      backdrop.style.setProperty("--palette-viewport-top", `${viewport.offsetTop}px`);
    };
    fit();
    viewport.addEventListener("resize", fit);
    viewport.addEventListener("scroll", fit);
    return () => {
      viewport.removeEventListener("resize", fit);
      viewport.removeEventListener("scroll", fit);
    };
  }, [open]);

  useLayoutEffect(() => {
    if (open && keyboardSelection.current) {
      listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest" });
    }
  }, [open, results, selectedId]);

  useEffect(() => {
    if (open) {
      returnFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setQuery("");
      setSelectedId(undefined);
      keyboardSelection.current = false;
      setResourceSearch(undefined);
      setScope("active");
      setActionResult(undefined);
      const frame = requestAnimationFrame(() => inputRef.current?.focus({ preventScroll: true }));
      return () => {
        cancelAnimationFrame(frame);
        returnFocusRef.current?.focus();
      };
    }
  }, [open]);

  if (!open) return null;

  const execute = (action: PaletteAction | undefined) => {
    if (!action || action.disabled) return;
    action.run();
    onClose();
  };

  const optionId = (action: PaletteAction) => `palette-option-${encodeURIComponent(action.id)}`;
  const moveSelection = (next: number) => {
    const action = results[next];
    if (!action) return;
    keyboardSelection.current = true;
    setSelectedId(action.id);
  };

  const changeScope = (next: typeof scope) => {
    if (next === scope) return;
    setScope(next);
    setResourceSearch(undefined);
    setActionResult(undefined);
  };

  const trapFocus = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      onClose();
      return;
    }
    if (event.key !== "Tab") return;
    const items = [...(paletteRef.current?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? [])];
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  return (
    <div ref={backdropRef} className="palette-backdrop" role="presentation" onMouseDown={onClose}>
      <div
        ref={paletteRef}
        className="command-palette"
        data-guide="palette"
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        onKeyDown={trapFocus}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="palette-search">
          <Search size={19} aria-hidden="true" />
          <input
            ref={inputRef}
            aria-label="Search pages, actions, and settings"
            aria-controls="palette-results"
            aria-activedescendant={results[selected] ? optionId(results[selected]) : undefined}
            value={query}
            onChange={(event) => {
              const next = event.target.value;
              setQuery(next);
              if (next.trim() !== term) setResourceSearch(undefined);
              setSelectedId(undefined);
              keyboardSelection.current = false;
              setActionResult(undefined);
              if (listRef.current) listRef.current.scrollTop = 0;
            }}
            placeholder="Search Nebula"
            onKeyDown={(event) => {
              if (event.key === "ArrowDown") {
                event.preventDefault();
                moveSelection(Math.min(selected + 1, results.length - 1));
              }
              if (event.key === "ArrowUp") {
                event.preventDefault();
                moveSelection(Math.max(selected - 1, 0));
              }
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                execute(results[selected]);
              }
              if (event.key === "ArrowRight" && results[selected]?.resource) {
                event.preventDefault();
                setActionResult(results[selected].resource);
              }
            }}
          />
          <button type="button" className="icon-button subtle quiet-icon-action" onClick={onClose} aria-label="Close search" title="Close search (Esc)">
            <X size={17} aria-hidden="true" />
          </button>
        </div>
        <div className="palette-scope" aria-label="Search scope">
          <button type="button" aria-pressed={scope === "active"} onClick={() => changeScope("active")}>Current project</button>
          <button type="button" aria-pressed={scope === "all"} onClick={() => changeScope("all")}>All projects</button>
        </div>
        {actionResult && <div className="palette-action-menu" role="menu" aria-label={`Actions for ${actionResult.label}`}>
          <header><strong>{actionResult.label}</strong><button type="button" onClick={() => setActionResult(undefined)}>Back</button></header>
          {actionResult.actions.map((descriptor: ActionDescriptor) => <button
            key={descriptor.id}
            type="button"
            role="menuitem"
            disabled={!descriptor.available || descriptor.id !== "open"}
            title={descriptor.disabledReason ?? (descriptor.id === "open" ? undefined : "Open the resource to use this action in context.")}
            onClick={() => execute(results.find((item) => item.resource === actionResult))}
          >{descriptor.id.replaceAll("_", " ")}<small>{descriptor.authority}</small></button>)}
        </div>}
        <div ref={listRef} id="palette-results" className="palette-results" role="listbox" aria-label="Commands">
          {results.map((action, index) => {
            const Icon = action.icon;
            return (
              <button
                key={action.id}
                id={optionId(action)}
                type="button"
                role="option"
                aria-selected={selected === index}
                disabled={action.disabled}
                onPointerMove={(event) => {
                  if (event.pointerType !== "mouse") return;
                  keyboardSelection.current = false;
                  setSelectedId(action.id);
                }}
                onClick={() => execute(action)}
              >
                <span className="palette-icon">
                  <Icon size={17} aria-hidden="true" />
                </span>
                <span>
                  <strong>{action.label}</strong>
                  <small>{action.description}</small>
                  {action.meta && <em className="palette-result-meta">{action.meta}</em>}
                </span>
                {shortcutHint(action.shortcut) && <kbd>{shortcutHint(action.shortcut)}</kbd>}
                {action.resource && <ChevronRight size={17} aria-label="Show actions" />}
              </button>
            );
          })}
          {searching && <p className="palette-empty" role="status">Searching Nebula…</p>}
          {response === null && <p className="palette-empty" role="status">Core search is offline. Pages, settings, and local actions are still available.</p>}
          {response?.partialIndex && <p className="palette-empty" role="status">Search index was refreshed; results are current.</p>}
          {results.length === 0 && !searching && response !== null && <p className="palette-empty">No results. The item may have moved or been deleted.</p>}
        </div>
        <footer>
          <span><kbd>↑</kbd><kbd>↓</kbd> Navigate</span>
          <span><kbd>↵</kbd> Open</span>
          <span><kbd>→</kbd> Actions</span>
        </footer>
      </div>
    </div>
  );
}
