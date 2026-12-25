import { cursorMatchingBracket, defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { bracketMatching, foldGutter, foldKeymap, indentOnInput, StreamLanguage, indentUnit, syntaxHighlighting, type LanguageSupport } from "@codemirror/language";
import { Compartment, EditorSelection, EditorState, type Extension } from "@codemirror/state";
import { crosshairCursor, dropCursor, EditorView, GutterMarker, gutter, highlightActiveLine, highlightActiveLineGutter, highlightSpecialChars, keymap, lineNumbers, rectangularSelection } from "@codemirror/view";
import { useEffect, useRef } from "react";
import { autocompletion, closeBrackets, closeBracketsKeymap, completionKeymap, type CompletionContext, type CompletionResult } from "@codemirror/autocomplete";
import { gotoLine, highlightSelectionMatches, openSearchPanel, search, searchKeymap } from "@codemirror/search";
import { openLintPanel } from "@codemirror/lint";
import { bracketPairColors, indentGuides } from "./editorDecorations";
import { minimap } from "./editorMinimap";
import { stickyScroll } from "./editorStickyScroll";
import { editorText, lineEndings, lineEndingsField, normalizeLineEndings, readLineEndings, setLineEndings } from "./editorLineEndings";
import { nebulaEditorTheme, nebulaHighlightStyle } from "./editorTheme";
import { createLanguageServer, type LanguageServerState } from "../api/languageServer";
import { findReferences, formatDocument, jumpToDefinition, renameSymbol } from "@codemirror/lsp-client";
import { useOptionalSelectionActions } from "./selection/SelectionActionsProvider";
import type { PresentSelectionInput } from "./selection/selectionActions";

export interface EditorViewport {
  anchor: number;
  head: number;
  top: number;
  left: number;
}

interface CodeMirrorSurfaceProps {
  active: boolean;
  ariaLabel?: string;
  filePath: string;
  fontSize?: 12 | 13 | 14 | 16;
  onChange(value: string): void;
  onCursorChange(line: number, column: number): void;
  onFocus?(): void;
  onSave(): void;
  onSelectionChange?(text: string, from: number, to: number): void;
  completionSource?(context: CompletionContext): Promise<CompletionResult | null>;
  findRequest?: number;
  problemsRequest?: number;
  formatRequest?: number;
  definitionRequest?: number;
  referencesRequest?: number;
  renameRequest?: number;
  reveal?: { line: number; column: number; request: number };
  saveKey?: string;
  tabSize?: 2 | 4;
  value: string;
  wordWrap?: boolean;
  initialViewport?: EditorViewport;
  onStoreViewport?(state: EditorViewport): void;
  languageServer?: { apiBaseUrl: string; engagementId: string; token?: string; onState(state: LanguageServerState): void };
  breakpointLines?: number[];
  onToggleBreakpoint?(line: number): void;
  /** Lines an agent added or changed, drawn as bars beside the line numbers. */
  changeMarks?: AgentChangeMark[];
  bracketPairColors?: boolean;
  gotoLineRequest?: number;
  indentGuides?: boolean;
  minimap?: boolean;
  stickyScroll?: boolean;
}

class BreakpointMarker extends GutterMarker {
  toDOM(): HTMLElement {
    const marker = document.createElement("span");
    marker.className = "cm-debug-breakpoint";
    marker.setAttribute("aria-hidden", "true");
    return marker;
  }
}

const breakpointMarker = new BreakpointMarker();

export interface AgentChangeMark { start: number; lines: number; kind: "added" | "changed"; title?: string }

const NO_CHANGE_MARKS: AgentChangeMark[] = [];

class AgentChangeMarker extends GutterMarker {
  constructor(readonly kind: AgentChangeMark["kind"], readonly title: string | undefined) { super(); }
  eq(other: GutterMarker): boolean { return other instanceof AgentChangeMarker && other.kind === this.kind && other.title === this.title; }
  toDOM(): HTMLElement {
    const marker = document.createElement("span");
    marker.className = "cm-agent-change";
    marker.dataset.kind = this.kind;
    if (this.title) marker.title = this.title;
    return marker;
  }
}

function agentChangeGutter(marks: AgentChangeMark[]): Extension {
  if (!marks.length) return [];
  const byLine = new Map<number, AgentChangeMarker>();
  for (const mark of marks) {
    const marker = new AgentChangeMarker(mark.kind, mark.title);
    for (let line = mark.start; line < mark.start + Math.max(mark.lines, 1); line += 1) if (!byLine.has(line)) byLine.set(line, marker);
  }
  return gutter({
    class: "cm-agent-change-gutter",
    lineMarker: (view, line) => byLine.get(view.state.doc.lineAt(line.from).number) ?? null,
  });
}

function breakpointGutter(lines: number[], onToggle?: (line: number) => void): Extension {
  const selected = new Set(lines);
  return gutter({
    class: "cm-debug-gutter",
    lineMarker: (view, line) => selected.has(view.state.doc.lineAt(line.from).number) ? breakpointMarker : null,
    domEventHandlers: {
      mousedown: (view, line, event) => {
        if ((event as MouseEvent).button !== 0 || !onToggle) return false;
        event.preventDefault();
        onToggle(view.state.doc.lineAt(line.from).number);
        return true;
      },
    },
  });
}

export function languageLabelForPath(path: string): string {
  const extension = path.split(".").pop()?.toLowerCase() ?? "";
  return ({
    bash: "Shell", c: "C", cc: "C++", cpp: "C++", css: "CSS", cxx: "C++",
    go: "Go", h: "C header", hpp: "C++ header", htm: "HTML", html: "HTML", java: "Java",
    js: "JavaScript", cjs: "JavaScript", mjs: "JavaScript", jsx: "JavaScript",
    json: "JSON", md: "Markdown", py: "Python", rb: "Ruby", rs: "Rust", sh: "Shell",
    sql: "SQL", toml: "TOML", ts: "TypeScript", tsx: "TypeScript", yaml: "YAML",
    yml: "YAML", zsh: "Shell",
  } as Record<string, string>)[extension] ?? "Plain text";
}

async function languageForPath(path: string): Promise<Extension> {
  const extension = path.split(".").pop()?.toLowerCase() ?? "";
  if (["js", "cjs", "mjs", "jsx", "ts", "tsx"].includes(extension)) {
    const { javascript } = await import("@codemirror/lang-javascript");
    return javascript({ typescript: extension === "ts" || extension === "tsx", jsx: extension === "jsx" || extension === "tsx" });
  }
  if (extension === "py") return (await import("@codemirror/lang-python")).python();
  if (extension === "html" || extension === "htm") return (await import("@codemirror/lang-html")).html();
  if (extension === "css") return (await import("@codemirror/lang-css")).css();
  if (extension === "json") return (await import("@codemirror/lang-json")).json();
  if (extension === "md") return (await import("@codemirror/lang-markdown")).markdown();
  if (extension === "sql") return (await import("@codemirror/lang-sql")).sql();

  let parser: Parameters<typeof StreamLanguage.define>[0] | undefined;
  if (["sh", "bash", "zsh"].includes(extension)) parser = (await import("@codemirror/legacy-modes/mode/shell")).shell;
  else if (extension === "yaml" || extension === "yml") parser = (await import("@codemirror/legacy-modes/mode/yaml")).yaml;
  else if (extension === "toml") parser = (await import("@codemirror/legacy-modes/mode/toml")).toml;
  else if (extension === "go") parser = (await import("@codemirror/legacy-modes/mode/go")).go;
  else if (extension === "rs") parser = (await import("@codemirror/legacy-modes/mode/rust")).rust;
  else if (extension === "java") parser = (await import("@codemirror/legacy-modes/mode/clike")).java;
  else if (extension === "rb") parser = (await import("@codemirror/legacy-modes/mode/ruby")).ruby;
  else if (["c", "h", "cc", "cpp", "cxx", "hpp"].includes(extension)) {
    const clike = await import("@codemirror/legacy-modes/mode/clike");
    parser = ["c", "h"].includes(extension) ? clike.c : clike.cpp;
  }
  return parser ? StreamLanguage.define(parser) : [];
}

export function CodeMirrorSurface({ active, ariaLabel = "Code editor", filePath, fontSize = 13, onChange, onCursorChange, onFocus, onSave, onSelectionChange, completionSource, definitionRequest = 0, findRequest = 0, gotoLineRequest = 0, problemsRequest = 0, formatRequest = 0, referencesRequest = 0, renameRequest = 0, reveal, saveKey = "Mod-s", tabSize = 2, value, wordWrap = false, initialViewport, onStoreViewport, languageServer, breakpointLines = [], onToggleBreakpoint, changeMarks = NO_CHANGE_MARKS, bracketPairColors: colorBrackets = true, indentGuides: showIndentGuides = true, minimap: showMinimap = true, stickyScroll: showStickyScroll = true }: CodeMirrorSurfaceProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | undefined>(undefined);
  const storeViewportRef = useRef(onStoreViewport);
  storeViewportRef.current = onStoreViewport;
  const languageRef = useRef(new Compartment());
  const attributesRef = useRef(new Compartment());
  const keymapRef = useRef(new Compartment());
  const settingsRef = useRef(new Compartment());
  const breakpointRef = useRef(new Compartment());
  const changeMarksRef = useRef(new Compartment());
  const renderRef = useRef(new Compartment());
  const filePathRef = useRef(filePath);
  filePathRef.current = filePath;
  const onChangeRef = useRef(onChange);
  const onCursorChangeRef = useRef(onCursorChange);
  const onSaveRef = useRef(onSave);
  const onSelectionChangeRef = useRef(onSelectionChange);
  const completionSourceRef = useRef(completionSource);
  // React may echo an older onChange value after CodeMirror has accepted more input.
  const pendingLocalValuesRef = useRef<string[]>([]);
  const applyingExternalValueRef = useRef(false);
  const languageServerRef = useRef(languageServer);
  languageServerRef.current = languageServer;
  onChangeRef.current = onChange;
  onCursorChangeRef.current = onCursorChange;
  onSaveRef.current = onSave;
  onSelectionChangeRef.current = onSelectionChange;
  completionSourceRef.current = completionSource;
  const selectionActions = useOptionalSelectionActions();

  useEffect(() => {
    // The editor lives in a shadow root, so the document selection never sees
    // a highlight here. Present CodeMirror's own selection after a pointer or
    // keyboard selection ends, never while typing.
    const host = hostRef.current;
    if (!host || !selectionActions) return;
    let frame: number | undefined;
    const present = () => {
      frame = undefined;
      const view = viewRef.current;
      if (!view || host.closest("[data-nebula-sensitive], [data-selection-actions='off']")) return;
      const range = view.state.selection.main;
      if (range.empty) return;
      let anchorRect: PresentSelectionInput["anchorRect"] = host.getBoundingClientRect();
      try {
        const start = view.coordsAtPos(range.from, 1);
        const end = view.coordsAtPos(range.to, -1);
        if (start && end) anchorRect = { left: Math.min(start.left, end.left), top: start.top, right: Math.max(start.right, end.right), bottom: end.bottom };
      } catch {
        // diagnostic-expected: an unmeasured editor has no text coordinates; anchor to the editor instead.
      }
      const path = filePathRef.current;
      selectionActions.presentSelection({
        text: view.state.sliceDoc(range.from, range.to),
        source: {
          kind: "workspace_file",
          id: path,
          label: path.split("/").pop() || path,
          metadata: host.closest("[data-selection-recipient='butler']") ? { recipient: "butler" } : undefined,
        },
        anchorRect,
      });
    };
    const schedule = () => {
      if (frame !== undefined) cancelAnimationFrame(frame);
      frame = requestAnimationFrame(present);
    };
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.shiftKey || event.key === "Shift" || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "a")) schedule();
    };
    host.addEventListener("pointerup", schedule);
    host.addEventListener("keyup", onKeyUp);
    return () => {
      if (frame !== undefined) cancelAnimationFrame(frame);
      host.removeEventListener("pointerup", schedule);
      host.removeEventListener("keyup", onKeyUp);
    };
  }, [selectionActions]);

  useEffect(() => {
    if (!hostRef.current) return;
    const host = hostRef.current;
    const root = host.shadowRoot ?? host.attachShadow({ mode: "open" });
    root.replaceChildren();
    const boundaryStyle = document.createElement("style");
    boundaryStyle.textContent = `
      :host { display: flex; width: 100%; height: 100%; min-width: 0; min-height: 0; overflow: hidden; }
      .code-mirror-mount { display: flex; min-width: 0; min-height: 0; flex: 1 1 0; overflow: hidden; }
      .code-mirror-mount > .cm-editor { min-width: 0; min-height: 0; flex: 1 1 0; }
    `;
    const mount = document.createElement("div");
    mount.className = "code-mirror-mount";
    root.append(boundaryStyle, mount);
    const lsp = filePath.endsWith(".py") && languageServerRef.current
      ? createLanguageServer(languageServerRef.current.apiBaseUrl, languageServerRef.current.engagementId, languageServerRef.current.token, languageServerRef.current.onState)
      : undefined;
    const documentLength = normalizeLineEndings(value).length;
    const view = new EditorView({
      parent: mount,
      root,
      state: EditorState.create({
        doc: value,
        selection: initialViewport ? EditorSelection.single(Math.min(initialViewport.anchor, documentLength), Math.min(initialViewport.head, documentLength)) : undefined,
        extensions: [
          // Do not use basicSetup/drawSelection here. Its synthetic cursor layer is
          // positioned on the wrong line by macOS WKWebView after Enter key updates.
          // The native contenteditable caret stays coupled to the browser selection.
          lineNumbers(),
          changeMarksRef.current.of(agentChangeGutter(changeMarks)),
          breakpointRef.current.of(breakpointGutter(breakpointLines, onToggleBreakpoint)),
          foldGutter(),
          highlightActiveLineGutter(),
          highlightSpecialChars(),
          history(),
          lineEndings(value),
          dropCursor(),
          rectangularSelection(),
          crosshairCursor(),
          indentOnInput(),
          syntaxHighlighting(nebulaHighlightStyle, { fallback: true }),
          bracketMatching(),
          closeBrackets(),
          highlightSelectionMatches(),
          highlightActiveLine(),
          EditorState.allowMultipleSelections.of(true),
          nebulaEditorTheme,
          settingsRef.current.of(editorSettings(tabSize, wordWrap)),
          renderRef.current.of(renderExtensions({ colorBrackets, showIndentGuides, showMinimap, showStickyScroll }, () => filePathRef.current)),
          languageRef.current.of([]),
          attributesRef.current.of(EditorView.contentAttributes.of({ "aria-label": ariaLabel, spellcheck: "false" })),
          search({ top: true }),
          autocompletion({
            activateOnTyping: true,
            maxRenderedOptions: 30,
            override: completionSource ? [(context) => completionSourceRef.current?.(context) ?? null] : undefined,
          }),
          lsp?.client.plugin(`file:///workspace/${filePath.split("/").map(encodeURIComponent).join("/")}`, "python") ?? [],
          keymapRef.current.of(editorKeymap(saveKey, () => onSaveRef.current())),
          EditorView.updateListener.of((update) => {
            const endingsChanged = update.startState.field(lineEndingsField) !== update.state.field(lineEndingsField);
            if ((update.docChanged || endingsChanged) && !applyingExternalValueRef.current) {
              const content = editorText(update.state);
              pendingLocalValuesRef.current.push(content);
              onChangeRef.current(content);
            }
            if (update.selectionSet || update.docChanged) {
              const position = update.state.doc.lineAt(update.state.selection.main.head);
              onCursorChangeRef.current(position.number, update.state.selection.main.head - position.from + 1);
              const range = update.state.selection.main;
              onSelectionChangeRef.current?.(update.state.sliceDoc(range.from, range.to), range.from, range.to);
            }
          }),
        ],
      }),
    });
    viewRef.current = view;
    let measureFrame = 0;
    const requestMeasurement = () => {
      cancelAnimationFrame(measureFrame);
      measureFrame = requestAnimationFrame(() => view.requestMeasure());
    };
    const resizeObserver = new ResizeObserver(requestMeasurement);
    resizeObserver.observe(host);
    void document.fonts.ready.then(() => { if (viewRef.current === view) requestMeasurement(); });
    requestMeasurement();
    if (initialViewport) {
      view.requestMeasure({
        read: () => initialViewport,
        write: ({ top, left }) => { view.scrollDOM.scrollTop = top; view.scrollDOM.scrollLeft = left; },
      });
      const head = view.state.selection.main.head;
      const line = view.state.doc.lineAt(head);
      onCursorChangeRef.current(line.number, head - line.from + 1);
    }
    return () => {
      const { anchor, head } = view.state.selection.main;
      storeViewportRef.current?.({ anchor, head, top: view.scrollDOM.scrollTop, left: view.scrollDOM.scrollLeft });
      cancelAnimationFrame(measureFrame);
      resizeObserver.disconnect();
      view.destroy();
      lsp?.close();
      root.replaceChildren();
      viewRef.current = undefined;
    };
  }, []);

  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    if (editorText(view.state) === value) {
      pendingLocalValuesRef.current = [];
      return;
    }
    const echoIndex = pendingLocalValuesRef.current.indexOf(value);
    if (echoIndex !== -1) {
      pendingLocalValuesRef.current.splice(0, echoIndex + 1);
      return;
    }
    // An unrelated value is an intentional external update, such as a Core reload.
    pendingLocalValuesRef.current = [];
    applyingExternalValueRef.current = true;
    try {
      const effects = setLineEndings.of(readLineEndings(value));
      view.dispatch(view.state.doc.toString() === normalizeLineEndings(value)
        ? { effects }
        : { changes: { from: 0, to: view.state.doc.length, insert: value }, effects });
    } finally {
      applyingExternalValueRef.current = false;
    }
  }, [value]);

  useEffect(() => {
    viewRef.current?.dispatch({ effects: attributesRef.current.reconfigure(EditorView.contentAttributes.of({ "aria-label": ariaLabel, spellcheck: "false" })) });
  }, [ariaLabel]);

  useEffect(() => {
    let cancelled = false;
    const host = hostRef.current;
    host?.removeAttribute("data-language-ready");
    void languageForPath(filePath).then((language: Extension | LanguageSupport) => {
      if (!cancelled && viewRef.current) {
        viewRef.current.dispatch({ effects: languageRef.current.reconfigure(language) });
        host?.setAttribute("data-language-ready", filePath);
      }
    });
    return () => { cancelled = true; };
  }, [filePath]);

  useEffect(() => {
    hostRef.current?.style.setProperty("--editor-font-size", `${fontSize}px`);
    viewRef.current?.dispatch({ effects: settingsRef.current.reconfigure(editorSettings(tabSize, wordWrap)) });
  }, [fontSize, tabSize, wordWrap]);

  useEffect(() => {
    // Indent guides and bracket colours are measured against the tab size, so a
    // tab-size change has to rebuild them, not just the settings compartment.
    viewRef.current?.dispatch({
      effects: renderRef.current.reconfigure(renderExtensions({ colorBrackets, showIndentGuides, showMinimap, showStickyScroll }, () => filePathRef.current)),
    });
  }, [colorBrackets, showIndentGuides, showMinimap, showStickyScroll, tabSize]);

  useEffect(() => {
    viewRef.current?.dispatch({ effects: keymapRef.current.reconfigure(editorKeymap(saveKey, () => onSaveRef.current())) });
  }, [saveKey]);

  useEffect(() => {
    viewRef.current?.dispatch({ effects: breakpointRef.current.reconfigure(breakpointGutter(breakpointLines, onToggleBreakpoint)) });
  }, [breakpointLines, onToggleBreakpoint]);

  useEffect(() => {
    viewRef.current?.dispatch({ effects: changeMarksRef.current.reconfigure(agentChangeGutter(changeMarks)) });
  }, [changeMarks]);

  useEffect(() => { if (active) viewRef.current?.requestMeasure(); }, [active]);

  useEffect(() => {
    if (!findRequest || !viewRef.current) return;
    openSearchPanel(viewRef.current);
  }, [findRequest]);

  useEffect(() => {
    if (!problemsRequest || !viewRef.current) return;
    openLintPanel(viewRef.current);
  }, [problemsRequest]);

  useEffect(() => {
    if (!gotoLineRequest || !viewRef.current) return;
    gotoLine(viewRef.current);
  }, [gotoLineRequest]);

  useEffect(() => {
    if (formatRequest && viewRef.current) void formatDocument(viewRef.current);
  }, [formatRequest]);

  useEffect(() => {
    if (definitionRequest && viewRef.current) jumpToDefinition(viewRef.current);
  }, [definitionRequest]);

  useEffect(() => {
    if (referencesRequest && viewRef.current) findReferences(viewRef.current);
  }, [referencesRequest]);

  useEffect(() => {
    if (renameRequest && viewRef.current) renameSymbol(viewRef.current);
  }, [renameRequest]);

  useEffect(() => {
    const view = viewRef.current;
    if (!reveal || !view) return;
    const line = view.state.doc.line(Math.min(Math.max(reveal.line, 1), view.state.doc.lines));
    const position = Math.min(line.to, line.from + Math.max(reveal.column - 1, 0));
    view.dispatch({
      selection: { anchor: position },
      effects: EditorView.scrollIntoView(position, { y: "center" }),
    });
    view.focus();
  }, [reveal]);

  return <div className="code-mirror-host" data-selection-actions-disabled onFocusCapture={onFocus} ref={hostRef} />;
}

