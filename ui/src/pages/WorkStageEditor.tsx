import { useMemo, useState, type FormEvent } from "react";
import { ArrowDown, ArrowUp, LoaderCircle, Plus, Trash2, X } from "lucide-react";
import { ApiError } from "../api/client";
import type { EngagementSummary, WorkKind, WorkOutcome, WorkOutcomeTone, WorkStage } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import { stageKeyFor } from "./workStages";

type Draft = WorkStage & { saved: boolean; rowId: number };
type KindDraft = WorkKind & { saved: boolean; rowId: number };
type OutcomeDraft = WorkOutcome & { saved: boolean; rowId: number };

interface WorkStageEditorProps {
  project: EngagementSummary;
  /** The schema this project uses from a parent while it has none of its own. */
  inherited?: { from: string; stages: WorkStage[]; kinds?: WorkKind[]; outcomes?: WorkOutcome[] };
  /** Open items per stage key, so removing a used stage says what happens to them. */
  itemCounts: Record<string, number>;
  save: (stages: WorkStage[], expectedRevision: number | undefined, kinds?: WorkKind[], outcomes?: WorkOutcome[]) => Promise<void>;
  close: () => void;
}

const maxStages = 12;
const maxKinds = 12;
const maxOutcomes = 16;
const tones: { id: WorkOutcomeTone; label: string }[] = [
  { id: "green", label: "Green" }, { id: "red", label: "Red" }, { id: "orange", label: "Orange" },
  { id: "blue", label: "Blue" }, { id: "muted", label: "Grey" },
];

/** Keys for saved rows stay fixed; new rows take a key from their name that no other row uses. */
function rowKeys(rows: { saved: boolean; key: string; label: string }[]): string[] {
  const taken = new Set(rows.filter((row) => row.saved).map((row) => row.key));
  return rows.map((row) => {
    if (row.saved) return row.key;
    const key = stageKeyFor(row.label, taken);
    taken.add(key);
    return key;
  });
}

/** Follows keys through a row change: a new row's key moves with its name, and what points at it must move too. */
function followKeys(before: (Draft | KindDraft)[], after: (Draft | KindDraft)[]) {
  const afterKeys = rowKeys(after);
  const byRow = new Map(after.map((row, index) => [row.rowId, afterKeys[index]]));
  const moved = new Map(rowKeys(before).map((key, index) => [key, byRow.get(before[index].rowId) ?? key]));
  return (key: string | null | undefined) => key ? moved.get(key) ?? key : key;
}

