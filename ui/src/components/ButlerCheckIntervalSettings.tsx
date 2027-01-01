import { ContextHelp } from "./ContextHelp";
import {useEffect, useRef, useState, type FormEvent} from "react";
import type {ApiClient} from "../api/client";
import {BUTLER_INTERVAL_CHANGED_EVENT, getButlerCheckInterval, getButlerSummaryChats, updateButlerCheckInterval, updateButlerSummaryTarget, type ButlerCheckInterval, type ButlerSummaryTargetChoice} from "../api/butlerInstructions";
import {logCaughtDiagnostic} from "../diagnostics/logger";
import {announceSettingsSaved} from "./SettingsSaveFeedback";
import { Timestamp } from "./Timestamp";

export function ButlerCheckIntervalSettings({api, previewMode = false}: {api?: ApiClient; previewMode?: boolean}) {
  const [saved, setSaved] = useState<ButlerCheckInterval>();
  // Blank until Core answers, so the box never shows a value nobody saved.
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [refreshKey, setRefreshKey] = useState(0);
  const [changedElsewhere, setChangedElsewhere] = useState(false);
  const [targetDraft, setTargetDraft] = useState("");
  const [savingTarget, setSavingTarget] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [chats, setChats] = useState<ButlerSummaryTargetChoice[]>();
  const [chatsError, setChatsError] = useState<string>();
  const chatsRequest = useRef<AbortController | undefined>(undefined);

  useEffect(() => () => chatsRequest.current?.abort(), [api]);

  const loadChats = () => {
    if (!api) return;
    chatsRequest.current?.abort();
    const controller = new AbortController();
    chatsRequest.current = controller;
    setChoosing(true);
    setChats(undefined);
    setChatsError(undefined);
    void getButlerSummaryChats(api, controller.signal)
      .then((next) => { if (!controller.signal.aborted) setChats(next); })
      .catch((caught) => {
        if (controller.signal.aborted) return;
        void logCaughtDiagnostic("interface.butler_interval.summary_chats_failed", "Butler chats for check summaries could not be loaded.", caught, "butler");
        setChatsError(caught instanceof Error ? caught.message : "Could not load the Butler chats.");
      });
  };

  const stopChoosing = () => {
    chatsRequest.current?.abort();
    setChoosing(false);
    if (saved) setTargetDraft(targetKey(saved));
  };

  useEffect(() => {
    if (!api || previewMode) return;
    const controller = new AbortController();
    setLoading(true);
    void getButlerCheckInterval(api, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setSaved(next);
        setDraft(String(next.check_interval_minutes));
        setTargetDraft(targetKey(next));
        setChangedElsewhere(false);
        setError(undefined);
      })
      .catch((caught) => {
        if (controller.signal.aborted) return;
        void logCaughtDiagnostic("interface.butler_interval.load_failed", "Butler check interval could not be loaded.", caught, "butler");
        setError(caught instanceof Error ? caught.message : "Could not load Butler check interval.");
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [api, previewMode, refreshKey]);

  useEffect(() => {
    if (!api || previewMode) return;
    const refresh = () => {
      if (saved && draft !== String(saved.check_interval_minutes)) {
        setChangedElsewhere(true);
        setError("Butler's check interval changed elsewhere. Your draft is kept; reload the current value before saving.");
        return;
      }
      setNotice(undefined);
      setRefreshKey(current => current + 1);
    };
    window.addEventListener(BUTLER_INTERVAL_CHANGED_EVENT, refresh);
    return () => window.removeEventListener(BUTLER_INTERVAL_CHANGED_EVENT, refresh);
  }, [api, previewMode, saved, draft]);

  const minutes = Number(draft);
  const valid = /^\d+$/.test(draft) && Number.isInteger(minutes) && minutes >= 1 && minutes <= 1440;
  const canSave = !!api && !previewMode && !loading && !saving && !changedElsewhere && !!saved && valid && minutes !== saved.check_interval_minutes;

  const summaryTarget = saved?.summary_target;
  const canSaveTarget = !!api && !previewMode && !loading && !saving && !savingTarget && !!saved && !!summaryTarget && !!chats && targetDraft !== targetKey(saved);

  const saveTarget = async () => {
    if (!api || !saved || !canSaveTarget || !summaryTarget) return;
    const choice = chats?.find((item) => `${item.project_id}/${item.session_id}` === targetDraft);
    const target = choice ? {project_id: choice.project_id, session_id: choice.session_id} : null;
    setSavingTarget(true);
    setError(undefined);
    setNotice(undefined);
    try {
      const updated = await updateButlerSummaryTarget(api, target, saved.revision);
      const observed = await getButlerCheckInterval(api);
      if (targetKey(observed) !== targetDraft || targetKey(updated) !== targetDraft) {
        throw new Error("Core did not confirm where check summaries post. Reload before editing again.");
      }
      setSaved(observed);
      setDraft(String(observed.check_interval_minutes));
      setChoosing(false);
      announceSettingsSaved("Butler check summary chat saved on Core.");
      setNotice(choice ? `Saved. Check summaries post to ${choice.title} in ${choice.project_name}.` : "Saved. Check summaries post to Core's default Butler chat.");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_interval.summary_target_failed", "Butler check summary chat could not be confirmed on Core.", caught, "butler");
      const message = caught instanceof Error ? caught.message : "Could not save the check summary chat.";
      setError(message.includes("changed") || message.includes("409")
        ? "Butler's check settings changed elsewhere. Reload the current value before saving."
        : message);
    } finally {
      setSavingTarget(false);
    }
  };

  const reload = () => {
    setNotice(undefined);
    setRefreshKey(current => current + 1);
  };

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!api || !saved || !canSave) return;
    setSaving(true);
    setError(undefined);
    setNotice(undefined);
    try {
      const updated = await updateButlerCheckInterval(api, minutes, saved.revision);
      const observed = await getButlerCheckInterval(api);
      if (observed.revision !== updated.revision || observed.check_interval_minutes !== minutes) {
        throw new Error("Core did not confirm Butler's check interval. Reload before editing again.");
      }
      setSaved(observed);
      setDraft(String(observed.check_interval_minutes));
      announceSettingsSaved("Butler check interval saved on Core.");
      setNotice(`Saved. Butler checks every ${minutes} minute${minutes === 1 ? "" : "s"}.`);
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_interval.save_failed", "Butler check interval could not be confirmed on Core.", caught, "butler");
      const message = caught instanceof Error ? caught.message : "Could not save Butler check interval.";
      setError(message.includes("changed") || message.includes("409")
        ? "Butler's check interval changed elsewhere. Reload the current value before saving."
        : message);
    } finally {
      setSaving(false);
    }
  };

  const change = !choosing && <>{" "}<button className="button quiet" type="button" aria-label="Change where check summaries post" onClick={loadChats} disabled={!api || previewMode || loading || saving}>Change</button></>;

  return <section className="settings-section butler-preferences" id="butler-check-interval-settings" aria-labelledby="butler-check-interval-title">
    <div className="section-heading"><div><h2 id="butler-check-interval-title">Butler check interval</h2></div></div>
    <form className="preference-row" onSubmit={(event) => void save(event)}>
      <span className="preference-fields">
        <label htmlFor="butler-check-interval-minutes">Check every</label>{" "}
        <input id="butler-check-interval-minutes" type="number" min="1" max="1440" step="1" inputMode="numeric" value={draft} onChange={(event) => setDraft(event.target.value)} disabled={!api || previewMode || loading || saving} style={{width: 90, minHeight: 44}} />{" "}minutes
      </span>
      <span className="preference-actions">
        {saved && minutes !== saved.check_interval_minutes && <button className="button primary" type="submit" disabled={!canSave}>{saving ? "Saving…" : "Save interval"}</button>}
        <button className="button quiet" type="button" onClick={() => void reload()} disabled={!api || previewMode || loading || saving}>Reload</button>
      </span>
    </form>
    {previewMode && <p role="status">Connect to Core to change Butler's interval.</p>}
    {loading && <p role="status">Loading Butler's interval…</p>}
    {saved?.next_check_at && <p>Next due: <Timestamp value={saved.next_check_at} /></p>}
    {summaryTarget && <div className="butler-summary-target">
      {summaryTarget.effective
        ? <p className="preference-row"><span>Summaries</span><span><a href={summaryTarget.effective.url}>{summaryTarget.effective.title}</a>{summaryTarget.effective.source === "configured" ? "" : " (default)"}</span>{change}</p>
        : <p>No Butler chat can receive summaries yet; each check posts to its own project's Butler chat.{change}</p>}
      {choosing && !chats && !chatsError && <p role="status">Loading Butler chats…</p>}
      {choosing && chatsError && <p role="alert">{chatsError} <button className="button secondary" type="button" onClick={loadChats}>Retry</button>{" "}<button className="button quiet" type="button" onClick={stopChoosing}>Cancel</button></p>}
      {choosing && chats && <div>
        <label htmlFor="butler-check-summary-target">Post check summaries to</label>{" "}
        <select id="butler-check-summary-target" value={targetDraft} onChange={(event) => setTargetDraft(event.target.value)} disabled={!api || previewMode || loading || saving || savingTarget} style={{minHeight: 44, maxWidth: "100%"}}>
          <option value="">Default: chat of the project hosting Nebula-wide checks</option>
          {targetDraft && !chats.some((item) => `${item.project_id}/${item.session_id}` === targetDraft) && <option value={targetDraft} disabled>Current choice (unavailable)</option>}
          {chats.map((item) => <option key={`${item.project_id}/${item.session_id}`} value={`${item.project_id}/${item.session_id}`}>{`${item.project_name} · ${item.title}`}</option>)}
        </select>{" "}
        <button className="button secondary" type="button" onClick={() => void saveTarget()} disabled={!canSaveTarget}>{savingTarget ? "Saving…" : "Save summary chat"}</button>{" "}
        <button className="button quiet" type="button" onClick={stopChoosing} disabled={savingTarget}>Cancel</button>
      </div>}
      {summaryTarget.unavailable.length > 0 && <p role="status">{`Unavailable: ${summaryTarget.unavailable.map((item) => item.reason).join("; ")}.`}</p>}
      {summaryTarget.last_fallback && <p>Last fallback: <Timestamp value={summaryTarget.last_fallback.at} />{` · ${summaryTarget.last_fallback.fallbacks.map((item) => item.reason).join("; ")}`}</p>}
    </div>}
    {saved && !valid && <p role="alert">Choose a whole number from 1 to 1440 minutes.</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <ContextHelp label="How checks work">
      <p>Butler checks all projects, including idle ones, every 5 minutes by default. Changes apply to the next check. A check in progress keeps running.</p>
      <p>Each summary links to its check chat. Butler skips the summary when nothing changes.</p>
    </ContextHelp>
  </section>;
}

function targetKey(value: ButlerCheckInterval): string {
  const configured = value.summary_target?.configured;
  return configured?.session_id ? `${configured.project_id}/${configured.session_id}` : "";
}
