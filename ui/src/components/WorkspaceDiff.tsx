import { useEffect, useId, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronUp, X } from "lucide-react";
import { diffLines } from "diff";
import { ModalSurface } from "./DialogSystem";
import { IconAction } from "./IconAction";

interface DiffLine {
  kind: "context" | "added" | "removed" | "note";
  text: string;
  before?: number;
  after?: number;
}

function parseGitDiff(source: string) {
  const hunks: { header: string; rows: DiffLine[] }[] = [];
  let before = 0;
  let after = 0;
  let current: (typeof hunks)[number] | undefined;
  for (const line of source.replace(/\n$/, "").split("\n")) {
    if (line.startsWith("diff --git ")) current = undefined;
    const match = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (match) {
      [before, after] = [Number(match[1]), Number(match[2])];
      current = { header: line, rows: [] };
      hunks.push(current);
    } else if (current) {
      if (line.startsWith("+")) current.rows.push({ kind: "added", text: line.slice(1), after: after++ });
      else if (line.startsWith("-")) current.rows.push({ kind: "removed", text: line.slice(1), before: before++ });
      else if (line.startsWith(" ")) current.rows.push({ kind: "context", text: line.slice(1), before: before++, after: after++ });
      else if (line.startsWith("\\")) current.rows.push({ kind: "note", text: line.slice(2) });
    }
  }
  return hunks;
}

function splitRows(rows: DiffLine[]) {
  const pairs: { left?: DiffLine; right?: DiffLine }[] = [];
  let removed: DiffLine[] = [];
  let added: DiffLine[] = [];
  const flush = () => {
    for (let i = 0; i < Math.max(removed.length, added.length); i++) pairs.push({ left: removed[i], right: added[i] });
    removed = [];
    added = [];
  };
  for (const row of rows) {
    if (row.kind === "removed") removed.push(row);
    else if (row.kind === "added") added.push(row);
    else { flush(); pairs.push({ left: row, right: row }); }
  }
  flush();
  return pairs;
}

function DiffRow({ row, side }: { row?: DiffLine; side?: "before" | "after" }) {
  const sign = row?.kind === "added" ? "+" : row?.kind === "removed" ? "−" : "";
  return <div className={`workspace-diff-row ${row?.kind ?? "blank"}`}>
    {side !== "after" && <span className="workspace-diff-number">{row?.before}</span>}
    {side !== "before" && <span className="workspace-diff-number">{row?.after}</span>}
    <span className="workspace-diff-sign" aria-label={sign ? row?.kind : undefined}>{sign}</span>
    <code>{row?.text || "\u00a0"}</code>
  </div>;
}

