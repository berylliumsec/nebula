import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Info, RefreshCw, X } from "lucide-react";
import type { ButlerBoardItem } from "../api/butlerBoard";
import type { ProviderHealth } from "../api/types";
import {
  effortOptions,
  enabledHarnesses,
  enabledProviders,
  planBulkRuntime,
  runtimeCatalogNotice,
  runtimeLabel,
  type BulkRuntimePlan,
  type BulkRuntimeTarget,
  type RuntimeCatalog,
  type RuntimeKind,
  type RuntimeListState,
} from "./butlerBulkRuntime";
import pageStyles from "./ButlerModePage.module.css";
import styles from "./ButlerRuntimePanel.module.css";

const KEEP = "";

function effortLabel(value: string): string {
  return value === "xhigh" ? "Max" : value.charAt(0).toUpperCase() + value.slice(1);
}

/**
 * Change the runtime of the selected goal chats: provider or harness, the
 * profile, the model and the effort. Every field starts at "Keep each", and
 * the preview shows what each chat moves to and when.
 */
export function ButlerRuntimePanel({ catalog, catalogStatus, onRetryCatalog, items, compact, onClose, onApply }: {
  catalog: RuntimeCatalog;
  catalogStatus: { providers: RuntimeListState; harnesses: RuntimeListState };
  /** Reads the provider and harness lists again; settles when both reads end. */
  onRetryCatalog: () => Promise<void>;
  items: ButlerBoardItem[];
  compact: boolean;
  onClose: () => void;
  onApply: (plans: BulkRuntimePlan[]) => void;
}) {
  const [target, setTarget] = useState<BulkRuntimeTarget>({});
  const [previewOpen, setPreviewOpen] = useState(!compact);
  const [skippedOpen, setSkippedOpen] = useState(true);
  const firstField = useRef<HTMLButtonElement>(null);
  const notice = runtimeCatalogNotice(catalog, catalogStatus);
  const [retrying, setRetrying] = useState(false);
  const retry = () => {
    setRetrying(true);
    void onRetryCatalog().finally(() => setRetrying(false));
  };

  useEffect(() => { firstField.current?.focus(); }, []);
  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const counts = useMemo(() => ({
    harness: items.filter((item) => item.backend === "harness").length,
    provider: items.filter((item) => item.backend === "provider").length,
    profiles: new Set(items.map((item) => `${item.backend}:${item.backend === "harness" ? item.harnessProfileId : item.providerProfileId}`)).size,
    models: new Set(items.map((item) => item.model ?? "")).size,
  }), [items]);
  const profiles = useMemo(() => {
    if (!target.backend) return [];
    return target.backend === "harness"
      ? enabledHarnesses(catalog).map((item) => ({ id: item.id, name: item.name, models: item.models, defaultModel: item.defaultModel }))
      : enabledProviders(catalog).map((item) => ({ id: item.id, name: item.name, models: item.models, defaultModel: item.effectiveDefaultModel ?? item.defaultModel }));
  }, [catalog, target.backend]);
  const profile = profiles.find((item) => item.id === target.profileId);
  const efforts = effortOptions(catalog, target);
  const plans = useMemo(() => planBulkRuntime(items, target, catalog), [catalog, items, target]);
  const switching = plans.filter((plan) => !plan.skip);
  // Before anything is chosen there is nothing to skip.
  const chosen = Boolean(target.backend || target.effort);
  const skipped = chosen ? plans.filter((plan) => plan.skip) : [];
  const nowCount = switching.filter((plan) => plan.when === "now").length;
  const laterCount = switching.length - nowCount;
  const crossing = switching.filter((plan) => plan.to && plan.to.backend !== plan.from.backend);
  const closing = switching.filter((plan) => plan.to && plan.from.backend === "harness" && (plan.to.backend !== "harness" || plan.to.profileId !== plan.from.profileId));

  const chooseBackend = (backend: RuntimeKind | undefined) => {
    if (!backend) { setTarget((current) => ({ effort: current.effort })); return; }
    const list = backend === "harness" ? enabledHarnesses(catalog) : enabledProviders(catalog);
    const first = list[0];
    const model = first ? (backend === "harness" ? first.defaultModel : (first as ProviderHealth).effectiveDefaultModel ?? first.defaultModel) ?? first.models[0] : undefined;
    setTarget({ backend, profileId: first?.id, model: model && first?.models.includes(model) ? model : first?.models[0] });
  };
  const chooseProfile = (profileId: string) => {
    const next = profiles.find((item) => item.id === profileId);
    const model = next?.defaultModel && next.models.includes(next.defaultModel) ? next.defaultModel : next?.models[0];
    setTarget((current) => ({ backend: current.backend, profileId, model, effort: undefined }));
  };
  const chooseModel = (model: string) => setTarget((current) => ({ ...current, model, effort: undefined }));
  const effortValues = target.effort && !efforts.includes(target.effort) ? [...efforts, target.effort] : efforts;
  const describe = (plan: BulkRuntimePlan) => `${runtimeLabel(catalog, plan.from)}  →  ${runtimeLabel(catalog, plan.to ?? plan.from, plan.effort?.value)}`;

  const total = items.length;
  const applyLabel = switching.length === total ? `Switch ${total} ${total === 1 ? "chat" : "chats"}` : switching.length ? `Switch ${switching.length} of ${total}` : "Switch";
  const backendOptions: Array<{ value: RuntimeKind | undefined; label: string }> = [
    { value: undefined, label: "Keep each" }, { value: "provider", label: "Provider" }, { value: "harness", label: "Harness" },
  ];

  return <>
    {compact && <div className={styles.scrim} aria-hidden="true" onClick={onClose} />}
    <div className={styles.panel} data-compact={compact ? "true" : undefined} role="dialog" aria-modal={compact ? "true" : undefined} aria-label="Change runtime">
      <div className={styles.head}>
        <h2>Change runtime</h2>
        <span className={pageStyles.muted}>{total} {total === 1 ? "chat" : "chats"} · {counts.harness} harness · {counts.provider} provider</span>
        <button type="button" className={pageStyles.iconButton} aria-label="Close" title="Close" onClick={onClose}><X size={15} aria-hidden="true" /></button>
      </div>
      {notice && <div className={notice.kind === "loading" ? styles.notice : pageStyles.error} role={notice.kind === "loading" ? "status" : "alert"}>
        <span>{notice.message}</span>
        {notice.kind !== "empty" && <button type="button" className={pageStyles.iconButton} aria-label="Retry loading providers and harnesses" title="Retry" disabled={retrying} onClick={retry}>
          <RefreshCw size={14} aria-hidden="true" />
        </button>}
      </div>}
      {!notice && <>
        <div className={styles.field}>
          <span className={styles.label} id="bulk-runtime-backend">Runs on</span>
          <div className={styles.segmented} role="radiogroup" aria-labelledby="bulk-runtime-backend">
            {backendOptions.map((option, index) => <button key={option.label} ref={index === 0 ? firstField : undefined} type="button" role="radio" aria-checked={target.backend === option.value} onClick={() => chooseBackend(option.value)}>{option.label}</button>)}
          </div>
        </div>
        <label className={styles.field}>
          <span className={styles.label}>Agent</span>
          {target.backend
            ? <select className={styles.select} aria-label="Agent" value={target.profileId ?? ""} onChange={(event) => chooseProfile(event.target.value)}>
                {profiles.length === 0 && <option value="">No enabled {target.backend === "harness" ? "harness" : "provider"}</option>}
                {profiles.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            : <select className={styles.select} aria-label="Agent" value={KEEP} disabled><option value={KEEP}>Keep each{counts.profiles > 1 ? ` · ${counts.profiles} different` : ""}</option></select>}
        </label>
        <label className={styles.field}>
          <span className={styles.label}>Model</span>
          {target.backend
            ? <select className={`${styles.select} ${styles.mono}`} aria-label="Model" value={target.model ?? ""} onChange={(event) => chooseModel(event.target.value)}>
                {(profile?.models ?? []).map((model) => <option key={model} value={model}>{model}{model === profile?.defaultModel ? " · default" : ""}</option>)}
              </select>
            : <select className={styles.select} aria-label="Model" value={KEEP} disabled><option value={KEEP}>Keep each{counts.models > 1 ? ` · ${counts.models} different` : ""}</option></select>}
        </label>
        <div className={styles.field}>
          <span className={styles.label} id="bulk-runtime-effort">Effort</span>
          <div className={styles.segmented} role="radiogroup" aria-labelledby="bulk-runtime-effort">
            <button type="button" role="radio" aria-checked={!target.effort} onClick={() => setTarget((current) => ({ ...current, effort: undefined }))}>{compact ? "Keep" : "Keep each"}</button>
            {effortValues.map((value) => <button key={value} type="button" role="radio" aria-checked={target.effort === value} onClick={() => setTarget((current) => ({ ...current, effort: value }))}>{effortLabel(value)}</button>)}
          </div>
        </div>
        <hr className={styles.divider} />
        <button type="button" className={styles.previewHead} aria-expanded={previewOpen} onClick={() => setPreviewOpen((open) => !open)}>
          {previewOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          <strong>Preview</strong>
          <span className={pageStyles.muted}>{switching.length === 0
            ? "Nothing changes yet"
            : [nowCount ? `${nowCount} now` : "", laterCount ? `${laterCount} after ${laterCount === 1 ? "its" : "their"} turn` : "", skipped.length ? `${skipped.length} not switched` : ""].filter(Boolean).join(" · ")}</span>
        </button>
        {previewOpen && switching.length === 0 && <p className={styles.hint}>Pick what to change. Untouched fields keep each chat’s own value. Choosing Runs on asks for an agent and a model; Effort alone applies where each model offers it.</p>}
        {previewOpen && switching.length > 0 && <ul className={styles.rows} aria-label="Chats that switch">
          {switching.map((plan) => <li key={plan.item.sessionId} className={styles.row}>
            <span className={styles.rowTitle}>{plan.item.title}</span>
            <span className={styles.when} data-when={plan.when}>{plan.when === "now" ? "Now" : "After turn"}</span>
            <span className={styles.rowDetail}>{describe(plan)}</span>
          </li>)}
        </ul>}
        {skipped.length > 0 && <div className={styles.skipped}>
          <button type="button" className={styles.previewHead} aria-expanded={skippedOpen} onClick={() => setSkippedOpen((open) => !open)}>
            {skippedOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
            <span className={styles.skippedTitle}>Not switched · {skipped.length}</span>
          </button>
          {skippedOpen && <ul className={styles.rows} aria-label="Chats that are not switched">
            {skipped.map((plan) => <li key={plan.item.sessionId} className={styles.row}>
              <span className={styles.rowTitle}>{plan.item.title}</span>
              <span className={styles.rowDetail}>{plan.skip}</span>
            </li>)}
          </ul>}
        </div>}
        {crossing.length > 0 && <p className={styles.note}><Info size={14} aria-hidden="true" /><span>
          {crossing.length} {crossing.length === 1 ? "chat moves" : "chats move"} between a provider and a harness. Each keeps its Nebula transcript{target.backend === "harness" ? `; ${profile?.name ?? "the harness"} starts a fresh session from it` : ""}.{closing.length ? ` ${closing.length} harness ${closing.length === 1 ? "session closes" : "sessions close"}.` : ""}
        </span></p>}
      </>}
      <div className={styles.footer}>
        <button type="button" className={pageStyles.secondary} onClick={onClose}>Cancel</button>
        <button type="button" className={pageStyles.primary} disabled={switching.length === 0} onClick={() => onApply(plans)}>{applyLabel}</button>
      </div>
    </div>
  </>;
}
