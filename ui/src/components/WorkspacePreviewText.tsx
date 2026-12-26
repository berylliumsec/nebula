import { useLayoutEffect, useRef, type ReactNode } from "react";
import type { WorkspacePreview } from "../api/types";

/** A line longer than this is marked from the match on, not as a whole. */
const MARKED_LINE = 500;

function lineCount(text: string): number {
  let count = 1;
  for (let at = text.indexOf("\n"); at >= 0 && at < text.length - 1; at = text.indexOf("\n", at + 1)) count += 1;
  return count;
}

function partNote(preview: WorkspacePreview, line: number | undefined): string | undefined {
  if (line && preview.matchOffset === undefined) return `Line ${line.toLocaleString()} was not found; the file may have changed. This is its beginning.`;
  if (!preview.truncated || !line || (preview.firstLine === 1 && !preview.startsInsideLine)) return undefined;
  if (preview.startsInsideLine) return `Part of the file: from within line ${line.toLocaleString()}, around the match.`;
  const last = preview.firstLine + lineCount(preview.text) - 1;
  return `Part of the file: lines ${preview.firstLine.toLocaleString()}–${last.toLocaleString()}, around the match on line ${line.toLocaleString()}.`;
}

/** A file's read-only text; after a search, the part around the match with its line marked. */
export function WorkspacePreviewText({ preview, path, name, line }: { preview: WorkspacePreview; path: string; name: string; line?: number }) {
  const mark = useRef<HTMLElement>(null);
  useLayoutEffect(() => { mark.current?.scrollIntoView?.({ block: "center" }); }, []);
  const { text, matchOffset } = preview;
  const note = partNote(preview, line);
  let content: ReactNode = text;
  if (line && matchOffset !== undefined) {
    const lineStart = text.lastIndexOf("\n", matchOffset - 1) + 1;
    const newline = text.indexOf("\n", matchOffset);
    const start = !matchOffset ? 0 : matchOffset - lineStart > MARKED_LINE ? matchOffset : lineStart;
    const end = Math.min(newline < 0 ? text.length : newline, start + 2 * MARKED_LINE);
    content = <>{text.slice(0, start)}<mark ref={mark}>{text.slice(start, end)}</mark>{text.slice(end)}</>;
  }
  return <>
    {note && <p role="status">{note}</p>}
    <pre data-selection-source-kind="workspace_file" data-selection-source-id={path} data-selection-source-label={name}>{content}</pre>
    {preview.truncated && <p>{note ? "Download or preserve uses the whole file." : "Preview stops at 256 KiB. Download or preserve uses exact full bytes."}</p>}
  </>;
}