export function WorkspaceGitDiff({ text, onOpenLine }: { text: string; onOpenLine?(line: number): void }) {
  const [sideBySide, setSideBySide] = useState(false);
  const [current, setCurrent] = useState(0);
  const regions = useRef<(HTMLElement | null)[]>([]);
  const hunks = useMemo(() => parseGitDiff(text), [text]);
  const count = useMemo(() => hunks.reduce((acc, hunk) => {
    for (const row of hunk.rows) {
      if (row.kind === "added") acc.added++;
      if (row.kind === "removed") acc.removed++;
    }
    return acc;
  }, { added: 0, removed: 0 }), [hunks]);
  const jump = (index: number) => {
    setCurrent(index);
    regions.current[index]?.scrollIntoView({ block: "nearest" });
  };
  if (!hunks.length) return <pre className="workspace-diff-raw" tabIndex={0} aria-label="Diff contents">{text || "No textual diff is available for this path."}</pre>;
  return <>
    <div className="workspace-diff-tools">
      <div role="group" aria-label="Diff layout">
        <button type="button" className="button quiet" aria-pressed={!sideBySide} onClick={() => setSideBySide(false)}>Unified</button>
        <button type="button" className="button quiet workspace-diff-split" aria-pressed={sideBySide} onClick={() => setSideBySide(true)}>Side by side</button>
      </div>
      <span className="workspace-diff-count"><span className="added">+{count.added}</span><span className="removed">−{count.removed}</span></span>
      <div className="workspace-diff-jumps" role="group" aria-label="Diff hunks">
        <IconAction icon={ChevronUp} label="Previous change" disabled={current <= 0} onClick={() => jump(current - 1)} />
        <IconAction icon={ChevronDown} label="Next change" disabled={current >= hunks.length - 1} onClick={() => jump(current + 1)} />
        <span aria-live="polite">{current + 1} / {hunks.length}</span>
      </div>
    </div>
    <div className={`workspace-diff-scroll${sideBySide ? " split-diff" : ""}`} aria-label="Diff contents" tabIndex={0}>
      {hunks.map(({ header, rows }, index) => <section key={`${header}:${index}`} ref={(node) => { regions.current[index] = node; }}>
        <header><code>{header}</code>{onOpenLine && <button type="button" className="button quiet" onClick={() => onOpenLine(rows.find((row) => row.kind === "added")?.after ?? rows.find((row) => row.after)?.after ?? 1)}>Open at change</button>}</header>
        <div className="workspace-diff-unified">{rows.map((row, i) => <DiffRow key={i} row={row} />)}</div>
        {sideBySide && <div className="workspace-diff-pairs">{splitRows(rows).map(({ left, right }, i) => <div key={i}><DiffRow row={left} side="before" /><DiffRow row={right} side="after" /></div>)}</div>}
      </section>)}
    </div>
  </>;
}

function compareFileVersions(disk: string, draft: string) {
  const changes = diffLines(disk, draft, { timeout: 180 });
  if (!changes) return undefined;
  let before = 1;
  let after = 1;
  return splitRows(changes.flatMap((change): DiffLine[] => change.value.replace(/\n$/, "").split("\n").map((text) => {
    if (change.added) return { kind: "added", text, after: after++ };
    if (change.removed) return { kind: "removed", text, before: before++ };
    return { kind: "context", text, before: before++, after: after++ };
  })));
}

export function WorkspaceConflictDiff({ draft, disk, path, onClose }: { draft: string; disk: string; path: string; onClose(): void }) {
  const id = useId();
  const pairs = useMemo(() => compareFileVersions(disk, draft), [disk, draft]);
  const initialChange = useRef<HTMLDivElement>(null);
  const changeIndex = pairs?.findIndex(({ left, right }) => left?.kind === "removed" || right?.kind === "added");
  useEffect(() => { initialChange.current?.scrollIntoView?.({ block: "nearest" }); }, [pairs]);
  return <ModalSurface className="workspace-conflict-compare" labelledBy={id} onClose={onClose}>
    <header><div><h2 id={id}>Compare draft with disk</h2><p title={path}>{path}</p></div><IconAction icon={X} label="Close comparison" onClick={onClose} /></header>
    <p className="workspace-compare-notice">A newer version is on disk. Your local draft is still open.</p>
    <div className="workspace-compare-headings"><strong>Your draft <small>Local · unsaved</small></strong><strong>Workspace version <small>On disk</small></strong></div>
    {pairs ? <div className="workspace-diff-scroll workspace-conflict-pairs" aria-label="Draft compared with workspace version" tabIndex={0}>
      {pairs.map(({ left, right }, i) => <div key={i} ref={i === changeIndex ? initialChange : undefined}><DiffRow row={right} side="after" /><DiffRow row={left} side="before" /></div>)}
    </div> : <div className="workspace-compare-fallback"><pre tabIndex={0} aria-label="Your draft">{draft}</pre><pre tabIndex={0} aria-label="Workspace version">{disk}</pre></div>}
    <footer><button className="button primary" type="button" onClick={onClose}>Return to draft</button></footer>
  </ModalSurface>;
}
