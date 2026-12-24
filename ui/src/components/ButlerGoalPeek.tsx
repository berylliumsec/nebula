import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type FocusEvent, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type { ApiClient } from "../api/client";
import type { ChatGoal } from "../api/types";
import { boardElapsed, type ButlerBoardItem } from "../api/butlerBoard";
import { activeSeconds } from "./ProviderGoalPanel";
import { logCaughtDiagnostic } from "../diagnostics";
import { blockReasonByline } from "./BlockReason";
import styles from "./ButlerGoalPeek.module.css";

/** How long the pointer rests on a goal card before its details open. */
export const GOAL_PEEK_DELAY_MS = 400;
const GOAL_PEEK_HIDE_MS = 150;
const HOVER_QUERY = "(hover: hover) and (pointer: fine)";
const CACHE_LIMIT = 100;

// Core's goal record per chat, read on first hover and reused until the board
// reports a newer goal revision.
const cache = new Map<string, { revision?: number; goal: Promise<ChatGoal> }>();

/** Reads the goal for a board item, from cache while its revision is unchanged. */
export function peekGoal(api: Pick<ApiClient, "getChatGoal">, item: Pick<ButlerBoardItem, "sessionId" | "goal">): Promise<ChatGoal> {
  const revision = item.goal?.revision;
  const hit = cache.get(item.sessionId);
  if (hit && (revision === undefined || hit.revision === revision)) return hit.goal;
  const goal = api.getChatGoal(item.sessionId);
  cache.delete(item.sessionId);
  cache.set(item.sessionId, { revision, goal });
  goal.catch(() => {
    // diagnostic-expected: only drops the failed read from the cache; the panel logs and shows the failure.
    if (cache.get(item.sessionId)?.goal === goal) cache.delete(item.sessionId);
  });
  while (cache.size > CACHE_LIMIT) cache.delete(cache.keys().next().value as string);
  return goal;
}

export function clearGoalPeekCache() { cache.clear(); }

const canHover = () => typeof window.matchMedia === "function" && window.matchMedia(HOVER_QUERY).matches;

/**
 * Hover (or keyboard focus) on a goal card's summary opens Core's full goal
 * beside the card: plan, done-when criteria, budgets, blocker and the newest
 * guidance. Touch screens keep tap-to-expand and never see it.
 */
export function useGoalPeek(enabled: boolean) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const anchor = useRef<HTMLElement | null>(null);
  const showTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const hideTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const clear = () => { clearTimeout(showTimer.current); clearTimeout(hideTimer.current); };
  const hide = useCallback(() => { clear(); setOpen(false); }, []);
  const scheduleHide = () => { clearTimeout(showTimer.current); clearTimeout(hideTimer.current); hideTimer.current = setTimeout(() => setOpen(false), GOAL_PEEK_HIDE_MS); };
  useEffect(() => { if (!enabled) hide(); }, [enabled, hide]);
  useEffect(() => clear, []);
  useEffect(() => {
    if (!open) return;
    const key = (event: KeyboardEvent) => { if (event.key === "Escape") hide(); };
    document.addEventListener("keydown", key);
    window.addEventListener("resize", hide);
    // The page scrolling moves the card away; the panel scrolling its own text keeps it open.
    const scroll = (event: Event) => { if (!(event.target instanceof Node && document.getElementById(id)?.contains(event.target))) hide(); };
    document.addEventListener("scroll", scroll, true);
    return () => { document.removeEventListener("keydown", key); window.removeEventListener("resize", hide); document.removeEventListener("scroll", scroll, true); };
  }, [open, hide, id]);
  const inPanel = (node: EventTarget | null) => node instanceof Node && Boolean(document.getElementById(id)?.contains(node));
  const anchorProps = {
    "aria-describedby": open ? id : undefined,
    onPointerEnter: (event: PointerEvent<HTMLElement>) => {
      if (!enabled || event.pointerType === "touch" || !canHover()) return;
      anchor.current = event.currentTarget;
      clear();
      if (!open) showTimer.current = setTimeout(() => setOpen(true), GOAL_PEEK_DELAY_MS);
    },
    onPointerLeave: scheduleHide,
    onPointerDown: hide,
    onFocus: (event: FocusEvent<HTMLElement>) => {
      if (!enabled || !event.currentTarget.matches(":focus-visible")) return;
      anchor.current = event.currentTarget;
      clear();
      setOpen(true);
    },
    onBlur: (event: FocusEvent<HTMLElement>) => { if (!inPanel(event.relatedTarget)) hide(); },
    // Keyboard users scroll a long goal from the card: Page Down / Page Up.
    onKeyDown: (event: ReactKeyboardEvent<HTMLElement>) => {
      if (!open || (event.key !== "PageDown" && event.key !== "PageUp")) return;
      const panel = document.getElementById(id);
      if (!panel) return;
      event.preventDefault();
      panel.scrollBy({ top: (event.key === "PageDown" ? 1 : -1) * panel.clientHeight * 0.8 });
    },
  };
  // Focus can move into the panel (a click to select text); leaving both closes it.
  const panelProps = { id, anchor, onPointerEnter: clear, onPointerLeave: scheduleHide, onBlur: (event: FocusEvent<HTMLElement>) => { if (!inPanel(event.relatedTarget) && event.relatedTarget !== anchor.current) hide(); } };
  return { open: open && enabled, anchorProps, panelProps };
}

