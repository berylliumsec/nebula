import { useEffect, useMemo, useRef, useState } from "react";
import { Download, Eye, EyeOff, Search } from "lucide-react";
import { logCaughtDiagnostic } from "../../diagnostics";
import { stringifyExactJson } from "../../api/exactJson";
import { CopyAction } from "./ValueView";
import { MAX_RAW_LINES, renderRaw } from "./rawText";

/** Lines rendered at once; the rest stay one control away. */
const WINDOW = 1_000;

interface RawViewProps {
  value: unknown;
  title: string;
  /** A path the inspector asked to reveal, scrolled to and highlighted. */
  anchorPath?: string;
  /** Fields a hint asked to mask on screen until they are revealed. */
  redacted?: ReadonlySet<string>;
}

/**
 * The unmodified result, printed as JSON. Everything else in the dashboard is
 * derived from this text; this view is the one that shows it as published.
 */
export function RawView({ value, title, anchorPath, redacted }: RawViewProps) {
  const [revealedValue, setRevealedValue] = useState<{ value: unknown }>();
  const revealed = revealedValue !== undefined && Object.is(revealedValue.value, value);
  // Copy and Download always use the published text; only the screen is masked.
  const published = useMemo(() => renderRaw(value), [value]);
  const masked = useMemo(() => redacted?.size ? renderRaw(value, { redacted }) : undefined, [redacted, value]);
  const document_ = masked && !revealed ? masked : published;
  const [query, setQuery] = useState("");
  const [start, setStart] = useState(0);
  const [match, setMatch] = useState(0);
  const [target, setTarget] = useState<{ line: number; block: ScrollLogicalPosition }>();
  const targetRef = useRef<HTMLSpanElement>(null);

  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return [];
    const found: number[] = [];
    for (let index = 0; index < document_.lines.length && found.length < 5_000; index += 1) {
      if (document_.lines[index].toLowerCase().includes(needle)) found.push(index);
    }
    return found;
  }, [document_.lines, query]);

  /** Bring one line on screen, moving the printed window only when it must. */
  const goTo = (line: number, block: ScrollLogicalPosition) => {
    setStart((current) => line >= current && line < current + WINDOW ? current : Math.max(0, line - Math.floor(WINDOW / 4)));
    setTarget({ line, block });
  };
  useEffect(() => {
    // Not every environment implements scrolling; the line is highlighted
    // either way, and a missing scroll must not take the view down.
    if (target && typeof targetRef.current?.scrollIntoView === "function") targetRef.current.scrollIntoView({ block: target.block });
  }, [start, target]);

  const anchorLine = anchorPath ? document_.lineForPath.get(anchorPath) : undefined;
  useEffect(() => {
    if (anchorLine !== undefined) goTo(anchorLine, "center");
  }, [anchorLine]);

  const showMatch = (index: number) => {
    setMatch(index);
    if (matches[index] !== undefined) goTo(matches[index], "nearest");
  };
  // "Match 1" is the one on screen, from the first keystroke.
  useEffect(() => showMatch(0), [matches]);
  const jump = (step: number) => {
    if (matches.length > 0) showMatch((match + step + matches.length) % matches.length);
  };

  const download = () => {
    try {
      const text = published.truncated ? safeText(value) : `${published.lines.join("\n")}\n`;
      const url = URL.createObjectURL(new Blob([text], { type: "application/json" }));
      const anchor = window.document.createElement("a");
      anchor.href = url;
      anchor.download = `${title.replace(/[^a-z0-9._-]+/gi, "-").toLowerCase() || "result"}.json`;
      window.document.body.append(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
    } catch (error) {
      void logCaughtDiagnostic("interface.structured_result.download_failed", "A structured result could not be downloaded.", error, "structured_result");
    }
  };

  const end = Math.min(document_.lines.length, start + WINDOW);
  const visible = document_.lines.slice(start, end);

  return <div className="structured-raw">
    <header className="structured-raw-header">
      <div>
        <h3>Raw result</h3>
        <p className="structured-derived">The result exactly as it was published. Every other view is derived from this text.</p>
      </div>
      <div className="structured-raw-actions">
        <CopyAction text={published.truncated ? safeText(value) : published.lines.join("\n")} label={masked?.masked ? "Copy raw JSON, including hidden values" : "Copy raw JSON"} />
        <button type="button" className="button quiet" onClick={download}><Download size={15} aria-hidden="true" /> Download</button>
      </div>
    </header>

    {masked !== undefined && masked.masked > 0 && <div className="structured-raw-controls">
      <p role="status">{masked.masked.toLocaleString()} hidden {masked.masked === 1 ? "value is" : "values are"} {revealed ? "shown" : "masked"} here. Copy and Download include {masked.masked === 1 ? "it" : "them"}.</p>
      <button type="button" className="structured-inline-button" onClick={() => setRevealedValue(revealed ? undefined : { value })}>
        {revealed ? <><EyeOff size={13} aria-hidden="true" /> Hide</> : <><Eye size={13} aria-hidden="true" /> Reveal</>}
      </button>
    </div>}

    <div className="structured-raw-controls">
      <label className="structured-search">
        <Search size={15} aria-hidden="true" />
        <span className="sr-only">Search the raw result</span>
        <input type="search" value={query} placeholder="Search raw JSON" onChange={(event) => setQuery(event.target.value)} />
      </label>
      {query.trim() && <p role="status">
        {matches.length === 0 ? "No match" : `Match ${match + 1} of ${matches.length}${matches.length >= 5_000 ? "+" : ""}`}
      </p>}
      {matches.length > 0 && <>
        <button type="button" className="button quiet" onClick={() => jump(-1)}>Previous match</button>
        <button type="button" className="button quiet" onClick={() => jump(1)}>Next match</button>
      </>}
    </div>

    {document_.truncated && <p className="structured-derived" role="status">
      The printed text stops after {MAX_RAW_LINES.toLocaleString()} lines. Download the file for the complete result.
    </p>}

    <pre className="structured-raw-text" tabIndex={0} aria-label="Raw result text">
      {visible.map((line, index) => {
        const number = start + index;
        const highlighted = matches.includes(number);
        const anchored = anchorLine === number;
        return <span
          key={number}
          ref={number === target?.line ? targetRef : undefined}
          className="structured-raw-line"
          data-match={highlighted ? "true" : undefined}
          aria-current={number === matches[match] ? "true" : undefined}
          data-anchor={anchored ? "true" : undefined}
        >{line}{"\n"}</span>;
      })}
    </pre>

    <div className="structured-raw-footer">
      <p role="status">Lines {document_.lines.length === 0 ? 0 : start + 1}–{end} of {document_.lines.length.toLocaleString()}</p>
      <button type="button" className="button quiet" disabled={start === 0} onClick={() => setStart(Math.max(0, start - WINDOW))}>Earlier lines</button>
      <button type="button" className="button quiet" disabled={end >= document_.lines.length} onClick={() => setStart(start + WINDOW)}>Later lines</button>
    </div>
  </div>;
}

function safeText(value: unknown): string {
  try {
    return stringifyExactJson(value) ?? "null";
  } catch (error) {
    void logCaughtDiagnostic("interface.structured_result.raw_encode_failed", "A structured result could not be encoded as JSON text.", error, "structured_result");
    return String(value);
  }
}
