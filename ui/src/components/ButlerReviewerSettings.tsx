import { ContextHelp } from "./ContextHelp";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Plus, RotateCcw, X } from "lucide-react";
import { ApiError, type ApiClient } from "../api/client";
import { BUTLER_GOAL_MODELS_CHANGED_EVENT, type GoalModelRuntime } from "../api/butlerGoalModels";
import {
  getButlerReviewerModels,
  saveButlerReviewerModels,
  type ButlerReviewerModels,
  type ReviewerRow,
  type ReviewerRuntime,
} from "../api/butlerReviewerModels";
import { logCaughtDiagnostic } from "../diagnostics/logger";
import { useWorkspace } from "../state/WorkspaceContext";
import { RuntimePicker, unavailable } from "./ButlerGoalModelsSettings";
import { announceSettingsSaved } from "./SettingsSaveFeedback";
import { Timestamp } from "./Timestamp";
import styles from "./ButlerGoalModelsSettings.module.css";

/** In the editor a just-added reviewer slot is null until a model is picked. */
type Draft = (ReviewerRuntime | null)[];
type Rows = { default: Draft; stages: Record<string, Draft> };
const MAX_REVIEWERS = 8;
const SKIP_LABELS: Record<string, string> = {
  reviewer_quota_exhausted: "usage limit",
  reviewer_failed: "failed",
  reviewer_disabled: "disabled",
  reviewer_missing: "removed",
  reviewer_model_not_allowed: "model not offered",
  reviewer_privacy_not_authorized: "not allowed sensitive data",
  invalid_model_output: "unreadable verdict",
};

function key(label: string): string {
  return label.trim().replace(/\s+/g, " ").toLocaleLowerCase();
}

function rowsFrom(data: ButlerReviewerModels): Rows {
  const stages: Record<string, Draft> = {};
  for (const row of data.stages) stages[key(row.stage)] = [...row.reviewers];
  return { default: [...(data.default?.reviewers ?? [])], stages };
}

function clean(list: Draft | undefined): ReviewerRuntime[] {
  return (list ?? []).filter((item): item is ReviewerRuntime => Boolean(item))
    .map(({ backend, profile_id, model, cyber_access_program }) => ({
      backend, profile_id, model,
      ...(cyber_access_program ? { cyber_access_program } : {}),
    }));
}

/** The rows as edited, including a slot whose model is not picked yet. */
function draftKey(rows: Rows): string {
  const slots = (list: Draft) => list.map((item) => clean([item])[0] ?? null);
  return JSON.stringify([slots(rows.default), Object.entries(rows.stages).filter(([, list]) => list.length)
    .sort(([left], [right]) => left < right ? -1 : 1).map(([stage, list]) => [stage, slots(list)])]);
}

function payload(rows: Rows, order: string[]): { default: ReviewerRow | null; stages: ReviewerRow[] } {
  const first = clean(rows.default);
  return {
    default: first.length ? { stage: "", reviewers: first } : null,
    stages: order.map((label) => ({ stage: label, reviewers: clean(rows.stages[key(label)]) })).filter((row) => row.reviewers.length),
  };
}

function skipLabel(code: string): string {
  return SKIP_LABELS[code] ?? code.replace(/^reviewer_/, "").replace(/_/g, " ");
}

/**
 * Settings → Automation → Independent reviewer: the models that review a goal
 * before Butler closes it, per Work stage, tried in order. Core reads the
 * saved rows on every review, so a change needs no restart.
 */
