import { ContextHelp } from "./ContextHelp";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Copy, Network, Plus, RotateCcw, X } from "lucide-react";
import type { ApiClient } from "../api/client";
import {
  BUTLER_GOAL_MODELS_CHANGED_EVENT,
  getButlerGoalModels,
  routeGoalRuntime,
  saveButlerGoalModels,
  type ButlerGoalModels,
  type CyberAccessProgram,
  type GoalModelChoice,
  type GoalModelRow,
  type GoalModelRuntime,
  type GoalModelsGoal,
  type GoalStageHandoff,
} from "../api/butlerGoalModels";
import { REASONING_EFFORTS, SUBAGENT_EFFORTS, type HarnessProfile, type ProviderHealth } from "../api/types";
import { providerPickableModels } from "../api/providerRuntime";
import { logCaughtDiagnostic } from "../diagnostics/logger";
import { useWorkspace } from "../state/WorkspaceContext";
import { announceSettingsSaved } from "./SettingsSaveFeedback";
import { Timestamp } from "./Timestamp";
import styles from "./ButlerGoalModelsSettings.module.css";

type Part = "main" | "subagents" | "deep_subagents" | "fallback";
/** In the editor a just-added model slot is null until a model is picked. */
type DraftRow = Omit<GoalModelRow, "alternatives"> & { alternatives?: (GoalModelChoice | null)[] };
type Rows = { default: DraftRow; stages: Record<string, DraftRow> };
const MAX_MODELS = 16;

const CYBER_LABELS: Record<CyberAccessProgram, string> = {
  standard: "Standard",
  daybreakBlue: "Daybreak Blue",
  daybreakRed: "Daybreak Red",
};
const WHEN_LABELS: Record<GoalModelsGoal["when"], string> = {
  locked: "Pinned by you",
  pinned: "Pinned",
  after_running_turn: "After running turn",
  next_check_in: "Next check-in",
  next_turn: "Next turn",
};
const GOALS_SHOWN = 8;
const CHECK_IN_DEFAULT = 150;

function key(label: string): string {
  return label.trim().replace(/\s+/g, " ").toLocaleLowerCase();
}

function rowsFrom(data: ButlerGoalModels): Rows {
  const stages: Record<string, DraftRow> = {};
  for (const row of data.stages) stages[key(row.stage)] = { ...row };
  return { default: { stage: "", ...(data.default ?? {}) }, stages };
}

/** What Core stores: no blank lines, and nothing until the condition is written. */
function cleanHandoff(handoff?: GoalStageHandoff | null): GoalStageHandoff | undefined {
  const check = handoff?.entry_check.trim();
  if (!check) return undefined;
  return { entry_check: check, completion_criteria: (handoff?.completion_criteria ?? []).map((line) => line.trim()).filter(Boolean) };
}

function missesCheck(row: DraftRow): boolean {
  return Boolean(row.main && row.handoff && !row.handoff.entry_check.trim());
}

function payload(rows: Rows, order: string[]): { default: GoalModelRow | null; stages: GoalModelRow[] } {
  const clean = (row: DraftRow): GoalModelRow => {
    const alternatives = row.main ? (row.alternatives ?? []).filter((item): item is GoalModelChoice => Boolean(item)) : [];
    const handoff = row.main ? cleanHandoff(row.handoff) : undefined;
    return {
      stage: row.stage,
      main: row.main ?? null,
      alternatives,
      subagents: row.main ? row.subagents ?? null : null,
      deep_subagents: row.main ? row.deep_subagents ?? null : null,
      fallback: hasHarness(row) ? row.fallback ?? null : null,
      ...(handoff ? { handoff } : {}),
    };
  };
  return {
    default: rows.default.main ? clean({ ...rows.default, stage: "" }) : null,
    stages: order.map((label) => rows.stages[key(label)]).filter((row): row is DraftRow => Boolean(row?.main)).map(clean),
  };
}

