import {useCallback, useEffect, useState} from "react";
import {Moon} from "lucide-react";
import type {ApiClient} from "../api/client";
import {BUTLER_NIGHT_MODE_CHANGED_EVENT, getButlerNightMode, nightClock, setButlerAsleep, type ButlerNightMode} from "../api/butlerNightMode";
import {logCaughtDiagnostic} from "../diagnostics/logger";

// The schedule flips at its edges; a minute is close enough for a header pill.
const REFRESH_MS = 60_000;

/** Butler mode's one-tap Sleep / Wake control. */
export function ButlerNightToggle({api, className, compact = false}: {api: ApiClient; className?: string; compact?: boolean}) {
  const [mode, setMode] = useState<ButlerNightMode>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string>();

  const load = useCallback((signal?: AbortSignal) => getButlerNightMode(api, signal)
    .then((next) => { if (!signal?.aborted) setMode(next); })
    .catch((caught) => {
      if (signal?.aborted) return;
      void logCaughtDiagnostic("interface.butler_night_mode.header_load_failed", "Butler night mode could not be loaded for the header.", caught, "butler");
    }), [api]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    const timer = window.setInterval(() => void load(controller.signal), REFRESH_MS);
    const refresh = () => void load(controller.signal);
    window.addEventListener(BUTLER_NIGHT_MODE_CHANGED_EVENT, refresh);
    return () => { controller.abort(); window.clearInterval(timer); window.removeEventListener(BUTLER_NIGHT_MODE_CHANGED_EVENT, refresh); };
  }, [load]);

  if (!mode) return null;
  const asleep = mode.status.asleep;
  const until = nightClock(asleep ? mode.status.until : null, mode.timezone);
  const label = asleep ? `Asleep until ${until} · Wake` : "Sleep";
  const title = failed ?? (asleep
    ? `Butler knows you're asleep until ${until} and won't wait on you. Tap to wake.`
    : `Go to sleep: Butler won't wait on you until ${mode.end}.`);

  const toggle = async () => {
    setBusy(true);
    setFailed(undefined);
    // Instant feedback; Core's answer replaces it.
    setMode((current) => current && {...current, status: {...current.status, asleep: !asleep}});
    try {
      const observed = await setButlerAsleep(api, asleep ? "awake" : "asleep", mode);
      setMode(observed);
      if (observed.status.asleep === asleep) setFailed("Core did not confirm the change.");
    } catch (caught) {
      void logCaughtDiagnostic("interface.butler_night_mode.header_toggle_failed", "Butler night mode could not be switched from the header.", caught, "butler");
      setFailed(caught instanceof Error ? caught.message : "Could not switch night mode.");
      void load();
    } finally {
      setBusy(false);
    }
  };

  return <button type="button" className={className} data-asleep={asleep} aria-pressed={asleep} aria-busy={busy} disabled={busy}
    aria-label={asleep ? `Asleep until ${until}. Wake up` : "Go to sleep"} title={title} onClick={() => void toggle()}>
    <Moon size={15} aria-hidden="true" />
    {!compact && <span>{label}</span>}
  </button>;
}
