/** Where a chat turn's time went, and Core's recent performance, as the UI reads them. */

export type TurnTimingPart = "queued" | "model" | "tools" | "approval" | "nebula";

export const TURN_TIMING_PARTS: readonly TurnTimingPart[] = ["model", "tools", "approval", "queued", "nebula"];

export interface TurnTiming {
  turnId: string;
  backend: "provider" | "harness";
  status: string;
  complete: boolean;
  totalMs: number;
  parts: Record<TurnTimingPart, number>;
  modelCalls: number;
  firstTokenMs?: number;
  toolCalls: number;
  slowestTool?: { name: string; ms: number };
  approvals: number;
  harnessKind?: string;
}

export interface TimingSummaryRow {
  p50Ms: number;
  p95Ms: number;
  maxMs: number;
  share?: number;
  count: number;
}

export type TimingSummaryRowName = "total" | "first_token" | TurnTimingPart;

export interface TurnTimingSummary {
  turns: number;
  providerTurns: number;
  harnessTurns: number;
  rows: Partial<Record<TimingSummaryRowName, TimingSummaryRow>>;
}

export interface PerformanceOperation {
  operation: string;
  count: number;
  errors: number;
  totalMs: number;
  p50Ms: number;
  p95Ms: number;
  maxMs: number;
}

export interface SlowOperation {
  operation: string;
  durationMs: number;
  uptimeSeconds: number;
  outcome: string;
  source?: string;
  httpStatus?: number;
}

export interface PerformanceSnapshot {
  uptimeSeconds: number;
  slowMs: number;
  operations: PerformanceOperation[];
  recentSlow: SlowOperation[];
}

type Json = Record<string, unknown>;

const num = (value: unknown): number => (typeof value === "number" && Number.isFinite(value) ? value : 0);
const optionalNum = (value: unknown): number | undefined => (typeof value === "number" && Number.isFinite(value) ? value : undefined);
const str = (value: unknown, fallback = ""): string => (typeof value === "string" ? value : fallback);
const obj = (value: unknown): Json => (value && typeof value === "object" && !Array.isArray(value) ? (value as Json) : {});

export function mapTurnTiming(value: unknown): TurnTiming {
  const wire = obj(value);
  const parts = obj(wire.parts);
  const slowest = obj(wire.slowest_tool);
  return {
    turnId: str(wire.turn_id),
    backend: wire.backend === "harness" ? "harness" : "provider",
    status: str(wire.status),
    complete: wire.complete === true,
    totalMs: num(wire.total_ms),
    parts: {
      queued: num(parts.queued),
      model: num(parts.model),
      tools: num(parts.tools),
      approval: num(parts.approval),
      nebula: num(parts.nebula),
    },
    modelCalls: num(wire.model_calls),
    firstTokenMs: optionalNum(wire.first_token_ms),
    toolCalls: num(wire.tool_calls),
    slowestTool: typeof slowest.name === "string" ? { name: slowest.name, ms: num(slowest.ms) } : undefined,
    approvals: num(wire.approvals),
    harnessKind: typeof wire.harness_kind === "string" ? wire.harness_kind : undefined,
  };
}

export function mapTurnTimingSummary(value: unknown): TurnTimingSummary {
  const wire = obj(value);
  const rows: TurnTimingSummary["rows"] = {};
  for (const [name, row] of Object.entries(obj(wire.rows))) {
    const item = obj(row);
    rows[name as TimingSummaryRowName] = {
      p50Ms: num(item.p50_ms),
      p95Ms: num(item.p95_ms),
      maxMs: num(item.max_ms),
      share: optionalNum(item.share),
      count: num(item.count),
    };
  }
  return { turns: num(wire.turns), providerTurns: num(wire.provider_turns), harnessTurns: num(wire.harness_turns), rows };
}

export function mapPerformanceSnapshot(value: unknown): PerformanceSnapshot {
  const wire = obj(value);
  const list = (items: unknown): Json[] => (Array.isArray(items) ? items.map(obj) : []);
  return {
    uptimeSeconds: num(wire.uptime_seconds),
    slowMs: num(obj(wire.limits).slow_ms),
    operations: list(wire.operations).map((item) => ({
      operation: str(item.operation, "other"),
      count: num(item.count),
      errors: num(item.errors),
      totalMs: num(item.total_ms),
      p50Ms: num(item.p50_ms),
      p95Ms: num(item.p95_ms),
      maxMs: num(item.max_ms),
    })),
    recentSlow: list(wire.recent_slow).map((item) => ({
      operation: str(item.operation, "other"),
      durationMs: num(item.duration_ms),
      uptimeSeconds: num(item.uptime_seconds),
      outcome: str(item.outcome, "ok"),
      source: typeof item.source === "string" ? item.source : undefined,
      httpStatus: optionalNum(item.http_status),
    })),
  };
}
