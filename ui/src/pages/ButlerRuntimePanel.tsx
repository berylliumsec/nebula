import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Info, RefreshCw, X } from "lucide-react";
import type { ButlerBoardItem } from "../api/butlerBoard";
import { REASONING_EFFORTS, type ProviderHealth, type ReasoningEffort } from "../api/types";
import { providerDefaultModel } from "../api/runtimeDefaults";
import { subagentHarnesses, subagentProviderModels, subagentProviders } from "../components/chat-subagents/HarnessSubagentSettings";
import {
  effortOptions,
  enabledHarnesses,
  enabledProviders,
  planBulkRuntime,
  runtimeCatalogNotice,
  runtimeLabel,
  subagentLabel,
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
  const chosen = Boolean(target.backend || target.effort || target.subagents || target.subagentEffort !== undefined);
  const skipped = chosen ? plans.filter((plan) => plan.skip) : [];
  const nowCount = switching.filter((plan) => plan.when === "now").length;
  const laterCount = switching.length - nowCount;
  const crossing = switching.filter((plan) => plan.to && plan.to.backend !== plan.from.backend);
  const closing = switching.filter((plan) => plan.to && plan.from.backend === "harness" && (plan.to.backend !== "harness" || plan.to.profileId !== plan.from.profileId));

  const chooseBackend = (backend: RuntimeKind | undefined) => {
    // Subagent choices are independent of the chat's own runtime, except that a harness cannot share its model.
    const keepSubagents = (current: BulkRuntimeTarget) => ({
      subagents: backend === "harness" && current.subagents?.mode === "same" ? undefined : current.subagents,
      subagentEffort: current.subagentEffort,
    });
    if (!backend) { setTarget((current) => ({ effort: current.effort, ...keepSubagents(current) })); return; }
    const list = backend === "harness" ? enabledHarnesses(catalog) : enabledProviders(catalog);
    const first = list[0];
    const model = first ? (backend === "harness" ? first.defaultModel : (first as ProviderHealth).effectiveDefaultModel ?? first.defaultModel) ?? first.models[0] : undefined;
    setTarget((current) => ({ backend, profileId: first?.id, model: model && first?.models.includes(model) ? model : first?.models[0], ...keepSubagents(current) }));
  };
  const chooseProfile = (profileId: string) => {
    const next = profiles.find((item) => item.id === profileId);
    const model = next?.defaultModel && next.models.includes(next.defaultModel) ? next.defaultModel : next?.models[0];
    setTarget((current) => ({ ...current, profileId, model, effort: undefined }));
  };
  const chooseModel = (model: string) => setTarget((current) => ({ ...current, model, effort: undefined }));
  const childProviders = useMemo(() => subagentProviders(catalog.providers), [catalog.providers]);
  const childHarnesses = useMemo(() => subagentHarnesses(catalog.harnesses), [catalog.harnesses]);
  const subagents = target.subagents;
  const subagentValue = !subagents ? KEEP : subagents.mode === "off" || subagents.mode === "same" ? subagents.mode : `${subagents.mode}:${subagents.profileId}`;
  const subagentModels = subagents?.mode === "provider"
    ? (() => { const provider = childProviders.find((item) => item.id === subagents.profileId); return provider ? subagentProviderModels(provider) : []; })()
    : subagents?.mode === "harness" ? childHarnesses.find((item) => item.id === subagents.profileId)?.models ?? [] : [];
  const chooseSubagents = (value: string) => {
    if (value === KEEP) { setTarget((current) => ({ ...current, subagents: undefined })); return; }
    if (value === "off" || value === "same") {
      setTarget((current) => ({ ...current, subagents: { mode: value }, ...(value === "off" ? { subagentEffort: undefined } : {}) }));
      return;
    }
    const [mode, id] = value.split(":", 2) as ["provider" | "harness", string];
    const provider = mode === "provider" ? childProviders.find((item) => item.id === id) : undefined;
    const harness = mode === "harness" ? childHarnesses.find((item) => item.id === id) : undefined;
    const model = provider ? providerDefaultModel(provider) || subagentProviderModels(provider)[0] : harness?.defaultModel ?? harness?.models[0];
    // A harness subagent runs at its own harness's effort.
    setTarget((current) => ({ ...current, subagents: { mode, profileId: id, model: model ?? "" }, ...(mode === "harness" ? { subagentEffort: undefined } : {}) }));
  };
  const subagentEffortDisabled = subagents?.mode === "off" || subagents?.mode === "harness";
  const effortValues = target.effort && !efforts.includes(target.effort) ? [...efforts, target.effort] : efforts;
  const describe = (plan: BulkRuntimePlan) => {
    const runtime = plan.to || plan.effort ? `${runtimeLabel(catalog, plan.from)}  →  ${runtimeLabel(catalog, plan.to ?? plan.from, plan.effort?.value)}` : "";
    return [runtime, plan.subagents ? subagentLabel(catalog, plan.subagents) : ""].filter(Boolean).join(" · ");
  };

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
        <label className={styles.field}>
          <span className={styles.label}>Subagents</span>
          <select className={styles.select} aria-label="Subagents" value={subagentValue} onChange={(event) => chooseSubagents(event.target.value)}>
            <option value={KEEP}>Keep each</option>
            <option value="off">Off</option>
            <option value="same" disabled={target.backend === "harness"}>On · chat's own model</option>
            {childProviders.length > 0 && <optgroup label="On · provider">
              {childProviders.map((item) => <option key={item.id} value={`provider:${item.id}`}>{item.name}</option>)}
            </optgroup>}
            {childHarnesses.length > 0 && <optgroup label="On · harness">
              {childHarnesses.map((item) => <option key={item.id} value={`harness:${item.id}`}>{item.name}</option>)}
            </optgroup>}
          </select>
        </label>
        {subagents && (subagents.mode === "provider" || subagents.mode === "harness") && <label className={styles.field}>
          <span className={styles.label}>Subagent model</span>
          <select className={`${styles.select} ${styles.mono}`} aria-label="Subagent model" value={subagents.model} onChange={(event) => setTarget((current) => ({ ...current, subagents: { ...subagents, model: event.target.value } }))}>
            {!subagents.model && <option value="">Choose a model</option>}
            {subagentModels.map((model) => <option key={model} value={model}>{model}</option>)}
          </select>
        </label>}
        <label className={styles.field}>
          <span className={styles.label}>Subagent effort</span>
          <select className={styles.select} aria-label="Subagent effort" disabled={subagentEffortDisabled}
            value={target.subagentEffort === undefined ? KEEP : target.subagentEffort ?? "model"}
            onChange={(event) => {
              const value = event.target.value;
              setTarget((current) => ({ ...current, subagentEffort: value === KEEP ? undefined : value === "model" ? null : value as ReasoningEffort }));
            }}>
            <option value={KEEP}>{subagents?.mode === "harness" ? "Set by the harness" : "Keep each"}</option>
            <option value="model">Model chooses</option>
            {REASONING_EFFORTS.map((value) => <option key={value} value={value}>{effortLabel(value)}</option>)}
          </select>
        </label>
        <hr className={styles.divider} />
        <button type="button" className={styles.previewHead} aria-expanded={previewOpen} onClick={() => setPreviewOpen((open) => !open)}>
          {previewOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
          <strong>Preview</strong>
          <span className={pageStyles.muted}>{switching.length === 0
            ? "Nothing changes yet"
            : [nowCount ? `${nowCount} now` : "", laterCount ? `${laterCount} after ${laterCount === 1 ? "its" : "their"} turn` : "", skipped.length ? `${skipped.length} not switched` : ""].filter(Boolean).join(" · ")}</span>
        </button>
        {previewOpen && switching.length === 0 && <p className={styles.hint}>Pick what to change. Untouched fields keep each chat’s own value. Choosing Runs on asks for an agent and a model; Effort alone applies where each model offers it. Subagents and Subagent effort change who each chat delegates to.</p>}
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
          {crossing.length} {crossing.length === 1 ? "chat moves" : "chats move"} between a provider and a harness. Each keeps its Nebula transcript{target.backend === "harness" ? `; ${profile?.name ?? "the harness"} starts a fresh session from it` : ""}.{closing.length ? ` ${closing.length} harness ${closing.length === 1 ? "session closes" : "sessions close"}.` : ""}{target.backend === "harness" && !subagents ? " Subagents on a chat's own model turn off; pick a subagent runtime to keep them." : ""}
        </span></p>}
      </>}
      <div className={styles.footer}>
        <button type="button" className={pageStyles.secondary} onClick={onClose}>Cancel</button>
        <button type="button" className={pageStyles.primary} disabled={switching.length === 0 || (subagents?.mode === "provider" || subagents?.mode === "harness") && !subagents.model} onClick={() => onApply(plans)}>{applyLabel}</button>
      </div>
    </div>
  </>;
}
