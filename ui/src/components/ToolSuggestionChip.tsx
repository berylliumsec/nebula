import { ChevronRight, Sparkles } from "lucide-react";
import type { ToolSuggestionSummary } from "../api/types";

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function unavailableReason(error: string | undefined): string {
  if (/timeout|timed out/i.test(error ?? "")) return "Jev timed out";
  if (/no typesafe key/i.test(error ?? "")) return "Missing TypeSafe key";
  return "Jev unavailable";
}

/** Per-turn tool suggestions with the details available on demand. */
export function ToolSuggestionChip({ summary }: { summary: ToolSuggestionSummary }) {
  const unavailable = summary.status === "unavailable";
  const used = new Set(summary.used);
  const groups = [
    { label: "Suggested and used", names: summary.suggested.filter(name => used.has(name)) },
    { label: "Preloaded", names: summary.preloaded },
    { label: "Loaded by the model", names: summary.loadedByModel },
    { label: "Suggested · unused", names: summary.suggested.filter(name => !used.has(name)) },
  ].filter(group => group.names.length);
  const counts = [
    summary.suggested.length ? `${summary.suggested.length} suggested` : undefined,
    summary.preloaded.length ? `${summary.preloaded.length} preloaded` : undefined,
    summary.loadedByModel.length ? `${summary.loadedByModel.length} loaded` : undefined,
  ].filter(Boolean).join(" · ");
  const status = unavailable ? unavailableReason(summary.error) : counts || "None";
  const meta = [
    summary.model ? summary.model.replace(/^jev-/, "Jev ") : undefined,
    summary.latencyMs !== undefined ? `${summary.latencyMs} ms` : undefined,
  ].filter(Boolean).join(" · ");

  return <details className="tool-suggestion-chip">
    <summary>
      <Sparkles size={14} aria-hidden="true" />
      <span>Tool suggestions</span>
      <span className="tool-suggestion-summary-meta">{status}</span>
      <ChevronRight className="tool-suggestion-chevron" size={14} aria-hidden="true" />
    </summary>
    <div className="tool-suggestion-body">
      {groups.map(({label, names}) => <div className="tool-suggestion-group" key={label}>
        <strong>{label}</strong>
        <ul role="list" aria-label={label}>
          {names.map(name => <li key={name}><code>{name}</code></li>)}
        </ul>
      </div>)}
      <div className="tool-suggestion-context">
        <p>{unavailable
          ? `${plural(summary.onDemandCount, "on-demand tool")} remained available through the catalog.`
          : summary.unloadedCount > 0
            ? `${plural(summary.unloadedCount, "on-demand tool")} stayed unloaded.`
            : "No other on-demand tools."}</p>
        {unavailable && summary.error && <small>{summary.error}</small>}
        {meta && <small>{meta}</small>}
      </div>
    </div>
  </details>;
}
