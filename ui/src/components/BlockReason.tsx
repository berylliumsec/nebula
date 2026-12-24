import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { LoaderCircle, Pencil } from "lucide-react";
import type { ApiClient } from "../api/client";
import type { ChatGoal, OperatorBlockReason } from "../api/types";
import { logCaughtDiagnostic } from "../diagnostics";
import styles from "./BlockReason.module.css";

const BLOCK_REASON_CHARACTERS = 2_000;

export function blockReasonByline(reason: OperatorBlockReason): string {
  const time = reason.editedAt ? new Date(reason.editedAt) : undefined;
  const when = time && !Number.isNaN(time.getTime()) ? ` · ${time.toLocaleString()}` : "";
  return `Edited by ${reason.author === "butler" ? "Butler" : "you"}${when}`;
}

/**
 * Why a goal is blocked, with the operator's own wording first. Core keeps the
 * recorded reason, which its recovery reads, and saves the wording beside it.
 */
export function BlockReason({ api, sessionId, recorded, operator, editable, onSaved }: {
  api: ApiClient;
  sessionId: string;
  recorded: string;
  operator?: OperatorBlockReason;
  editable: boolean;
  onSaved?: (goal: ChatGoal) => void;
}) {
  const [draft, setDraft] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // What Core last answered here, shown until the parent's own read catches up.
  const [saved, setSaved] = useState<{ reason?: OperatorBlockReason }>();
  const pencil = useRef<HTMLButtonElement>(null);
  const refocus = useRef(false);
  const hint = useId();
  const editing = editable && draft !== undefined;
  const current = saved ? saved.reason : operator;

  useEffect(() => { setSaved(undefined); }, [sessionId, recorded, operator?.text, operator?.editedAt]);
  useEffect(() => { setDraft(undefined); setError(""); }, [sessionId]);
  useEffect(() => {
    if (editing || !refocus.current) return;
    refocus.current = false;
    pencil.current?.focus();
  }, [editing]);

  const close = () => { refocus.current = true; setDraft(undefined); setError(""); };
  const save = async (reason: string | null) => {
    if (busy) return;
    setBusy(true); setError("");
    try {
      const goal = await api.editChatGoalBlockReason(sessionId, recorded, reason);
      setSaved({ reason: goal.operatorBlockReason });
      onSaved?.(goal);
      close();
    } catch (caught) {
      void logCaughtDiagnostic("interface.goal.block_reason_failed", "A goal's blocked reason could not be edited.", caught, "goal");
      setError(caught instanceof Error ? caught.message : "The reason could not be saved. Your text is still here; try again.");
    } finally { setBusy(false); }
  };

  if (editing) {
    const text = draft.trim();
    // Not a form: the goal panel is rendered inside the chat composer's form.
    return <div className={styles.form} role="group" aria-label="Edit blocked reason" data-selection-actions-disabled
      onKeyDown={(event: KeyboardEvent) => {
        event.stopPropagation();
        if (event.key === "Escape" && !busy) { event.preventDefault(); close(); }
      }}>
      <label>Blocked reason<textarea value={draft} maxLength={BLOCK_REASON_CHARACTERS} autoFocus required aria-describedby={hint} onChange={event => setDraft(event.target.value)} /></label>
      <small id={hint}>Butler sees this now; the agent gets it when the goal resumes. The goal stays blocked.</small>
      {error && <p className={styles.error} role="alert">{error}</p>}
      <div className={styles.actions}>
        {current && <button className="button quiet" type="button" disabled={busy} onClick={() => void save(null)}>Use original</button>}
        <button className="button quiet" type="button" disabled={busy} onClick={close}>Back</button>
        <button className="button primary" type="button" disabled={busy || !text} onClick={() => void save(text)}>{busy && <LoaderCircle className="spin" size={14} aria-hidden="true" />} {busy ? "Saving…" : "Save reason"}</button>
      </div>
    </div>;
  }
  return <div className={styles.block}>
    <div className={styles.row}>
      <div><p role="status">{current?.text ?? recorded}</p>{current && <small>{blockReasonByline(current)}</small>}</div>
      {editable && <button ref={pencil} className={`icon-button ${styles.edit}`} type="button" aria-label="Edit blocked reason" title="Edit blocked reason" onClick={() => setDraft(current?.text ?? recorded)}><Pencil size={14} aria-hidden="true" /></button>}
    </div>
    {current && <details><summary>Original reason</summary><p>{recorded}</p></details>}
  </div>;
}