function formatTokens(value: number) {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 0 : 1).replace(/\.0$/, "")}M`;
  if (value >= 1_000) return `${Math.round(value / 1_000)}k`;
  return value.toLocaleString();
}

function formatSeconds(value: number) {
  const minutes = Math.round(value / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`;
}

/** Budget rows the goal has: [label, used, limit, shown]. */
export function goalBudgets(goal: ChatGoal, now: number): Array<{ label: string; used: number; limit: number; text: string }> {
  const rows: Array<{ label: string; used: number; limit: number; text: string }> = [];
  if (goal.timeBudgetSeconds) {
    const used = activeSeconds(goal, now);
    rows.push({ label: "Time", used, limit: goal.timeBudgetSeconds, text: `${formatSeconds(used)} / ${formatSeconds(goal.timeBudgetSeconds)}` });
  }
  if (goal.tokenBudget) {
    const used = goal.usage?.totalTokens ?? 0;
    rows.push({ label: "Tokens", used, limit: goal.tokenBudget, text: goal.usageUnknown ? `unknown / ${formatTokens(goal.tokenBudget)}` : `${formatTokens(used)} / ${formatTokens(goal.tokenBudget)}` });
  }
  if (goal.stepBudget) rows.push({ label: "Steps", used: goal.currentStep, limit: goal.stepBudget, text: `${goal.currentStep} / ${goal.stepBudget}` });
  if (goal.childBudget) rows.push({ label: "Subagents", used: goal.childrenStarted, limit: goal.childBudget, text: `${goal.childrenStarted} / ${goal.childBudget}` });
  return rows;
}

function Section({ label, children }: { label: string; children: ReactNode }) {
  return <section className={styles.section}><h3 className={styles.label}>{label}</h3>{children}</section>;
}

/** Goal text keeps its paragraphs and line breaks; the panel scrolls to show all of it. */
function Prose({ text, tone }: { text: string; tone?: "muted" }) {
  const paragraphs = text.trim().split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean);
  return <div className={styles.prose} data-tone={tone}>{paragraphs.map((part, index) => <p key={index}>{part}</p>)}</div>;
}

