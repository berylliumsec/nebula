import { ContextHelp } from "./ContextHelp";
import {useCallback, useEffect, useMemo, useState, type FormEvent} from "react";
import type {ApiClient} from "../api/client";
import {BUTLER_NIGHT_MODE_CHANGED_EVENT, deviceTimeZone, getButlerNightMode, nightClock, nightModeDraft, saveButlerNightMode, setButlerAsleep, type ButlerNightMode, type ButlerNightModeDraft} from "../api/butlerNightMode";
import {logCaughtDiagnostic} from "../diagnostics/logger";
import {announceSettingsSaved} from "./SettingsSaveFeedback";

function settingsOf(value: ButlerNightMode): ButlerNightModeDraft {
  const {schedule_enabled, start, end, timezone, hold_alerts, instructions} = value;
  return {schedule_enabled, start, end, timezone, hold_alerts, instructions};
}

const same = (left: ButlerNightModeDraft, right: ButlerNightModeDraft) => JSON.stringify(left) === JSON.stringify(right);

/** The form, and the Core settings its edits started from. */
interface NightForm {
  base: ButlerNightMode;
  draft: ButlerNightModeDraft;
}

/**
 * Take in what Core now reports without losing unsaved edits. A sleep or wake
 * only moves the revision, so the edits follow it. After a settings change made
 * elsewhere they keep their old revision, and Core refuses the save.
 */
function receive(form: NightForm | undefined, next: ButlerNightMode): NightForm {
  if (!form || same(form.draft, nightModeDraft(form.base)) || same(form.draft, settingsOf(next))) return {base: next, draft: nightModeDraft(next)};
  return same(nightModeDraft(form.base), settingsOf(next)) ? {...form, base: next} : form;
}

function zones(current: string): string[] {
  const supported = (Intl as unknown as {supportedValuesOf?: (key: string) => string[]}).supportedValuesOf?.("timeZone") ?? [];
  return Array.from(new Set([current, deviceTimeZone(), "UTC", ...supported]));
}