function hasHarness(row?: DraftRow): boolean {
  return Boolean(row?.main) && [row!.main, ...(row!.alternatives ?? [])].some((item) => item?.backend === "harness");
}

/** What the operator edits here; Core's applied time, goals and counts change without touching it. */
function sameSetting(a: ButlerGoalModels, b: ButlerGoalModels): boolean {
  const setting = (data: ButlerGoalModels) => {
    const rows = rowsFrom(data);
    return JSON.stringify([payload(rows, Object.keys(rows.stages).sort()), data.bulk_check_in_tool_calls ?? CHECK_IN_DEFAULT]);
  };
  return setting(a) === setting(b);
}

interface Choice {
  value: string;
  runtime: GoalModelRuntime;
}

function encode(runtime: Pick<GoalModelRuntime, "backend" | "profile_id" | "model">): string {
  return `${runtime.backend}|${runtime.profile_id}|${runtime.model}`;
}

function harnessOption(harnesses: HarnessProfile[], runtime?: GoalModelRuntime | null) {
  if (runtime?.backend !== "harness") return undefined;
  return harnesses.find((item) => item.id === runtime.profile_id)?.modelOptions?.find((item) => item.model === runtime.model);
}

function effortsFor(harnesses: HarnessProfile[], runtime?: GoalModelRuntime | null): string[] {
  if (!runtime) return [];
  if (runtime.backend === "provider") return REASONING_EFFORTS.filter((item) => item !== "minimal");
  return harnessOption(harnesses, runtime)?.reasoningEfforts.map((item) => item.id) ?? [];
}

export function unavailable(runtime: GoalModelRuntime | null | undefined, harnesses: HarnessProfile[], providers: ProviderHealth[]): string | undefined {
  if (!runtime) return undefined;
  const profile = runtime.backend === "harness"
    ? harnesses.find((item) => item.id === runtime.profile_id)
    : providers.find((item) => item.id === runtime.profile_id);
  if (!profile) return "This profile no longer exists. Goals keep their runtime until you pick another.";
  if (profile.hold) return `${profile.name} is held. Goals keep their runtime until you pick another.`;
  if (!profile.enabled) return `${profile.name} is disabled. Goals keep their runtime until you pick another.`;
  if (profile.models.length && !profile.models.includes(runtime.model)) return `${profile.name} no longer offers ${runtime.model}.`;
  return undefined;
}

