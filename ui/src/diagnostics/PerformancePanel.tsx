import { useCallback, useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import type { ApiClient } from "../api/client";
import type { PerformanceSnapshot, TimingSummaryRowName, TurnTimingSummary } from "../api/turnTiming";
import { formatPartDuration } from "../pages/turnElapsed";

const TURN_ROWS: { name: TimingSummaryRowName; label: string }[] = [
  { name: "total", label: "Total" },
  { name: "first_token", label: "First token" },
  { name: "model", label: "Model" },
  { name: "tools", label: "Tools" },
  { name: "approval", label: "Approval" },
  { name: "queued", label: "Queued" },
  { name: "nebula", label: "Nebula" },
];
const TOP_OPERATIONS = 5;

/** Milliseconds under a second keep their unit; longer spans read like elapsed times. */
export function formatOperationMs(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return "0ms";
  return ms < 1000 ? `${Math.round(ms)}ms` : formatPartDuration(ms);
}

function formatUptime(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return "under a minute";
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

export function PerformancePanel({ api }: { api?: ApiClient }) {
  const [turns, setTurns] = useState<TurnTimingSummary>();
  const [snapshot, setSnapshot] = useState<PerformanceSnapshot>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string[]>([]);
  const [showAll, setShowAll] = useState(false);

  const refresh = useCallback(async () => {
    if (!api) return;
    setBusy(true);
    const [turnResult, snapshotResult] = await Promise.allSettled([api.turnTimingSummary(50), api.performanceSnapshot()]);
    if (turnResult.status === "fulfilled") setTurns(turnResult.value);
    if (snapshotResult.status === "fulfilled") setSnapshot(snapshotResult.value);
    setFailed([
      ...(turnResult.status === "rejected" ? ["chat turns"] : []),
      ...(snapshotResult.status === "rejected" ? ["Core operations"] : []),
    ]);
    setBusy(false);
  }, [api]);

  useEffect(() => { void refresh(); }, [refresh]);

  if (!api) return null;
  const operations = snapshot?.operations ?? [];
  const shown = showAll ? operations : operations.slice(0, TOP_OPERATIONS);
  return (
    <section className="diagnostics-performance" aria-labelledby="diagnostics-performance-title">
      <header className="panel-header compact">
        <div>
          <h3 id="diagnostics-performance-title">Performance</h3>
          <p>{snapshot ? `Operations measured over the last ${formatUptime(snapshot.uptimeSeconds)} by this Core process · reset on restart` : "Where chat turns and Core spend their time."}</p>
        </div>
        <button className="icon-button subtle" type="button" aria-label="Refresh performance" title="Refresh performance" disabled={busy} onClick={() => void refresh()}>
          <RefreshCw className={busy ? "spin" : undefined} size={15} aria-hidden="true" />
        </button>
      </header>
      {failed.length > 0 && <p className="diagnostics-performance-warning" role="status">Could not load {failed.join(" or ")}.</p>}

      <article className="panel diagnostics-performance-card">
        <h4>Chat turns{turns ? ` · last ${turns.turns}` : ""}</h4>
        {turns && turns.turns > 0 ? (
          <table className="diagnostics-performance-table">
            <thead><tr><th scope="col"><span className="sr-only">Part</span></th><th scope="col">p50</th><th scope="col">p95</th><th scope="col">max</th><th scope="col">share</th></tr></thead>
            <tbody>
              {TURN_ROWS.map(({ name, label }) => {
                const row = turns.rows[name];
                if (!row || (name === "first_token" && row.count === 0)) return null;
                return (
                  <tr key={name}>
                    <th scope="row">{label}</th>
                    <td>{formatPartDuration(row.p50Ms)}</td>
                    <td>{formatPartDuration(row.p95Ms)}</td>
                    <td>{formatPartDuration(row.maxMs)}</td>
                    <td>{row.share === undefined ? "—" : `${Math.round(row.share * 100)}%`}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        ) : <p className="muted">{turns ? "No finished chat turns yet." : "Loading…"}</p>}
      </article>

      <article className="panel diagnostics-performance-card">
        <h4>Slowest Core operations</h4>
        {operations.length ? (
          <>
            <table className="diagnostics-performance-table operations">
              <thead><tr><th scope="col">Operation</th><th scope="col">calls</th><th scope="col">p95</th><th scope="col">max</th><th scope="col">total</th></tr></thead>
              <tbody>
                {shown.map((item) => (
                  <tr key={item.operation}>
                    <th scope="row"><code title={item.operation}>{item.operation}</code></th>
                    <td>{item.count.toLocaleString()}</td>
                    <td>{formatOperationMs(item.p95Ms)}</td>
                    <td>{formatOperationMs(item.maxMs)}</td>
                    <td>{formatOperationMs(item.totalMs)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {operations.length > TOP_OPERATIONS && (
              <button className="button quiet" type="button" aria-expanded={showAll} onClick={() => setShowAll((value) => !value)}>
                {showAll ? "Show fewer" : `Show all ${operations.length} operations`}
              </button>
            )}
          </>
        ) : <p className="muted">{snapshot ? "No operations measured yet." : "Loading…"}</p>}
      </article>

      <details className="panel diagnostics-performance-card diagnostics-performance-slow">
        <summary>Recent slow operations{snapshot ? ` · ${snapshot.recentSlow.length} over ${formatOperationMs(snapshot.slowMs)}` : ""}</summary>
        {snapshot?.recentSlow.length ? (
          <ul>
            {snapshot.recentSlow.map((item, index) => (
              <li key={`${item.operation}-${item.uptimeSeconds}-${index}`}>
                <code title={item.source ?? item.operation}>{item.operation}</code>
                <span>{formatOperationMs(item.durationMs)}</span>
                <span className="muted">{item.outcome === "ok" ? `${formatUptime(Math.max(0, snapshot.uptimeSeconds - item.uptimeSeconds))} ago` : item.outcome}</span>
              </li>
            ))}
          </ul>
        ) : <p className="muted">Nothing slow recorded.</p>}
      </details>
    </section>
  );
}