/** Settings → Automation → Butler night mode. */
export function ButlerNightModeSettings({api, previewMode = false}: {api?: ApiClient; previewMode?: boolean}) {
  const [saved, setSaved] = useState<ButlerNightMode>();
  const [form, setForm] = useState<NightForm>();
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<"save" | "toggle">();
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const [refresh, setRefresh] = useState({key: 0, discard: true});
  const draft = form?.draft;
  const accept = useCallback((next: ButlerNightMode, discard = false) => {
    setSaved(next);
    setForm((current) => receive(discard ? undefined : current, next));
  }, []);

  useEffect(() => {
    if (!api || previewMode) return;
    const controller = new AbortController();
    // A background refresh must not take the field being edited away.
    if (refresh.discard) setLoading(true);
    void getButlerNightMode(api, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        accept(next, refresh.discard);
        setError(undefined);
      })
      .catch((caught) => {
        if (controller.signal.aborted) return;
        void logCaughtDiagnostic("interface.butler_night_mode.load_failed", "Butler night mode could not be loaded.", caught, "butler");
        setError(caught instanceof Error ? caught.message : "Could not load Butler night mode.");
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [accept, api, previewMode, refresh]);

  useEffect(() => {
    const changed = () => setRefresh((current) => ({key: current.key + 1, discard: false}));
    window.addEventListener(BUTLER_NIGHT_MODE_CHANGED_EVENT, changed);
    return () => window.removeEventListener(BUTLER_NIGHT_MODE_CHANGED_EVENT, changed);
  }, []);

  const zoneOptions = useMemo(() => zones(draft?.timezone ?? "UTC"), [draft?.timezone]);
  const dirty = !!form && !same(settingsOf(form.base), form.draft);
  const valid = !!draft && draft.start !== draft.end;
  const disabled = !api || previewMode || loading || !!busy;
  const update = (change: Partial<ButlerNightModeDraft>) => setForm((current) => current && {...current, draft: {...current.draft, ...change}});

  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!api || !form || !draft || !dirty || !valid) return;
    setBusy("save");
    setError(undefined);
    setNotice(undefined);
    try {
      await saveButlerNightMode(api, draft, form.base.revision);
      const observed = await getButlerNightMode(api);
      if (!same(settingsOf(observed), {...draft, instructions: draft.instructions.trim()})) {
        throw new Error("Core did not confirm night mode. Reload before editing again.");
      }
      setSaved(observed);
      setForm({base: observed, draft: settingsOf(observed)});
      announceSettingsSaved("Butler night mode saved on Core.");
      setNotice(observed.schedule_enabled ? `Saved. Night runs ${observed.start}–${observed.end} (${observed.timezone}).` : "Saved. No sleep schedule; use Go to sleep now.");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_night_mode.save_failed", "Butler night mode could not be confirmed on Core.", caught, "butler");
      const message = caught instanceof Error ? caught.message : "Could not save night mode.";
      setError(message.includes("changed") || message.includes("409") ? "Night mode changed elsewhere. Reload before saving." : message);
    } finally {
      setBusy(undefined);
    }
  };

  const toggle = async (state: "asleep" | "awake") => {
    if (!api || !saved) return;
    setBusy("toggle");
    setError(undefined);
    setNotice(undefined);
    try {
      const observed = await setButlerAsleep(api, state, saved, valid ? draft : undefined);
      if (observed.status.asleep !== (state === "asleep")) throw new Error("Core did not confirm the change. Reload and try again.");
      accept(observed);
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_night_mode.toggle_failed", "Butler night mode could not be switched.", caught, "butler");
      setError(caught instanceof Error ? caught.message : "Could not switch night mode.");
    } finally {
      setBusy(undefined);
    }
  };

  const status = saved?.status;
  return <section className="settings-section butler-preferences" id="butler-night-mode-settings" aria-labelledby="butler-night-mode-title">
    <div className="section-heading"><div><h2 id="butler-night-mode-title">Butler night mode</h2></div></div>
    {status && saved && <p role="status" className="butler-night-status preference-row" data-asleep={status.asleep}>
      {status.asleep
        ? <>{`Asleep until ${nightClock(status.until, saved.timezone)} (${saved.timezone}) · ${status.source === "manual" ? "by hand" : "scheduled"}`}{" "}
          <button className="button secondary" type="button" disabled={disabled} onClick={() => void toggle("awake")}>{busy === "toggle" ? "Waking…" : "I'm awake"}</button></>
        : <>{status.next_start ? `Awake. Next night starts ${nightClock(status.next_start, saved.timezone)}.` : "Awake."}{" "}
          <button className="button secondary" type="button" disabled={disabled} onClick={() => void toggle("asleep")}>{busy === "toggle" ? "Saving…" : "Go to sleep now"}</button></>}
    </p>}
    {draft && <form onSubmit={(event) => void save(event)}>
      <label className="preference-row preference-toggle"><input type="checkbox" checked={draft.schedule_enabled} disabled={disabled} onChange={(event) => update({schedule_enabled: event.target.checked})} /> Sleep on a schedule</label>
      <details className="preference-detail" open={draft.schedule_enabled || !valid}>
        <summary>Sleep hours <span>{draft.start}–{draft.end} · {draft.timezone.replaceAll("_", " ")}</span></summary>
        <div className="preference-fields">
          <label htmlFor="butler-night-start">From</label>{" "}
          <input id="butler-night-start" type="time" value={draft.start} disabled={disabled} onChange={(event) => update({start: event.target.value})} style={{minHeight: 44}} />{" "}
          <label htmlFor="butler-night-end">to</label>{" "}
          <input id="butler-night-end" type="time" value={draft.end} disabled={disabled} onChange={(event) => update({end: event.target.value})} style={{minHeight: 44}} />{" "}
          <select aria-label="Time zone" value={draft.timezone} disabled={disabled} onChange={(event) => update({timezone: event.target.value})} style={{minHeight: 44, maxWidth: "100%"}}>
            {zoneOptions.map((zone) => <option key={zone} value={zone}>{zone === deviceTimeZone() ? `${zone} (this device)` : zone}</option>)}
          </select>
        </div>
      </details>
      <label className="preference-row preference-toggle"><input type="checkbox" checked={draft.hold_alerts} disabled={disabled} onChange={(event) => update({hold_alerts: event.target.checked})} /> Hold iPhone alerts until morning</label>
      <details className="preference-detail" open={Boolean(saved?.instructions)}>
        <summary>Overnight instructions <span>{draft.instructions ? "Added" : "Optional"}</span></summary>
        <label className="sr-only" htmlFor="butler-night-instructions">Instructions for Butler while you sleep (optional)</label>
        <textarea id="butler-night-instructions" rows={3} maxLength={2000} value={draft.instructions} disabled={disabled} placeholder="For example: keep high-priority goals moving; don't start new projects." onChange={(event) => update({instructions: event.target.value})} style={{width: "100%"}} />
      </details>
      <div className="preference-footer">
        <div className="preference-actions">
          {dirty && <button className="button primary" type="submit" disabled={disabled || !valid}>{busy === "save" ? "Saving…" : "Save night mode"}</button>}
          <button className="button quiet" type="button" disabled={disabled} onClick={() => setRefresh((current) => ({key: current.key + 1, discard: true}))}>Reload</button>
        </div>
        <ContextHelp label="How night mode works">
          <p>Butler keeps working and saves questions for the morning. “Go to sleep now” lasts until the next {draft.end}.</p>
          <p>If you hold alerts, only those still open when you wake arrive together in the morning.</p>
        </ContextHelp>
      </div>
    </form>}
    {previewMode && <p role="status">Connect to Core to change night mode.</p>}
    {loading && !saved && <p role="status">Loading night mode…</p>}
    {!valid && draft && <p role="alert">Start and end must differ.</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
  </section>;
}