export function RuntimePicker({ id, label, value, empty, harnesses, providers, disabled, modelOnly = false, allowCyberAccess = false, forSubagents = false, onChange }: {
  id: string;
  label: string;
  value?: GoalModelRuntime | null;
  empty: string;
  harnesses: HarnessProfile[];
  providers: ProviderHealth[];
  disabled?: boolean;
  /** Pick a model without effort; independent reviewers may still choose cyber access. */
  modelOnly?: boolean;
  allowCyberAccess?: boolean;
  /** Offer only the efforts Core can run subagents at. */
  forSubagents?: boolean;
  onChange: (runtime: GoalModelRuntime | null) => void;
}) {
  const groups = useMemo(() => {
    const ready = <T extends { enabled: boolean; hold?: unknown; models: string[] }>(items: T[]) => items.filter((item) => item.enabled && !item.hold && item.models.length);
    return [
      { kind: "Harness", items: ready(harnesses).map((profile) => ({ name: profile.name, choices: profile.models.map((model): Choice => {
        const runtime: GoalModelRuntime = { backend: "harness", profile_id: profile.id, model };
        return { value: encode(runtime), runtime };
      }) })) },
      { kind: "Provider", items: ready(providers.map((profile) => ({ ...profile, models: providerPickableModels(profile) }))).map((profile) => ({ name: profile.name, choices: profile.models.map((model): Choice => {
        const runtime: GoalModelRuntime = { backend: "provider", profile_id: profile.id, model };
        return { value: encode(runtime), runtime };
      }) })) },
    ];
  }, [harnesses, providers]);
  const current = value ? encode(value) : "";
  const listed = groups.some((group) => group.items.some((item) => item.choices.some((choice) => choice.value === current)));
  const runs = (effort: string) => !forSubagents || (SUBAGENT_EFFORTS as string[]).includes(effort);
  const efforts = modelOnly ? [] : effortsFor(harnesses, value).filter(runs);
  // Subagents take their goal's cyber access.
  const programs = forSubagents || (modelOnly && !allowCyberAccess) ? [] : harnessOption(harnesses, value)?.cyberAccessPrograms ?? [];
  const warning = unavailable(value, harnesses, providers);
  const pick = (encoded: string) => {
    if (!encoded) { onChange(null); return; }
    const [backend, profileId, ...model] = encoded.split("|");
    const runtime: GoalModelRuntime = { backend: backend as GoalModelRuntime["backend"], profile_id: profileId, model: model.join("|") };
    const option = harnessOption(harnesses, runtime);
    const preset = option?.defaultReasoningEffort;
    if (!modelOnly) runtime.effort = backend === "harness" ? preset && runs(preset) ? preset : null : value?.backend === "provider" ? value.effort ?? null : null;
    onChange(runtime);
  };
  return <div className={styles.picker}>
    <select id={id} aria-label={label} value={current} disabled={disabled} onChange={(event) => pick(event.target.value)}>
      <option value="">{empty}</option>
      {value && !listed && <option value={current}>{value.model} (unavailable)</option>}
      {groups.flatMap((group) => group.items.map((item) => <optgroup key={`${group.kind}:${item.name}`} label={`${group.kind} · ${item.name}`}>
        {item.choices.map((choice) => <option key={choice.value} value={choice.value}>{choice.runtime.model}</option>)}
      </optgroup>))}
    </select>
    {value && efforts.length > 0 && <select aria-label={`${label} effort`} value={value.effort ?? ""} disabled={disabled} onChange={(event) => onChange({ ...value, effort: event.target.value || null })}>
      <option value="">Default effort</option>
      {value.effort && !efforts.includes(value.effort) && <option value={value.effort}>{value.effort} (unavailable)</option>}
      {efforts.map((effort) => <option key={effort} value={effort}>{effort}</option>)}
    </select>}
    {value && programs.length > 0 && <select aria-label={`${label} cyber access`} value={value.cyber_access_program ?? ""} disabled={disabled} onChange={(event) => onChange({ ...value, cyber_access_program: (event.target.value || null) as CyberAccessProgram | null })}>
      <option value="">Automatic access</option>
      {programs.map((program) => <option key={program} value={program}>{CYBER_LABELS[program]}</option>)}
    </select>}
    {warning && <p className={styles.warning} role="status">{warning}</p>}
  </div>;
}

/**
 * Settings → Automation → Goal models: a runtime per Work stage for goals.
 * Saving changes nothing at once; Butler's next scheduled check-in applies
 * it, and each goal moves at its next turn. Core owns every saved value.
 */