/** The goal's details, shown beside its board card. */
export function GoalPeekPanel({ api, item, clock, panel }: {
  api: Pick<ApiClient, "getChatGoal">;
  item: ButlerBoardItem;
  clock: number;
  panel: ReturnType<typeof useGoalPeek>["panelProps"];
}) {
  const [state, setState] = useState<{ goal?: ChatGoal; error?: string }>({});
  const box = useRef<HTMLDivElement>(null);
  const revision = item.goal?.revision;
  useEffect(() => {
    let live = true;
    peekGoal(api, item).then(
      (goal) => { if (live) setState({ goal }); },
      (caught: unknown) => {
        void logCaughtDiagnostic("interface.butler_mode.goal_peek_failed", "Butler mode could not read a goal for its hover details.", caught, "butler_mode");
        if (live) setState((current) => ({ goal: current.goal, error: caught instanceof Error ? caught.message : "Core could not read this goal." })); },
    );
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- re-read only when the goal changes
  }, [api, item.sessionId, revision]);
  useLayoutEffect(() => {
    const target = panel.anchor.current?.closest("article") ?? panel.anchor.current;
    if (!box.current || !target) return;
    const card = target.getBoundingClientRect();
    const own = box.current.getBoundingClientRect();
    const gap = 8;
    let left = card.right + gap;
    let top = card.top;
    if (left + own.width > innerWidth - gap) left = card.left - own.width - gap;
    if (left < gap) { left = Math.max(gap, Math.min(innerWidth - own.width - gap, card.left)); top = card.bottom + gap; }
    top = Math.max(gap, Math.min(innerHeight - own.height - gap, top));
    box.current.style.left = `${left}px`;
    box.current.style.top = `${top}px`;
  });
  const goal = state.goal;
  const plan = goal?.plan ?? [];
  // The plan entry the agent named as active; Core's step counter is budget use, not a plan position.
  const step = goal?.activePlanIndex !== undefined && goal.activePlanIndex < plan.length ? goal.activePlanIndex : undefined;
  const budgets = goal ? goalBudgets(goal, clock) : [];
  const note = goal?.supervisorNotes?.at(-1);
  const blocked = goal?.status === "blocked" ? goal.operatorBlockReason?.text ?? goal.blockedReason ?? "No reason recorded." : undefined;
  const waiting = goal?.executionWaiting?.detail;
  const finished = goal && (goal.status === "completed" || goal.status === "cancelled");
  const updated = boardElapsed(item.updatedAt, clock);
  return createPortal(<div ref={box} id={panel.id} role="tooltip" tabIndex={0} className={styles.panel} data-testid="goal-peek" onPointerEnter={panel.onPointerEnter} onPointerLeave={panel.onPointerLeave} onBlur={panel.onBlur}>
    {blocked && <div className={styles.alert}><strong>Blocked</strong><Prose text={blocked} />{goal?.operatorBlockReason && <small className={styles.muted}>{blockReasonByline(goal.operatorBlockReason)}</small>}</div>}
    {!blocked && waiting && <div className={styles.alert}><strong>Waiting</strong><Prose text={waiting} /></div>}
    {goal?.completionProposal && <div className={styles.alert}><strong>Completion waiting for review</strong></div>}
    <Section label="Goal"><Prose text={goal?.objective ?? item.goal?.objective ?? ""} /></Section>
    {finished && goal.completionSummary && <Section label={goal.status === "completed" ? "Completed" : "Cancelled"}><Prose text={goal.completionSummary} tone="muted" /></Section>}
    {!finished && plan.length > 0 && <Section label={step === undefined ? "Plan" : `Plan · step ${step + 1} of ${plan.length}`}>
      <ol className={styles.plan}>{plan.map((entry, index) => <li key={index} data-step={step === undefined ? undefined : index < step ? "done" : index === step ? "current" : undefined} aria-current={index === step ? "step" : undefined}>{entry}</li>)}</ol>
    </Section>}
    {goal && goal.completionCriteria.length > 0 && <Section label={`Done when · ${goal.completionCriteria.length}`}>
      <ul className={styles.criteria}>{goal.completionCriteria.map((entry, index) => <li key={index}>{entry}</li>)}</ul>
    </Section>}
    {budgets.length > 0 && <div className={styles.budgets}>{budgets.map((row) => {
      const ratio = Math.min(1, row.limit ? row.used / row.limit : 0);
      return <div key={row.label} className={styles.budget}>
        <span className={styles.muted}>{row.label}</span>
        <span className={styles.bar} aria-hidden="true"><i style={{ width: `${Math.round(ratio * 100)}%` }} data-high={ratio >= 0.8 ? "true" : undefined} /></span>
        <span>{row.text}</span>
      </div>;
    })}</div>}
    {note && <Section label={`Latest guidance · ${note.author}${boardElapsed(note.createdAt, clock) ? `, ${boardElapsed(note.createdAt, clock)} ago` : ""}`}><Prose text={note.text} tone="muted" /></Section>}
    {!goal && !state.error && <p className={styles.muted}>Reading the goal…</p>}
    {state.error && <p className={styles.error}>{state.error}</p>}
    {goal && <div className={styles.foot}>
      <span>{budgets.length ? goal.childrenStarted ? `${goal.childrenStarted} ${goal.childrenStarted === 1 ? "subagent" : "subagents"} started` : "" : "No budget set"}</span>
      {updated && <span>Updated {updated} ago</span>}
    </div>}
  </div>, document.body);
}
