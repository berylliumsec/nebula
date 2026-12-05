import { useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import { TURN_TIMING_PARTS, type TurnTiming, type TurnTimingPart } from "../api/turnTiming";
import { formatPartDuration, formatTurnElapsed } from "../pages/turnElapsed";

/** The label each part carries; a harness turn's model is the harness, its tools are commands. */
export function partLabel(part: TurnTimingPart, backend: TurnTiming["backend"]): string {
  if (backend === "harness" && part === "model") return "Harness";
  if (backend === "harness" && part === "tools") return "Commands";
  return { model: "Model", tools: "Tools", approval: "Approval", queued: "Queued", nebula: "Nebula" }[part];
}

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

function harnessName(kind?: string): string {
  if (!kind) return "vendor model";
  if (kind === "claude" || kind === "claude_code") return "Claude Code";
  return kind.charAt(0).toUpperCase() + kind.slice(1);
}

/** The short detail beside each part's duration. */
export function partDetail(part: TurnTimingPart, timing: TurnTiming): string {
  switch (part) {
    case "model":
      if (timing.backend === "harness") return harnessName(timing.harnessKind);
      return [
        timing.modelCalls ? plural(timing.modelCalls, "call") : undefined,
        timing.firstTokenMs !== undefined ? `first token ${formatPartDuration(timing.firstTokenMs)}` : undefined,
      ].filter(Boolean).join(" · ");
    case "tools": {
      const count = plural(timing.toolCalls, timing.backend === "harness" ? "command" : "call");
      return timing.slowestTool ? `${count} · slowest ${timing.slowestTool.name} ${formatPartDuration(timing.slowestTool.ms)}` : count;
    }
    case "approval":
      return plural(timing.approvals, "approval");
    case "queued":
      return "waiting for capacity";
    case "nebula":
      return "preparing, saving, routing";
  }
}

/** Parts the turn spent time in, in display order; the model always shows. */
export function visibleParts(timing: TurnTiming): TurnTimingPart[] {
  return TURN_TIMING_PARTS.filter((part) => part === "model" || timing.parts[part] > 0);
}

export function TurnTimingRows({ timing }: { timing: TurnTiming }) {
  const parts = visibleParts(timing);
  const total = Math.max(1, timing.totalMs);
  return (
    <div className="turn-timing">
      <span className="turn-timing-total">{formatTurnElapsed(timing.totalMs)} elapsed{timing.complete ? "" : " so far"}</span>
      <div className="turn-timing-bar" aria-hidden="true">
        {parts.filter((part) => timing.parts[part] > 0).map((part) => (
          <i key={part} className={`turn-timing-segment part-${part}`} style={{ flexGrow: timing.parts[part] / total }} />
        ))}
      </div>
      <ul className="turn-timing-rows" aria-label="Where the time went">
        {parts.map((part) => (
          <li key={part}>
            <i className={`turn-timing-dot part-${part}`} aria-hidden="true" />
            <span className="turn-timing-label">{partLabel(part, timing.backend)}</span>
            <span className="turn-timing-duration">{formatPartDuration(timing.parts[part])}</span>
            <span className="turn-timing-detail">{partDetail(part, timing)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Loads a finished answer's breakdown when its usage line opens. */
export function TurnTimingBreakdown({ api, sessionId, messageId, fallback }: {
  api: ApiClient;
  sessionId: string;
  messageId: string;
  fallback?: string;
}) {
  const [timing, setTiming] = useState<TurnTiming>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setTiming(undefined);
    setFailed(false);
    api.chatMessageTiming(sessionId, messageId, controller.signal)
      .then(setTiming)
      .catch(() => {
        // diagnostic-expected: an answer without a durable turn keeps its elapsed line
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [api, sessionId, messageId]);
  if (timing) return <TurnTimingRows timing={timing} />;
  if (!fallback) return null;
  return <span aria-busy={!failed}>{fallback}</span>;
}
