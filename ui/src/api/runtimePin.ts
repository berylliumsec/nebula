/** Who pinned a goal chat to its runtime, read from the chat's routing metadata. */
export function runtimePinOf(metadata: Record<string, unknown> | undefined): "operator" | "butler" | undefined {
  const state = metadata?.goal_runtime_routing as Record<string, unknown> | undefined;
  if (!state || state.released !== true || (state.release_kind !== "operator" && state.release_kind !== "butler")) return undefined;
  if (state.released_by === "butler" || state.released_by === "operator") return state.released_by;
  return state.release_kind === "butler" ? "butler" : "operator";
}