export function ButlerReviewerSettings({ api, previewMode = false }: { api?: ApiClient; previewMode?: boolean }) {
  const { harnesses, providers } = useWorkspace();
  const [data, setData] = useState<ButlerReviewerModels>();
  const [rows, setRows] = useState<Rows>({ default: [], stages: {} });
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [refreshKey, setRefreshKey] = useState(0);
  // Reviewers saved elsewhere while this form holds unsaved rows. The rows
  // stay; saving them replaces these only after the operator was told.
  const [newer, setNewer] = useState<ButlerReviewerModels>();
  const held = useRef({ data, rows });
  held.current = { data, rows };

  const load = useCallback((signal?: AbortSignal) => {
    if (!api || previewMode) return Promise.resolve();
    setLoading(true);
    return getButlerReviewerModels(api, signal)
      .then((next) => {
        if (signal?.aborted) return;
        setError(undefined);
        const { data: base, rows: draft } = held.current;
        // A read that started before a save can answer after it.
        if (base && next.revision < base.revision) return;
        if (base && draftKey(draft) !== draftKey(rowsFrom(base))) {
          if (next.revision !== base.revision) { setNewer(next); return; }
          // Keep a stage that left the catalog while it has unsaved reviewers.
          const listed = new Set(next.stage_catalog.map((item) => key(item.label)));
          setData({ ...next, stage_catalog: [...next.stage_catalog, ...base.stage_catalog.filter((item) => !listed.has(key(item.label)) && draft.stages[key(item.label)]?.length)] });
          return;
        }
        setNewer(undefined);
        setData(next);
        setRows(rowsFrom(next));
      })
      .catch((caught) => {
        if (signal?.aborted) return;
        void logCaughtDiagnostic("interface.butler_reviewer_models.load_failed", "Independent reviewers could not be loaded.", caught, "butler");
        setError(caught instanceof Error ? caught.message : "Could not load reviewers.");
      })
      .finally(() => { if (!signal?.aborted) setLoading(false); });
  }, [api, previewMode]);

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
  const recent = useMemo(() => new Map((data?.recent.stages ?? []).map((item) => [key(item.stage), item])), [data]);
  const dirty = Boolean(data) && JSON.stringify(payload(rows, order)) !== JSON.stringify(payload(rowsFrom(data!), order));
  const editable = Boolean(api) && !previewMode && !loading && !saving && Boolean(data);

  const change = (label: string | null, edit: (list: Draft) => Draft) => {
    setNotice(undefined);
    setRows((current) => label === null
      ? { ...current, default: edit(current.default) }
      : { ...current, stages: { ...current.stages, [key(label)]: edit(current.stages[key(label)] ?? []) } });
  };
  const discard = () => {
    const saved = newer ?? data;
    if (!saved) return;
    setNewer(undefined);
    setData(saved);
    setRows(rowsFrom(saved));
  };
  const setReviewer = (label: string | null, index: number, runtime: ReviewerRuntime | null | undefined) => change(label, (list) => {
    const next = [...list];
    if (runtime === undefined) next.splice(index, 1); else next[index] = runtime;
    return next;
  });

  const save = async () => {
    if (!api || !data) return;
    setSaving(true);
    setError(undefined);
    try {
      const next = await saveButlerReviewerModels(api, payload(rows, order), (newer ?? data).revision);
      setNewer(undefined);
      setData(next);
      setRows(rowsFrom(next));
      setNotice("Saved. The next review uses it.");
      announceSettingsSaved("Independent reviewers saved");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_reviewer_models.save_failed", "Independent reviewers could not be saved.", caught, "butler");
      // Someone else saved first: read theirs, so the operator chooses.
      if (caught instanceof ApiError && caught.status === 409) await load();
      else setError(caught instanceof Error ? caught.message : "Could not save reviewers.");
    } finally {
      setSaving(false);
    }
  };

  const renderRow = (label: string | null) => {
    const list = label === null ? rows.default : rows.stages[key(label)] ?? [];
    const name = label ?? "Any stage";
    const idBase = `reviewer-models-${label === null ? "default" : key(label).replace(/[^a-z0-9]+/g, "-")}`;
    const stage = label === null ? undefined : catalog.get(key(label));
    const stats = recent.get(key(label ?? ""));
    const picked = list.filter((item): item is ReviewerRuntime => Boolean(item));
    const blocked = picked.length > 0 && picked.every((item) => unavailable(item as GoalModelRuntime, harnesses, providers));
    const accepted = stats ? Object.entries(stats.verdicts).map(([verdict, count]) => `${count} ${verdict.toLocaleLowerCase().replace(/_/g, " ")}`).join(", ") : "";
    return <div className={`${styles.row} ${styles.reviewerRow}`} role="row" key={idBase} data-stage={name}>
      <div className={styles.stage} role="rowheader">
        <strong>{name}</strong>
        <small>{label === null ? "Default for every goal" : stage ? `${stage.goals} ${stage.goals === 1 ? "goal" : "goals"} · ${stage.projects} ${stage.projects === 1 ? "project" : "projects"}` : "Not in any project's Work stages"}</small>
      </div>
      <div role="cell" className={`${styles.cell} ${styles.modelControls}`}>
        <span className={styles.cellLabel}>Reviewers · tried in order</span>
        {list.length === 0 && <span className={styles.muted}>{label === null ? (data?.environment ? `Not set · uses ${data.environment.label} from the environment` : "Not set") : "Uses Any stage"}</span>}
        {list.length > 0 && <ol className={styles.models}>
          {list.map((runtime, index) => <li key={index}>
            <span className={styles.rank} aria-hidden="true">{index + 1}</span>
            <RuntimePicker id={`${idBase}-reviewer-${index + 1}`} label={`${name} reviewer ${index + 1}`} value={runtime as GoalModelRuntime | null} empty="Choose a reviewer" harnesses={harnesses} providers={providers} disabled={!editable} modelOnly allowCyberAccess onChange={(next) => setReviewer(label, index, next ? { backend: next.backend, profile_id: next.profile_id, model: next.model, ...(next.cyber_access_program ? { cyber_access_program: next.cyber_access_program } : {}) } : null)} />
            <button type="button" className="icon-button subtle" disabled={!editable} onClick={() => setReviewer(label, index, undefined)} aria-label={`Remove ${name} reviewer ${index + 1}`} title="Remove reviewer"><X size={14} aria-hidden="true" /></button>
          </li>)}
        </ol>}
        {list.length < MAX_REVIEWERS && <button type="button" className={`button quiet ${styles.add}`} disabled={!editable} onClick={() => setReviewer(label, list.length, null)} aria-label={`Add a reviewer to ${name}`}><Plus size={14} aria-hidden="true" /> Add reviewer</button>}
        {blocked && <p className={styles.warning} role="status">Every reviewer for {name} is unavailable. Goals here can't close until one can run.</p>}
      </div>
      <div role="cell" className={styles.cell}>
        <span className={styles.cellLabel}>Last 24 h</span>
        {stats ? <>
          <span>{stats.reviews} {stats.reviews === 1 ? "review" : "reviews"}{accepted ? ` · ${accepted}` : ""}</span>
          {(stats.skipped > 0 || stats.unavailable > 0) && <small className={styles.muted}>{[stats.skipped ? `${stats.skipped} skipped` : "", stats.unavailable ? `${stats.unavailable} with no reviewer` : ""].filter(Boolean).join(" · ")}</small>}
        </> : <span className={styles.muted}>—</span>}
      </div>
    </div>;
  };

  const last = data?.recent.last;
  return <section className="settings-section" id="butler-reviewer-models-settings" aria-labelledby="butler-reviewer-models-title">
    <div className="section-heading">
      <div>
        <h2 id="butler-reviewer-models-title">Independent reviewer</h2>
        <ContextHelp label="How reviewers are selected"><p>Before Butler closes a goal, a reviewer checks its proposal and evidence. Core tries the goal's stage reviewers in order and skips one that can't run, such as one out of usage. A saved change applies to the next review.</p></ContextHelp>
      </div>
      <div className={styles.actions}>
        <button type="button" className="icon-button subtle" disabled={(!dirty && !newer) || saving} onClick={discard} aria-label="Discard reviewer changes" title="Discard changes"><RotateCcw size={16} aria-hidden="true" /></button>
        <button type="button" className="button primary" disabled={!dirty || !editable} onClick={() => void save()} aria-label={newer ? "Replace saved reviewers" : "Save reviewers"}>{saving ? "Saving…" : newer ? "Replace saved" : "Save"}</button>
      </div>
    </div>
    {error && <p className="form-error" role="alert">{error}</p>}
    {newer && <p className={styles.warning} role="alert">Reviewers were saved elsewhere since you opened them. Your unsaved rows are kept. Replace saved overwrites the newer reviewers; Discard shows them.</p>}
    {notice && <p className="setup-footnote" role="status">{notice}</p>}
    {loading && !data && <p className="setup-footnote">Reading reviewers…</p>}
    {data && <>
      <p className={styles.status} aria-live="polite">
        {data.source === "settings" ? <>Saved <Timestamp value={data.saved_at} /> · in use</>
          : data.source === "environment" ? <>Using {data.environment?.label} from Core's environment until you save reviewers here</>
            : <>No reviewer is set. Goals that need a review can't close.</>}
        {last && <>{" · "}Last review <Timestamp value={last.at} />{last.reviewer_label ? ` · ${last.reviewer_label}` : ""} · {last.verdict ? last.verdict.toLocaleLowerCase().replace(/_/g, " ") : "no reviewer could run"}</>}
        {last?.skipped.map((skip, index) => <span key={index} className={styles.skip}>{skip.reviewer_label ?? skip.reviewer?.model ?? "Reviewer"} skipped: {skipLabel(skip.code)}</span>)}
      </p>
      <div className={styles.table} role="table" aria-label="Independent reviewers by Work stage">
        <div className={`${styles.row} ${styles.reviewerRow} ${styles.header}`} role="row">
          <span role="columnheader">Stage</span><span role="columnheader">Reviewers · tried in order</span><span role="columnheader">Last 24 h</span>
        </div>
        {renderRow(null)}
        {order.map((label) => renderRow(label))}
      </div>
    </>}
  </section>;
}
