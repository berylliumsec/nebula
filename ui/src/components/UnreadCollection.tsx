import type { ResourceStatus, WorkspaceResource } from "../state/WorkspaceContext";
import { LoadingSurface } from "./SurfacePrimitives";

export type UnreadState = "loading" | "failed";

/** Why a collection's records are not known yet, or undefined once Core answered: only then can it be called empty. */
export function unreadState(status: Partial<Record<WorkspaceResource, ResourceStatus>> | undefined, resource: WorkspaceResource): UnreadState | undefined {
  const state = status?.[resource]?.state;
  return state === "loading" || state === "failed" ? state : undefined;
}

/** Stands in for an empty state while the collection itself has not been read. */
export function UnreadCollection({ name, state }: { name: string; state: UnreadState }) {
  return state === "loading" ? <LoadingSurface label={`Loading ${name}`} />
    : <p className="unread-collection" role="status">The {name} could not be loaded.</p>;
}
