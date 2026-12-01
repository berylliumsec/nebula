import type { ChatSessionSummary } from "../api/types";
import { conversationMatchesSearch } from "./chatBulkActions";
import { caseNeedsOperator, isButlerCaseChat, isProjectButlerChat } from "../butlerStage";

type ActivityState = "working" | "waiting" | "idle";

export interface ConversationSidebarRow {
  session: ChatSessionSummary;
  depth: 0 | 1 | 2;
  /** A collapsed archive belonging to this Butler conversation. */
  archivedChildren?: number;
  archiveToggle?: boolean;
  childCount: number;
  childKind: "chats" | "subagents";
  waitingChildren: number;
  workingChildren: number;
  expanded: boolean;
  searchRevealed: boolean;
}

export interface ConversationSidebarGroup {
  label: string;
  rows: ConversationSidebarRow[];
  rootCount: number;
}

/**
 * A conversation's activity marker. "Working" is shown only for a claim Core
 * has proven; a working turn Core's state auditor could not prove gets a
 * distinct, quieter marker with the time since it went unproven.
 */
export function activityMarker(
  state: ActivityState,
  unconfirmedSince?: string,
): { className: string; label: string } {
  if (state === "working" && unconfirmedSince) {
    const since = new Date(unconfirmedSince);
    const time = Number.isNaN(since.getTime()) ? "" : ` since ${since.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
    return { className: "unconfirmed", label: `Working, not confirmed${time}` };
  }
  return { className: state, label: state === "working" ? "Working" : state === "waiting" ? "Waiting for you" : "Idle" };
}

/**
 * The list's activity per chat: Core's turn state, plus a Butler case chat
 * whose case needs the operator counts as waiting for them.
 */
export function sidebarActivity(
  sessions: ChatSessionSummary[],
  activity: Record<string, ActivityState>,
): Record<string, ActivityState> {
  const waiting = sessions.filter(session => caseNeedsOperator(session) && activity[session.id] !== "working" && activity[session.id] !== "waiting");
  if (!waiting.length) return activity;
  return { ...activity, ...Object.fromEntries(waiting.map(session => [session.id, "waiting" as const])) };
}

export function groupSidebarConversations(
  sessions: ChatSessionSummary[],
  activity: Record<string, ActivityState>,
  search: string,
  expandedParents: ReadonlySet<string>,
  now = Date.now(),
  expandedArchives: ReadonlySet<string> = new Set(),
): { groups: ConversationSidebarGroup[]; matchCount: number } {
  const query = search.trim().toLocaleLowerCase();
  const matches = (session: ChatSessionSummary) => conversationMatchesSearch(session, search);
  const matchCount = sessions.filter(matches).length;
  const byId = new Map(sessions.map(session => [session.id, session]));
  const subagents = new Map<string, ChatSessionSummary[]>();
  const butlerChats = new Map<string, ChatSessionSummary[]>();
  const attached = new Set<string>();

  for (const session of sessions) {
    if (!session.isSubagent || !session.parentSessionId) continue;
    if (session.pinned && !session.archivedAt) continue;
    const parent = byId.get(session.parentSessionId);
    if (!parent || parent.isSubagent) continue;
    subagents.set(parent.id, [...(subagents.get(parent.id) ?? []), session]);
    attached.add(session.id);
  }
  // Display ownership stays separate from transcript and fork lineage. A
  // Butler-created main chat can still own its own subagent conversations.
  const butlerByProject = new Map<string, ChatSessionSummary>();
  for (const session of sessions) {
    // Butler's own subagents, its threads and its case chats also run in
    // Butler mode; none of them is the project's Butler chat.
    if (!isProjectButlerChat(session)) continue;
    const current = butlerByProject.get(session.engagementId);
    if (!current || (current.archivedAt && !session.archivedAt)
      || (Boolean(current.archivedAt) === Boolean(session.archivedAt) && Date.parse(session.updatedAt) > Date.parse(current.updatedAt))) {
      butlerByProject.set(session.engagementId, session);
    }
  }
  for (const session of sessions) {
    const caseChat = isButlerCaseChat(session);
    if (!caseChat && (!session.isButlerInitiated || session.isControlAssistant || session.isSubagent)) continue;
    if (session.pinned && !session.archivedAt) continue;
    // A case chat stays under the Butler chat that opened it while that chat is listed.
    const opener = caseChat && session.parentSessionId ? byId.get(session.parentSessionId) : undefined;
    const butler = opener && isProjectButlerChat(opener) ? opener : butlerByProject.get(session.engagementId);
    if (!butler || butler.id === session.id) continue;
    butlerChats.set(butler.id, [...(butlerChats.get(butler.id) ?? []), session]);
    attached.add(session.id);
  }

  const startOfToday = new Date(now);
  startOfToday.setHours(0, 0, 0, 0);
  const weekAgo = now - 7 * 24 * 60 * 60 * 1_000;
  const descendants = (session: ChatSessionSummary): ChatSessionSummary[] => {
    const chats = (butlerChats.get(session.id) ?? []).filter(chat => !chat.archivedAt);
    return [
      ...(subagents.get(session.id) ?? []),
      ...chats,
      ...chats.flatMap(chat => subagents.get(chat.id) ?? []),
    ];
  };
  const newestUpdate = (session: ChatSessionSummary) => Math.max(
    ...[session, ...descendants(session)].map(item => Date.parse(item.updatedAt) || 0),
  );
  const isWorking = (session: ChatSessionSummary) => activity[session.id] === "working"
    || descendants(session).some(child => activity[child.id] === "working");
  const sortChildren = (children: ChatSessionSummary[]) => [...children].sort((a, b) =>
    Number(isWorking(b)) - Number(isWorking(a)) || newestUpdate(b) - newestUpdate(a));
  const groups = new Map<string, ConversationSidebarGroup>();
  const roots = sessions.filter(session => !attached.has(session.id))
    .sort((a, b) => Number(isWorking(b)) - Number(isWorking(a))
      || Number(Boolean(b.pinned && !b.archivedAt)) - Number(Boolean(a.pinned && !a.archivedAt))
      || newestUpdate(b) - newestUpdate(a));
  for (const session of roots) {
    const chats = (butlerChats.get(session.id) ?? []).filter(chat => !chat.archivedAt);
    const archivedChats = (butlerChats.get(session.id) ?? []).filter(chat => Boolean(chat.archivedAt));
    const children = sortChildren([...chats, ...(subagents.get(session.id) ?? [])]);
    const childKind = chats.length || archivedChats.length ? "chats" : "subagents";
    const allDescendants = descendants(session);
    const matchingDescendants = [...allDescendants, ...archivedChats,
      ...archivedChats.flatMap(chat => subagents.get(chat.id) ?? [])].filter(matches);
    const parentMatches = matches(session);
    if (query && !parentMatches && !matchingDescendants.length) continue;
    const waitingChildren = children.filter(child => activity[child.id] === "waiting").length;
    const workingChildren = children.filter(child => activity[child.id] === "working"
      || (subagents.get(child.id) ?? []).some(agent => ["working", "waiting"].includes(activity[agent.id]))).length;
    const childWorking = allDescendants.some(child => ["working", "waiting"].includes(activity[child.id]));
    const label = session.archivedAt ? "Archived"
      : isWorking(session) ? "Working"
        : session.pinned ? "Pinned"
        : activity[session.id] === "waiting" || (childKind === "chats" && waitingChildren) ? "Needs you"
        : activity[session.id] === "working" || childWorking ? "Working"
          : newestUpdate(session) >= startOfToday.getTime() ? "Today"
            : newestUpdate(session) >= weekAgo ? "Previous 7 days" : "Older";
    const searchRevealed = Boolean(query && matchingDescendants.length);
    const expanded = expandedParents.has(session.id) || searchRevealed;
    const group = groups.get(label) ?? { label, rows: [], rootCount: 0 };
    group.rootCount += 1;
    group.rows.push({ session, depth: 0, childCount: children.length, archivedChildren: archivedChats.length,
      childKind, waitingChildren, workingChildren, expanded, searchRevealed });
    if (expanded) {
      const visibleChildren = query && !parentMatches
        ? children.filter(child => matches(child) || (subagents.get(child.id) ?? []).some(matches))
        : children;
      for (const child of visibleChildren) {
        const grandChildren = chats.length ? sortChildren(subagents.get(child.id) ?? []) : [];
        const matchingGrandChildren = grandChildren.filter(matches);
        const childExpanded = expandedParents.has(child.id) || Boolean(query && matchingGrandChildren.length);
        group.rows.push({
          session: child, depth: 1, childCount: grandChildren.length, childKind: "subagents",
          waitingChildren: grandChildren.filter(agent => activity[agent.id] === "waiting").length,
          workingChildren: grandChildren.filter(agent => activity[agent.id] === "working").length,
          expanded: childExpanded, searchRevealed: Boolean(query && matchingGrandChildren.length),
        });
        if (childExpanded) {
          for (const agent of query && !matches(child) ? matchingGrandChildren : grandChildren) {
            group.rows.push({ session: agent, depth: 2, childCount: 0, childKind: "subagents", waitingChildren: 0, workingChildren: 0, expanded: false, searchRevealed: false });
          }
        }
      }
      if (archivedChats.length) {
        const matchingArchived = archivedChats.filter(chat => matches(chat) || (subagents.get(chat.id) ?? []).some(matches));
        if (!query || matchingArchived.length) {
          const archiveOpen = expandedArchives.has(session.id) || Boolean(query);
          group.rows.push({ session, depth: 1, archiveToggle: true, archivedChildren: archivedChats.length,
            childCount: 0, childKind: "chats", waitingChildren: 0, workingChildren: 0,
            expanded: archiveOpen, searchRevealed: Boolean(query) });
          if (archiveOpen) {
            for (const child of query ? matchingArchived : archivedChats) {
              const agents = subagents.get(child.id) ?? [];
              const matchingAgents = agents.filter(matches);
              const childExpanded = expandedParents.has(child.id) || Boolean(query && matchingAgents.length);
              group.rows.push({ session: child, depth: 1, childCount: agents.length, childKind: "subagents",
                waitingChildren: 0, workingChildren: 0, expanded: childExpanded,
                searchRevealed: Boolean(query && matchingAgents.length) });
              if (childExpanded) {
                for (const agent of query && !matches(child) ? matchingAgents : agents) {
                  group.rows.push({ session: agent, depth: 2, childCount: 0, childKind: "subagents",
                    waitingChildren: 0, workingChildren: 0, expanded: false, searchRevealed: false });
                }
              }
            }
          }
        }
      }
    }
    groups.set(label, group);
  }
  return {
    groups: ["Working", "Pinned", "Needs you", "Today", "Previous 7 days", "Older", "Archived"]
      .flatMap(label => groups.has(label) ? [groups.get(label)!] : []),
    matchCount,
  };
}