export function ButlerGoalModelsSettings({ api, previewMode = false }: { api?: ApiClient; previewMode?: boolean }) {
  const { harnesses, providers } = useWorkspace();
  const [data, setData] = useState<ButlerGoalModels>();
  // The setting the edits started from. Save sends its revision, so a change made elsewhere is a conflict, not overwritten.
  const [base, setBase] = useState<ButlerGoalModels>();
  const [rows, setRows] = useState<Rows>({ default: { stage: "" }, stages: {} });
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [refreshKey, setRefreshKey] = useState(0);
  const [allGoals, setAllGoals] = useState(false);
  const [pinning, setPinning] = useState<string>();
  const [checkIn, setCheckIn] = useState<string>(String(CHECK_IN_DEFAULT));

  const untickedRef = useRef<Record<string, GoalStageHandoff>>({});
  const editsRef = useRef<{ base?: ButlerGoalModels; edited: boolean }>({ edited: false });

  const adopt = useCallback((next: ButlerGoalModels) => {
    untickedRef.current = {};
    setBase(next);
    setRows(rowsFrom(next));
    setCheckIn(String(next.bulk_check_in_tool_calls ?? CHECK_IN_DEFAULT));
  }, []);

  const load = useCallback((signal?: AbortSignal) => {
    if (!api || previewMode) return Promise.resolve();
    setLoading(true);
    return getButlerGoalModels(api, signal)
      .then((next) => {
        if (signal?.aborted) return;
        setData(next);
        const { base: editedFrom, edited } = editsRef.current;
        // Pinning a goal or a change elsewhere rereads Core; unsaved edits stay until Save or Discard.
        if (!edited || !editedFrom) adopt(next);
        else if (sameSetting(editedFrom, next)) setBase(next);
        setError(undefined);
      })
      .catch((caught) => {
        if (signal?.aborted) return;
        void logCaughtDiagnostic("interface.butler_goal_models.load_failed", "Goal models could not be loaded.", caught, "butler");
        setError(caught instanceof Error ? caught.message : "Could not load goal models.");
      })
      .finally(() => { if (!signal?.aborted) setLoading(false); });
  }, [adopt, api, previewMode]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, refreshKey]);

  useEffect(() => {
    const refresh = () => setRefreshKey((current) => current + 1);
    window.addEventListener(BUTLER_GOAL_MODELS_CHANGED_EVENT, refresh);
    return () => window.removeEventListener(BUTLER_GOAL_MODELS_CHANGED_EVENT, refresh);
  }, []);

  const order = useMemo(() => {
    const labels = (data?.stage_catalog ?? []).map((item) => item.label);
    const known = new Set(labels.map(key));
    for (const row of data?.stages ?? []) if (!known.has(key(row.stage))) { labels.push(row.stage); known.add(key(row.stage)); }
    return labels;
  }, [data]);
  const catalog = useMemo(() => new Map((data?.stage_catalog ?? []).map((item) => [key(item.label), item])), [data]);
  const checkInValue = /^\d{1,6}$/.test(checkIn.trim()) ? Math.min(Number(checkIn.trim()), 100_000) : undefined;
  const checkInChanged = Boolean(base) && checkInValue !== undefined && checkInValue !== (base!.bulk_check_in_tool_calls ?? CHECK_IN_DEFAULT);
  const rowsChanged = Boolean(base) && JSON.stringify(payload(rows, order)) !== JSON.stringify(payload(rowsFrom(base!), order));
  const dirty = checkInChanged || rowsChanged;
  // Edits that cannot be saved yet: a model slot without a model, or a check-in that is not a number.
  const unfinished = Boolean(base) && (checkInValue === undefined || [rows.default, ...Object.values(rows.stages)].some((row) => row.alternatives?.includes(null)));
  const missingCheck = Boolean(base) && Object.values(rows.stages).some(missesCheck);
  const edited = dirty || unfinished || missingCheck;
  editsRef.current = { base, edited };
  const changedElsewhere = Boolean(base && data) && !sameSetting(base!, data!);
  const editable = Boolean(api) && !previewMode && !loading && !saving && Boolean(data);

  const change = (label: string | null, edit: (row: DraftRow) => DraftRow) => {
    setNotice(undefined);
    setRows((current) => {
      if (label === null) return { ...current, default: edit(current.default) };
      const existing = current.stages[key(label)] ?? { stage: label };
      return { ...current, stages: { ...current.stages, [key(label)]: edit({ ...existing, stage: existing.stage || label }) } };
    });
  };
  const update = (label: string | null, part: Part, runtime: GoalModelRuntime | null) => change(label, (row) => {
    // Clearing the first model promotes the next listed one.
    if (part === "main" && !runtime && row.alternatives?.length) {
      const [next, ...rest] = row.alternatives;
      return { ...row, main: next, alternatives: rest };
    }
    return { ...row, [part]: runtime };
  });
  const setAlternative = (label: string | null, index: number, runtime: GoalModelRuntime | null | undefined) => change(label, (row) => {
    const list = [...(row.alternatives ?? [])];
    if (runtime === undefined) list.splice(index, 1); else list[index] = runtime;
    return { ...row, alternatives: list };
  });

  const setHandoff = (label: string, handoff: GoalStageHandoff | null) => change(label, (row) => ({ ...row, handoff }));
  // Ticking again brings back what was there, so an accidental untick loses nothing.
  const toggleHandoff = (label: string, on: boolean) => {
    const current = rows.stages[key(label)]?.handoff;
    if (!on && current) untickedRef.current[key(label)] = current;
    setHandoff(label, on ? untickedRef.current[key(label)] ?? { entry_check: "", completion_criteria: [] } : null);
  };

  const save = async () => {
    if (!api || !base) return;
    setSaving(true);
    setError(undefined);
    try {
      const next = await saveButlerGoalModels(api, payload(rows, order), base.revision, checkInChanged ? checkInValue : undefined);
      setData(next);
      adopt(next);
      setNotice(rowsChanged ? "Saved. Butler applies it at its next check-in." : "Saved. The bulk check-in applies now.");
      announceSettingsSaved("Goal models saved");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_goal_models.save_failed", "Goal models could not be saved.", caught, "butler");
      setError(caught instanceof Error ? caught.message : "Could not save goal models.");
    } finally {
      setSaving(false);
    }
  };

  const pin = async (goal: GoalModelsGoal) => {
    if (!api) return;
    setPinning(goal.session_id);
    setError(undefined);
    try {
      await routeGoalRuntime(api, goal.session_id, goal.locked ? "auto" : "release");
      await load();
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_goal_models.pin_failed", "A goal could not be pinned or unpinned.", caught, "butler");
      setError(caught instanceof Error ? `${goal.title}: ${caught.message}` : "Could not change the goal's pin.");
    } finally {
      setPinning(undefined);
    }
  };

  const copyTemplate = () => {
    if (!data) return;
    void navigator.clipboard?.writeText(data.template).then(() => setNotice("Template copied."), () => setNotice(`Copy ${data.template} into BUTLER.md.`));
  };

  /** A picked model keeps its line's own subagents. */
  const keepOwn = (next: GoalModelRuntime | null, previous?: GoalModelChoice | null): GoalModelChoice | null =>
    next && previous?.subagents ? { ...next, subagents: previous.subagents } : next;
  const ownToggle = (name: string, choice: GoalModelChoice, set: (choice: GoalModelChoice) => void) => {
    const { subagents, ...model } = choice;
    return <button type="button" className="icon-button subtle" disabled={!editable} aria-label={`Own subagents for ${name}`} aria-pressed={Boolean(subagents)} title={subagents ? "Use the stage's subagents" : "Own subagents"}
      onClick={() => set(subagents ? model : { ...model, subagents: { backend: model.backend, profile_id: model.profile_id, model: model.model, effort: null } })}>
      <Network size={14} aria-hidden="true" />
    </button>;
  };
  const ownPicker = (id: string, name: string, choice: GoalModelChoice, set: (choice: GoalModelChoice) => void) => {
    const { subagents, ...model } = choice;
    return subagents ? <div className={styles.own}>
      <span className={styles.ownLabel}>Its subagents</span>
      <RuntimePicker id={`${id}-subagents`} label={`${name} subagents`} value={subagents} empty="Use the stage's subagents" harnesses={harnesses} providers={providers} disabled={!editable} forSubagents onChange={(next) => set(next ? { ...model, subagents: next } : model)} />
    </div> : null;
  };

  const renderRow = (label: string | null) => {
    const row = label === null ? rows.default : rows.stages[key(label)];
    const name = label ?? "Any stage";
    const idBase = `goal-models-${label === null ? "default" : key(label).replace(/[^a-z0-9]+/g, "-")}`;
    const stage = label === null ? undefined : catalog.get(key(label));
    const inherits = label !== null && !row?.main;
    const alternatives = row?.alternatives ?? [];
    const spread = stage?.on_models ?? [];
    return <div className={`${styles.row} ${styles.goalRow}`} role="row" key={idBase} data-stage={name}>
      <div className={styles.stage} role="rowheader">
        <strong>{name}</strong>
        <small>{label === null ? "Default, and every new goal" : stage ? `${stage.goals} ${stage.goals === 1 ? "goal" : "goals"} · ${stage.projects} ${stage.projects === 1 ? "project" : "projects"}` : "Not in any project's Work stages"}</small>
      </div>
      <div role="cell" className={`${styles.cell} ${styles.modelControls}`}>
        <span className={styles.cellLabel}>Models<small>First is preferred</small></span>
        <ol className={styles.models}>
          <li>
            {alternatives.length > 0 && <span className={styles.rank} aria-hidden="true">1</span>}
            <RuntimePicker id={`${idBase}-main`} label={`${name} main agent`} value={row?.main} empty={label === null ? "Not set (goals keep theirs)" : "Use Any stage"} harnesses={harnesses} providers={providers} disabled={!editable} onChange={(runtime) => update(label, "main", keepOwn(runtime, row?.main))} />
            {row?.main && ownToggle(`${name} main agent`, row.main, (next) => update(label, "main", next))}
            {row?.main && ownPicker(`${idBase}-main`, `${name} main agent`, row.main, (next) => update(label, "main", next))}
          </li>
          {alternatives.map((runtime, index) => <li key={index}>
            <span className={styles.rank} aria-hidden="true">{index + 2}</span>
            <RuntimePicker id={`${idBase}-model-${index + 2}`} label={`${name} model ${index + 2}`} value={runtime} empty="Choose a model" harnesses={harnesses} providers={providers} disabled={!editable} onChange={(next) => setAlternative(label, index, keepOwn(next, runtime))} />
            {runtime && ownToggle(`${name} model ${index + 2}`, runtime, (next) => setAlternative(label, index, next))}
            <button type="button" className="icon-button subtle" disabled={!editable} onClick={() => setAlternative(label, index, undefined)} aria-label={`Remove ${name} model ${index + 2}`} title="Remove model"><X size={14} aria-hidden="true" /></button>
            {runtime && ownPicker(`${idBase}-model-${index + 2}`, `${name} model ${index + 2}`, runtime, (next) => setAlternative(label, index, next))}
          </li>)}
        </ol>
        {row?.main && alternatives.length + 1 < MAX_MODELS && <button type="button" className={`button quiet ${styles.add}`} disabled={!editable} onClick={() => setAlternative(label, alternatives.length, null)} aria-label={`Add a model to ${name}`}><Plus size={14} aria-hidden="true" /> Add model</button>}
        {spread.length > 0 && (alternatives.length > 0 || spread.length > 1) && <small className={styles.muted}>{spread.map((item) => `${item.goals} on ${item.label}`).join(" · ")}</small>}
      </div>
      <div role="cell" className={styles.cell}>
        <span className={styles.cellLabel}>Subagents</span>
        {inherits ? <span className={styles.muted}>Use Any stage</span> : <div className={styles.tiers}>
          <div className={styles.tier}>
            <span className={styles.tierLabel} title="Sweeps, command runs, log and index pulls, mechanical edits">Bulk</span>
            <RuntimePicker id={`${idBase}-subagents`} label={`${name} bulk subagents`} value={row?.subagents} empty="Same as main agent" harnesses={harnesses} providers={providers} disabled={!editable || !row?.main} forSubagents onChange={(runtime) => update(label, "subagents", runtime)} />
          </div>
          <div className={styles.tier}>
            <span className={styles.tierLabel} title="Proofs, root-causing, exploit reasoning, reviews">Deep</span>
            <RuntimePicker id={`${idBase}-deep-subagents`} label={`${name} deep subagents`} value={row?.deep_subagents} empty="Same as Bulk" harnesses={harnesses} providers={providers} disabled={!editable || !row?.main} forSubagents onChange={(runtime) => update(label, "deep_subagents", runtime)} />
          </div>
        </div>}
      </div>
      <div role="cell" className={styles.cell}>
        <span className={styles.cellLabel}>If rate-limited</span>
        {inherits ? <span className={styles.muted}>Use Any stage</span> : !hasHarness(row) ? <span className={styles.muted}>{row?.main ? "Harness only" : "None"}</span> : <RuntimePicker id={`${idBase}-fallback`} label={`${name} when rate-limited`} value={row?.fallback} empty="None" harnesses={harnesses} providers={providers} disabled={!editable} onChange={(runtime) => update(label, "fallback", runtime)} />}
      </div>
      {label !== null && row?.main && <div role="cell" className={styles.cell}>
        <span className={styles.cellLabel}>Own goal</span>
        <label className={styles.toggle}>
          <input type="checkbox" checked={Boolean(row.handoff)} disabled={!editable} onChange={(event) => toggleHandoff(label, event.target.checked)} aria-label={`Open a goal of its own for work at ${name}`} />
          <span>Open a goal of its own for work at this stage</span>
        </label>
        {row.handoff && <div className={styles.handoff}>
          <label htmlFor={`${idBase}-entry-check`}>
            <span>A reviewer must confirm</span>
            <textarea id={`${idBase}-entry-check`} aria-label={`${name}: a reviewer must confirm`} rows={3} maxLength={4000} required value={row.handoff.entry_check} disabled={!editable} aria-invalid={missesCheck(row)} aria-describedby={`${idBase}-entry-check-hint`} onChange={(event) => setHandoff(label, { ...row.handoff!, entry_check: event.target.value })} />
            <small id={`${idBase}-entry-check-hint`} className={missesCheck(row) ? styles.warning : undefined}>{missesCheck(row) ? "Write what must be true before the goal opens." : "A fresh reviewer checks this before the goal opens."}</small>
          </label>
          <label htmlFor={`${idBase}-done-when`}>
            <span>Done when · one per line</span>
            <textarea id={`${idBase}-done-when`} aria-label={`${name}: done when, one per line`} rows={3} value={(row.handoff.completion_criteria ?? []).join("\n")} disabled={!editable} aria-describedby={`${idBase}-done-when-hint`} onChange={(event) => setHandoff(label, { ...row.handoff!, completion_criteria: event.target.value.split("\n") })} />
            <small id={`${idBase}-done-when-hint`}>Used unless Butler gives the goal its own.</small>
          </label>
        </div>}
      </div>}
    </div>;
  };

  const goals = data?.goals ?? [];
  const shownGoals = allGoals ? goals : goals.slice(0, GOALS_SHOWN);

  return <section className="settings-section" id="butler-goal-models-settings" aria-labelledby="butler-goal-models-title">
    <div className="section-heading">
      <div>
        <h2 id="butler-goal-models-title">Goal models</h2>
        <ContextHelp label="How Butler chooses a model"><p>The models each goal may run on, by its Work stage, first preferred. A goal on any listed model stays there, so Butler can move goals between them by quota and credits. Butler applies a change at its next check-in; a goal on none of them switches to the first after its running turn.</p></ContextHelp>
      </div>
      <div className={styles.actions}>
        <button type="button" className="icon-button subtle" disabled={!(edited || changedElsewhere) || saving} onClick={() => data && adopt(data)} aria-label="Discard goal model changes" title="Discard changes"><RotateCcw size={16} aria-hidden="true" /></button>
        <button type="button" className="button primary" disabled={!dirty || missingCheck || !editable} onClick={() => void save()}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </div>
    {error && <p className="form-error" role="alert">{error}</p>}
    {notice && <p className="setup-footnote" role="status">{notice}</p>}
    {changedElsewhere && <p className={styles.warning} role="status">Goal models changed elsewhere. Discard your changes to load the saved ones.</p>}
    {loading && !data && <p className="setup-footnote">Reading goal models…</p>}
    {data && <>
      {data.environment_policy && <p className={styles.warning} role="status">Core's service environment sets goal routing (NEBULA_GOAL_RUNTIME_ROUTING), so it wins over these rows until it is turned off.</p>}
      <p className={styles.status} aria-live="polite">
        {data.pending_apply
          ? <>Saved <Timestamp value={data.saved_at} /> · applies at Butler's next check-in{data.next_check_at ? <> (<Timestamp value={data.next_check_at} />)</> : null}</>
          : data.applied_at ? <>Applied at check-in <Timestamp value={data.applied_at} /></> : <>Not set. Goals keep the runtime they start on.</>}
        {" · "}{data.counts.off_model} {data.counts.off_model === 1 ? "goal" : "goals"} off their model · {data.counts.pinned} pinned
      </p>
      <div className={styles.table} role="table" aria-label="Goal models by Work stage">
        <div className={`${styles.row} ${styles.goalRow} ${styles.header}`} role="row">
          <span role="columnheader">Stage</span><span role="columnheader">Models · first is preferred</span><span role="columnheader">Subagents · bulk and deep</span><span role="columnheader">If rate-limited</span><span role="columnheader">Own goal</span>
        </div>
        {renderRow(null)}
        {order.map((label) => renderRow(label))}
        {!order.length && <p className={styles.empty}>No project has Work stages yet. Every goal uses Any stage; add stages on the Work page.</p>}
      </div>
      <label className={styles.checkIn} htmlFor="goal-models-bulk-check-in">
        <span>Bulk check-in: tell Butler when a bulk subagent has made</span>
        <input id="goal-models-bulk-check-in" type="number" inputMode="numeric" min={0} max={100000} step={1} value={checkIn} disabled={!editable} aria-invalid={checkInValue === undefined} aria-describedby="goal-models-bulk-check-in-hint" onChange={(event) => { setNotice(undefined); setCheckIn(event.target.value); }} />
        <span id="goal-models-bulk-check-in-hint">tool calls without a report or message. 0 turns it off; it never stops the subagent.</span>
      </label>
      {goals.length > 0 && <div className={styles.goals}>
        <h3>Goals not on their stage's model <span className={styles.count}>{goals.length}</span></h3>
        <ul>
          {shownGoals.map((goal) => <li key={goal.session_id}>
            <div>
              <strong>{goal.title}</strong>
              <small>{goal.project_name} · {goal.stage ?? "Any stage"} · {goal.from} → {goal.to}</small>
            </div>
            <span className={styles.when} data-when={goal.when}>{goal.when === "locked" && goal.pinned_by === "butler" ? "Pinned by Butler" : WHEN_LABELS[goal.when]}</span>
            <button type="button" className="button quiet" disabled={pinning === goal.session_id || !api || previewMode} onClick={() => void pin(goal)} aria-label={goal.locked ? `Unpin ${goal.title}` : `Pin ${goal.title} to its current model`} title={goal.locked ? "Unpin: Butler and routing may move it again" : "Pin to its current model. Butler's quota moves, routing and failover won't change its model or effort."}>
              {goal.locked ? "Unpin" : "Pin"}
            </button>
          </li>)}
        </ul>
        {goals.length > GOALS_SHOWN && <button type="button" className="button quiet" onClick={() => setAllGoals((current) => !current)}>{allGoals ? "Show fewer" : `Show all ${goals.length}`}</button>}
      </div>}
      <div className={styles.template}>
        <h3>In BUTLER.md</h3>
        <p>Put this line where BUTLER.md lists models; Core fills it from the applied rows.</p>
        <div className={styles.code}>
          <code>{data.template}</code>
          <button type="button" className="icon-button subtle" onClick={copyTemplate} aria-label="Copy BUTLER.md template" title="Copy"><Copy size={16} aria-hidden="true" /></button>
        </div>
        {data.template_in_butler_md !== null && <p className={styles.found} data-found={data.template_in_butler_md}>{data.template_in_butler_md ? "Found in BUTLER.md" : "Not in BUTLER.md yet"}</p>}
        <details>
          <summary>What Butler sees</summary>
          <pre>{data.preview}</pre>
        </details>
      </div>
    </>}
  </section>;
}
