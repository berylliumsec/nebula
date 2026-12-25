import type { ProviderHealth } from "./types";

function discoveredModels(provider: ProviderHealth): string[] {
  return provider.availableModels?.length ? provider.availableModels : provider.models;
}

function discoveryMessage(models: string[]): string {
  return models.length
    ? `${models.length} model${models.length === 1 ? "" : "s"} available from the last health check.`
    : "The last health check reported no model in this profile's allowed models.";
}

/**
 * Fold a provider profile record into the cached provider without discarding what
 * a health check discovered.
 *
 * A profile read only carries durable configuration: its model list is the allowed
 * models and its state is always "unchecked". Replacing a checked provider with one
 * empties the operator's model picker, so keep the discovered catalog and re-derive
 * the selectable models from the profile's allowed models. The health verdict itself
 * only survives when the last check succeeded on a profile that stayed enabled; a
 * failed or disabled one leaves the record's own state to say that it is unknown.
 */
export function providerWithDiscoveredModels(
  previous: ProviderHealth | undefined,
  next: ProviderHealth,
): ProviderHealth {
  // Discovery belongs to the endpoint it ran against.
  const sameOpenRouterPolicy = previous?.providerType !== "openrouter" || (
    previous.options.openrouter_zdr === next.options.openrouter_zdr
    && JSON.stringify(previous.options.openrouter_providers ?? []) === JSON.stringify(next.options.openrouter_providers ?? [])
  );
  const checked = previous?.lastCheckedAt
    && previous.id === next.id
    && previous.endpoint === next.endpoint
    && previous.providerType === next.providerType
    && sameOpenRouterPolicy
    ? previous
    : undefined;
  const available = checked ? discoveredModels(checked) : [];
  if (!checked || !available.length) return next;
  const models = next.modelAllowlist.length
    ? available.filter((model) => next.modelAllowlist.includes(model))
    : available;
  const healthy = checked.state === "healthy" && checked.enabled && next.enabled;
  const unchanged = models.length === checked.models.length
    && models.every((model, index) => model === checked.models[index]);
  return {
    ...next,
    models,
    availableModels: available,
    modelDescriptors: checked.modelDescriptors,
    modelCount: models.length,
    latencyMs: checked.latencyMs,
    lastCheckedAt: checked.lastCheckedAt,
    state: healthy ? checked.state : next.state,
    message: next.enabled
      ? healthy && unchanged ? checked.message : discoveryMessage(models)
      : next.message,
  };
}

/**
 * Whether two reads of a provider carry the same operator settings, ignoring what
 * Core itself records on the profile (model catalog, route limits, verifications).
 * An edit may move to a newer revision only when this holds.
 */
export function sameProviderSettings(left: ProviderHealth, right: ProviderHealth): boolean {
  const settings = (provider: ProviderHealth) => JSON.stringify([
    provider.name, provider.endpoint, provider.credentialRef, provider.credentialEnv,
    provider.openrouterManagementSecretRef, provider.modelAllowlist, provider.defaultModel,
    provider.local, provider.permitsSensitiveData, provider.autoShareToolResults,
    provider.retention, provider.residency, provider.options,
  ]);
  return settings(left) === settings(right);
}

/** Fold a provider list read into the cached providers, keeping discovered models. */
export function providersWithDiscoveredModels(
  previous: readonly ProviderHealth[],
  next: readonly ProviderHealth[],
): ProviderHealth[] {
  return next.map((provider) => providerWithDiscoveredModels(
    previous.find((item) => item.id === provider.id),
    provider,
  ));
}

/**
 * The models an operator can pick for a provider before a health check runs.
 *
 * A provider list read fills `models` from the allowed models only, so a profile
 * with no allowlist (any model allowed) looks empty until it is checked. Fall back
 * to the models its own record names: the saved default, its model descriptors
 * and the models that passed the capability check.
 */
export function providerPickableModels(
  provider: Pick<ProviderHealth, "models" | "modelAllowlist" | "defaultModel" | "metadata" | "capabilityVerifications">,
): string[] {
  if (provider.models.length || provider.modelAllowlist.length) return provider.models;
  const descriptors = Array.isArray(provider.metadata?.model_descriptors) ? provider.metadata.model_descriptors : [];
  const named = [
    provider.defaultModel,
    ...descriptors.map((item) => (item && typeof item === "object" ? (item as { id?: unknown }).id : undefined)),
    ...Object.values(provider.capabilityVerifications ?? {})
      .filter((item) => item.status === "verified")
      .map((item) => item.model),
  ];
  return [...new Set(named.filter((model): model is string => typeof model === "string" && model.trim().length > 0).map((model) => model.trim()))];
}