/** Edit a project's Work schema: ordered stages, item kinds and outcomes. Saved keys never change, so items keep theirs. */
export function WorkStageEditor({ project, inherited, itemCounts, save, close }: WorkStageEditorProps) {
  const own = Boolean(project.workStages?.length);
  // An inherited schema starts the draft with its keys, so items keep their stage when this project saves its own.
  const [rows, setRows] = useState<Draft[]>(() => (own ? project.workStages ?? [] : inherited?.stages ?? []).map((stage, index) => ({ ...stage, saved: true, rowId: index })));
  const [kinds, setKinds] = useState<KindDraft[]>(() => (own ? project.workKinds ?? [] : inherited?.kinds ?? []).map((kind, index) => ({ ...kind, saved: true, rowId: index })));
  const [outcomes, setOutcomes] = useState<OutcomeDraft[]>(() => (own ? project.workOutcomes ?? [] : inherited?.outcomes ?? []).map((outcome, index) => ({ ...outcome, saved: true, rowId: index })));
  const [nextRow, setNextRow] = useState(100);
  // Save against the revision the editor opened with, so a change made elsewhere is reported, not overwritten.
  const [baseRevision] = useState(project.revision);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const keys = useMemo(() => rowKeys(rows), [rows]);
  const kindKeys = useMemo(() => rowKeys(kinds), [kinds]);
  const outcomeKeys = useMemo(() => rowKeys(outcomes), [outcomes]);
  const stageIndex = (key: string | null | undefined) => key ? keys.indexOf(key) : -1;
  const kindProblem = kinds.map((kind) => {
    const first = stageIndex(kind.firstStage), last = stageIndex(kind.lastStage);
    if (kind.firstStage && first < 0) return "Its first stage was removed.";
    if (kind.lastStage && last < 0) return "Its last stage was removed.";
    if (first >= 0 && last >= 0 && first > last) return "Its first stage comes after its last.";
    if (kind.parentKind && !kindKeys.includes(kind.parentKind)) return "Its parent kind was removed.";
    return "";
  });
  const invalid = rows.some((row) => !row.label.trim()) || kinds.some((kind) => !kind.label.trim()) || outcomes.some((outcome) => !outcome.label.trim())
    || kindProblem.some(Boolean) || (!rows.length && (kinds.length > 0 || outcomes.length > 0));

  const newRow = () => { const id = nextRow; setNextRow((value) => value + 1); return id; };
  const changeRows = (next: Draft[]) => {
    const follow = followKeys(rows, next);
    setRows(next);
    setKinds((current) => current.map((kind) => ({ ...kind, firstStage: follow(kind.firstStage), lastStage: follow(kind.lastStage) })));
  };
  const changeKinds = (next: KindDraft[]) => {
    const follow = followKeys(kinds, next);
    setKinds(next.map((kind) => ({ ...kind, parentKind: follow(kind.parentKind) })));
  };
  const update = (rowId: number, change: Partial<Draft>) => changeRows(rows.map((row) => row.rowId === rowId ? { ...row, ...change } : row));
  const updateKind = (rowId: number, change: Partial<KindDraft>) => setKinds((current) => current.map((row) => row.rowId === rowId ? { ...row, ...change } : row));
  const updateOutcome = (rowId: number, change: Partial<OutcomeDraft>) => setOutcomes((current) => current.map((row) => row.rowId === rowId ? { ...row, ...change } : row));
  const move = (index: number, offset: -1 | 1) => {
    const next = [...rows];
    [next[index], next[index + offset]] = [next[index + offset], next[index]];
    changeRows(next);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (invalid || busy) return;
    setBusy(true); setError(undefined);
    try {
      await save(
        rows.map((row, index) => ({ key: keys[index], label: row.label.trim(), flagWhenEmpty: row.flagWhenEmpty, criteria: (row.criteria ?? "").trim() })),
        baseRevision,
        kinds.map((kind, index) => ({ key: kindKeys[index], label: kind.label.trim(), description: (kind.description ?? "").trim(), parentKind: kind.parentKind || null, firstStage: kind.firstStage || null, lastStage: kind.lastStage || null })),
        outcomes.map((outcome, index) => ({ key: outcomeKeys[index], label: outcome.label.trim(), final: outcome.final, tone: outcome.tone })),
      );
      close();
    } catch (failure) {
      void logCaughtDiagnostic("interface.work_page.stages_failed", "Work stages could not be saved.", failure, "work_page");
      setError(failure instanceof ApiError && failure.status === 409
        ? "Stages changed somewhere else. Close and reopen to edit the latest stages."
        : failure instanceof Error ? failure.message : "Core could not save the stages. Try again.");
    } finally { setBusy(false); }
  };

  const stageOptions = rows.map((row, index) => ({ key: keys[index], label: row.label.trim() || `Stage ${index + 1}` }));

  return <div className="work-dialog-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !busy) close(); }}>
    <form className="work-dialog work-stage-editor" role="dialog" aria-modal="true" aria-labelledby="work-stages-title" onSubmit={(event) => void submit(event)}>
      <header><h2 id="work-stages-title">Work stages</h2><button className="work-dialog-close" type="button" aria-label="Close" title="Close" disabled={busy} onClick={close}><X size={18} aria-hidden="true" /></button></header>
      <p className="work-stage-lede">{inherited
        ? <>{project.name} uses {inherited.from}'s stages. Saving gives {project.name} its own stages; {inherited.from} and its other subprojects keep theirs.</>
        : <>Group {project.name}'s items by stage. Stages are saved with this project, and subprojects without their own stages use them. The project's stage is its most advanced open item.</>}</p>
      <h3 className="work-schema-heading">Stages</h3>
      {rows.length ? <ol className="work-stage-rows">{rows.map((row, index) => {
        const used = row.saved ? itemCounts[row.key] ?? 0 : 0;
        return <li key={row.rowId} className="work-stage-row">
          <div className="work-stage-row-main">
            <div className="work-stage-order">
              <button type="button" className="icon-button" aria-label={`Move ${row.label || "stage"} up`} title="Move up" disabled={busy || index === 0} onClick={() => move(index, -1)}><ArrowUp size={15} aria-hidden="true" /></button>
              <button type="button" className="icon-button" aria-label={`Move ${row.label || "stage"} down`} title="Move down" disabled={busy || index === rows.length - 1} onClick={() => move(index, 1)}><ArrowDown size={15} aria-hidden="true" /></button>
            </div>
            <label className="work-stage-label"><span className="sr-only">Stage {index + 1} name</span><input required maxLength={60} value={row.label} placeholder="Stage name" autoFocus={!row.saved && index === rows.length - 1} onChange={(event) => update(row.rowId, { label: event.target.value })} /></label>
            <label className="work-stage-flag" title="Show this stage as missing on All projects while it has no items"><input type="checkbox" checked={row.flagWhenEmpty} onChange={(event) => update(row.rowId, { flagWhenEmpty: event.target.checked })} /> Flag when empty</label>
            <small className="work-stage-count">{used ? `${used} open` : ""}</small>
            <button type="button" className="icon-button" aria-label={`Remove ${row.label || "stage"}`} title={used ? `Remove; its ${used} open items move to Other stage` : "Remove"} disabled={busy} onClick={() => changeRows(rows.filter((candidate) => candidate.rowId !== row.rowId))}><Trash2 size={15} aria-hidden="true" /></button>
          </div>
          <label className="work-stage-criteria-input"><span className="sr-only">{row.label || `Stage ${index + 1}`} entry criteria</span><input maxLength={500} value={row.criteria ?? ""} placeholder="Entry criteria (optional): what must be true to be here" onChange={(event) => update(row.rowId, { criteria: event.target.value })} /></label>
        </li>;
      })}</ol> : <p className="work-empty-inline">No stages yet. Add the steps this project's work moves through.</p>}
      <button type="button" className="button quiet work-stage-add" disabled={busy || rows.length >= maxStages} onClick={() => setRows((current) => [...current, { key: "", label: "", flagWhenEmpty: false, criteria: "", saved: false, rowId: newRow() }])}><Plus size={16} aria-hidden="true" /> Add stage</button>

      <h3 className="work-schema-heading">Item kinds</h3>
      <p className="work-stage-lede">Optional. A kind can sit under another kind and keep to a range of stages. A parent can't take a final outcome while one of its items is open.</p>
      {kinds.length > 0 && <ul className="work-stage-rows">{kinds.map((kind, index) => <li key={kind.rowId} className="work-stage-row">
        <div className="work-stage-row-main">
          <label className="work-stage-label"><span className="sr-only">Kind {index + 1} name</span><input required maxLength={60} value={kind.label} placeholder="Kind name" onChange={(event) => changeKinds(kinds.map((other) => other.rowId === kind.rowId ? { ...other, label: event.target.value } : other))} /></label>
          <label><span className="sr-only">{kind.label || "Kind"} parent kind</span><select value={kind.parentKind ?? ""} onChange={(event) => updateKind(kind.rowId, { parentKind: event.target.value || null })}><option value="">Top level</option>{kinds.map((other, otherIndex) => other.rowId === kind.rowId ? null : <option key={other.rowId} value={kindKeys[otherIndex]}>Under {other.label || "unnamed kind"}</option>)}</select></label>
          <button type="button" className="icon-button" aria-label={`Remove ${kind.label || "kind"}`} title="Remove; items keep their kind key" disabled={busy} onClick={() => changeKinds(kinds.filter((candidate) => candidate.rowId !== kind.rowId))}><Trash2 size={15} aria-hidden="true" /></button>
        </div>
        <div className="work-kind-range">
          <label>From<select value={kind.firstStage ?? ""} onChange={(event) => updateKind(kind.rowId, { firstStage: event.target.value || null })}><option value="">First stage</option>{stageOptions.map((stage) => <option key={stage.key} value={stage.key}>{stage.label}</option>)}</select></label>
          <label>To<select value={kind.lastStage ?? ""} onChange={(event) => updateKind(kind.rowId, { lastStage: event.target.value || null })}><option value="">Last stage</option>{stageOptions.map((stage) => <option key={stage.key} value={stage.key}>{stage.label}</option>)}</select></label>
        </div>
        {kindProblem[index] && <small className="work-track-error" role="alert">{kindProblem[index]}</small>}
      </li>)}</ul>}
      <button type="button" className="button quiet work-stage-add" disabled={busy || !rows.length || kinds.length >= maxKinds} onClick={() => setKinds((current) => [...current, { key: "", label: "", description: "", parentKind: null, firstStage: null, lastStage: null, saved: false, rowId: newRow() }])}><Plus size={16} aria-hidden="true" /> Add kind</button>

      <h3 className="work-schema-heading">Outcomes</h3>
      <p className="work-stage-lede">Optional. A final outcome closes an item at its stage and needs a reason; one that doesn't close, such as paused, keeps it open.</p>
      {outcomes.length > 0 && <ul className="work-stage-rows">{outcomes.map((outcome, index) => <li key={outcome.rowId}>
        <label className="work-stage-label"><span className="sr-only">Outcome {index + 1} name</span><input required maxLength={60} value={outcome.label} placeholder="Outcome name" onChange={(event) => updateOutcome(outcome.rowId, { label: event.target.value })} /></label>
        <label><span className="sr-only">{outcome.label || "Outcome"} colour</span><select value={outcome.tone} onChange={(event) => updateOutcome(outcome.rowId, { tone: event.target.value as WorkOutcomeTone })}>{tones.map((tone) => <option key={tone.id} value={tone.id}>{tone.label}</option>)}</select></label>
        <label className="work-stage-flag" title="A final outcome closes the item"><input type="checkbox" checked={outcome.final} onChange={(event) => updateOutcome(outcome.rowId, { final: event.target.checked })} /> Closes item</label>
        <button type="button" className="icon-button" aria-label={`Remove ${outcome.label || "outcome"}`} title="Remove; items keep their outcome key" disabled={busy} onClick={() => setOutcomes((current) => current.filter((candidate) => candidate.rowId !== outcome.rowId))}><Trash2 size={15} aria-hidden="true" /></button>
      </li>)}</ul>}
      <button type="button" className="button quiet work-stage-add" disabled={busy || !rows.length || outcomes.length >= maxOutcomes} onClick={() => setOutcomes((current) => [...current, { key: "", label: "", final: true, tone: "muted", saved: false, rowId: newRow() }])}><Plus size={16} aria-hidden="true" /> Add outcome</button>

      {error && <p className="work-track-error" role="alert">{error}</p>}
      <footer><button type="button" className="button quiet" disabled={busy} onClick={close}>Cancel</button><button type="submit" className="button primary" aria-busy={busy} disabled={busy || invalid}>{busy && <LoaderCircle className="spin" size={16} aria-hidden="true" />} Save stages</button></footer>
    </form>
  </div>;
}