interface RenderOptions {
  colorBrackets: boolean;
  showIndentGuides: boolean;
  showMinimap: boolean;
  showStickyScroll: boolean;
}

/** Device-local rendering choices, grouped so one compartment carries them all. */
function renderExtensions(options: RenderOptions, pathForSyntax: () => string): Extension {
  return [
    options.showIndentGuides ? indentGuides() : [],
    options.colorBrackets ? bracketPairColors(pathForSyntax) : [],
    options.showStickyScroll ? stickyScroll() : [],
    options.showMinimap ? minimap() : [],
  ];
}

function editorSettings(tabSize: 2 | 4, wordWrap: boolean): Extension {
  return [
    EditorState.tabSize.of(tabSize),
    indentUnit.of(" ".repeat(tabSize)),
    wordWrap ? EditorView.lineWrapping : [],
  ];
}

/**
 * A cursor on the line above or below the outermost existing one.
 *
 * CodeMirror ships multi-selection but no binding for growing it vertically,
 * which is the shortcut operators reach for first when they arrive from VS Code.
 */
function addCursorVertically(view: EditorView, down: boolean): boolean {
  const { state } = view;
  const ranges = state.selection.ranges;
  const anchorRange = down ? ranges[ranges.length - 1] : ranges[0];
  const line = state.doc.lineAt(anchorRange.head);
  const target = down ? line.number + 1 : line.number - 1;
  if (target < 1 || target > state.doc.lines) return false;
  const nextLine = state.doc.line(target);
  const head = Math.min(nextLine.from + (anchorRange.head - line.from), nextLine.to);
  view.dispatch({
    selection: EditorSelection.create([...ranges, EditorSelection.cursor(head)], ranges.length),
    scrollIntoView: true,
  });
  return true;
}

function editorKeymap(saveKey: string, onSave: () => void): Extension {
  return keymap.of([
    { key: saveKey, run: () => { onSave(); return true; } },
    { key: "Mod-g", run: gotoLine, preventDefault: true },
    { key: "Mod-Alt-ArrowUp", run: (view) => addCursorVertically(view, false), preventDefault: true },
    { key: "Mod-Alt-ArrowDown", run: (view) => addCursorVertically(view, true), preventDefault: true },
    { key: "Mod-Shift-\\", run: cursorMatchingBracket, preventDefault: true },
    indentWithTab,
    ...closeBracketsKeymap,
    ...completionKeymap,
    ...searchKeymap,
    ...foldKeymap,
    ...defaultKeymap,
    ...historyKeymap,
  ]);
}
