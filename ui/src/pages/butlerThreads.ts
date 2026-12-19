import { assistantTurnOptions } from "../components/nebulaAssistantActions";
import type { ButlerBoardItem, ButlerThread } from "../api/butlerBoard";
import type { ChatAssistantConfig, ChatCompletionRequest, HarnessProfile, ProviderHealth } from "../api/types";

/**
 * Butler mode threads reuse the project's Butler settings: the runtime, model,
 * tools and subagent choices saved for its current Butler conversation.
 */
export type ButlerThreadRuntime =
  | { ok: true; config: ChatAssistantConfig; allowCloudToolResults: boolean }
  | { ok: false; error: string };

export function butlerThreadRuntime(config: ChatAssistantConfig | undefined, providers: readonly ProviderHealth[], harnesses: readonly HarnessProfile[]): ButlerThreadRuntime {
  if (!config) return { ok: false, error: "Butler isn't set up in this project yet. Open the Butler panel once to choose its model, then retry." };
  const profile = config.backend === "provider"
    ? providers.find((item) => item.id === config.profileId)
    : harnesses.find((item) => item.id === config.profileId);
  if (!profile) return { ok: false, error: "Butler's saved model is no longer available. Choose another in Butler settings, then retry." };
  const local = config.backend === "provider" ? (profile as ProviderHealth).local : (profile as HarnessProfile).localOnly;
  if (!local && !profile.permitsSensitiveData) {
    return { ok: false, error: `${profile.name} is configured for text only. Permit project data for it in Settings to use Butler's tools.` };
  }
  // The profile's saved sensitive-data permission is the standing consent for Butler.
  return { ok: true, config, allowCloudToolResults: !local };
}

export function butlerThreadReservation(projectId: string, runtime: Extract<ButlerThreadRuntime, { ok: true }>, title: string) {
  const { config } = runtime;
  return {
    engagementId: projectId,
    backend: config.backend,
    providerId: config.backend === "provider" ? config.profileId : undefined,
    harnessProfileId: config.backend === "harness" ? config.profileId : undefined,
    model: config.model,
    mcpServerIds: config.mcpServerIds,
    harnessReasoningEffort: config.backend === "harness" ? config.harnessReasoningEffort : undefined,
    harnessServiceTier: config.backend === "harness" ? config.harnessServiceTier : undefined,
    harnessCyberAccessProgram: config.backend === "harness" ? config.harnessCyberAccessProgram : undefined,
    allowCloudToolResults: runtime.allowCloudToolResults,
    thread: true,
    title,
  };
}

export function butlerThreadRequest(
  projectId: string,
  sessionId: string,
  runtime: Extract<ButlerThreadRuntime, { ok: true }>,
  harnesses: readonly HarnessProfile[],
  content: string,
): ChatCompletionRequest & { sessionId: string } {
  const { config } = runtime;
  const turnOptions = assistantTurnOptions({ kind: config.backend, id: config.profileId, model: config.model }, harnesses);
  const harness = config.backend === "harness";
  return {
    controlAssistant: true,
    engagementId: projectId,
    sessionId,
    backend: config.backend,
    providerId: harness ? undefined : config.profileId,
    harnessProfileId: harness ? config.profileId : undefined,
    model: turnOptions.model,
    reasoningEffort: harness ? undefined : config.reasoningEffort ?? turnOptions.reasoningEffort,
    harnessReasoningEffort: harness ? config.harnessReasoningEffort ?? turnOptions.harnessReasoningEffort : undefined,
    harnessServiceTier: harness ? config.harnessServiceTier ?? turnOptions.harnessServiceTier : undefined,
    harnessMode: harness ? config.harnessMode : undefined,
    harnessCyberAccessProgram: harness ? config.harnessCyberAccessProgram : undefined,
    mcpServerIds: config.mcpServerIds,
    hookIds: config.hookIds,
    includeKnowledge: config.includeKnowledge,
    allowCloudKnowledge: config.allowCloudKnowledge,
    allowAgentMessaging: config.allowAgentMessaging,
    allowSubagents: config.allowSubagents,
    maxActiveSubagents: config.maxActiveSubagents,
    subagentProviderId: config.subagentProviderId,
    subagentHarnessId: config.subagentHarnessProfileId,
    subagentModel: config.subagentModel,
    subagentReasoningEffort: config.subagentReasoningEffort,
    messages: [{ role: "user", content }],
    toolsEnabled: config.toolsEnabled,
    allowCloudToolResults: runtime.allowCloudToolResults,
  };
}

/** A short thread title from the operator's question. */
/** Words to name a thread by: the operator's own, else their first note or excerpt. */
export function butlerTitleSeed(prompt: string, excerpts: readonly { note?: string; text: string }[]): string {
  return prompt || excerpts.find((item) => item.note?.trim())?.note?.trim() || excerpts[0]?.text || "";
}

export function butlerThreadTitle(prompt: string): string {
  const line = prompt.replace(/\s+/g, " ").trim();
  return line.length <= 80 ? line || "Butler thread" : `${line.slice(0, 79).trimEnd()}…`;
}

/**
 * What Butler receives when the operator asks about a board card: the chat it
 * can open with its tools, followed by the question.
 */
export function butlerQuestionAbout(item: (Pick<ButlerBoardItem, "sessionId" | "title"> & Partial<ButlerBoardItem>) | undefined, prompt: string): string {
  if (!item) return prompt;
  const status = item.now ? ` Current status: ${item.now}.` : "";
  return `About the chat "${item.title}" (conversation ${item.sessionId} in this project).${status}\n\n${prompt}`;
}

const oneLine = (value: string) => value.replace(/\s+/g, " ").trim();
const MULTI_HEADER = "About these chats in this project:";
const SECTIONS_LINE = "Answer with one section per chat, headed by its title.";
const SIBLINGS_PREFIX = "Asked together with Butler threads in other projects: ";

/** Another project's thread that got the same multi-project question. */
export interface ButlerSiblingThread { projectName: string; threadId: string }

/**
 * What Butler receives when the operator asks about several board cards: every
 * chat in the thread's project, an instruction to answer each in its own
 * section, and the threads that got the same question in other projects (a
 * thread acts only inside its own project). One chat with no siblings keeps the
 * single-chat form.
 */
export function butlerQuestionAboutGoals(goals: readonly Pick<ButlerBoardItem, "sessionId" | "title" | "now">[], prompt: string, siblings: readonly ButlerSiblingThread[] = []): string {
  if (!goals.length) return prompt;
  if (goals.length === 1 && !siblings.length) return butlerQuestionAbout(goals[0], prompt);
  const lines = goals.map((goal) => `- "${oneLine(goal.title)}" (conversation ${goal.sessionId}).${goal.now ? ` Current status: ${oneLine(goal.now)}.` : ""}`);
  const together = siblings.length ? `\n${SIBLINGS_PREFIX}${siblings.map((item) => `${oneLine(item.projectName)} (thread ${item.threadId})`).join(", ")}.` : "";
  return `${MULTI_HEADER}\n${lines.join("\n")}\n${SECTIONS_LINE}${together}\n\n${prompt}`;
}

/** A saved Butler question split back into the chats it was about, sibling threads, and the operator's words. */
export interface ParsedButlerQuestion { goals: { sessionId: string; title: string }[]; siblings: ButlerSiblingThread[]; prompt: string }

export function parseButlerQuestion(content: string): ParsedButlerQuestion {
  const single = /^About the chat "([^\n]*)" \(conversation (\S+) in this project\)\.[^\n]*\n\n/.exec(content);
  if (single) return { goals: [{ title: single[1], sessionId: single[2] }], siblings: [], prompt: content.slice(single[0].length) };
  if (!content.startsWith(`${MULTI_HEADER}\n`)) return { goals: [], siblings: [], prompt: content };
  const end = content.indexOf("\n\n");
  if (end < 0) return { goals: [], siblings: [], prompt: content };
  const goals: ParsedButlerQuestion["goals"] = [];
  const siblings: ButlerSiblingThread[] = [];
  for (const line of content.slice(MULTI_HEADER.length + 1, end).split("\n")) {
    const goal = /^- "(.*)" \(conversation (\S+)\)\./.exec(line);
    if (goal) { goals.push({ title: goal[1], sessionId: goal[2] }); continue; }
    if (line.startsWith(SIBLINGS_PREFIX)) {
      for (const match of line.slice(SIBLINGS_PREFIX.length).replace(/\.$/, "").matchAll(/(.+?) \(thread (\S+?)\)(?:, |$)/g)) siblings.push({ projectName: match[1], threadId: match[2] });
    }
  }
  if (!goals.length) return { goals: [], siblings: [], prompt: content };
  return { goals, siblings, prompt: content.slice(end + 2) };
}

/** The goals in the operator's question, grouped by project in the order they were added. */
export function askTrayProjects<T extends Pick<ButlerBoardItem, "project">>(items: readonly T[]): { project: T["project"]; items: T[] }[] {
  const groups: { project: T["project"]; items: T[] }[] = [];
  for (const item of items) {
    const group = groups.find((entry) => entry.project.id === item.project.id);
    if (group) group.items.push(item); else groups.push({ project: item.project, items: [item] });
  }
  return groups;
}

/** "Docs (2 goals), Research (1 goal)". */
export function askTraySummary(items: readonly Pick<ButlerBoardItem, "project">[]): string {
  return askTrayProjects(items).map((group) => `${group.project.name} (${group.items.length} ${group.items.length === 1 ? "goal" : "goals"})`).join(", ");
}

const ASK_TRAY_KEY = "nebula.butler.askAbout.v1";

/** The goals attached to the unsent question survive a reload of this tab. */
export function readAskTray(): ButlerBoardItem[] {
  try {
    const value: unknown = JSON.parse(window.sessionStorage.getItem(ASK_TRAY_KEY) ?? "[]");
    if (!Array.isArray(value)) return [];
    return value.filter((item): item is ButlerBoardItem => Boolean(item) && typeof item === "object"
      && typeof (item as ButlerBoardItem).sessionId === "string" && typeof (item as ButlerBoardItem).title === "string"
      && typeof (item as ButlerBoardItem).project?.id === "string" && typeof (item as ButlerBoardItem).project?.name === "string");
  } catch {
    // diagnostic-expected: a blocked or corrupt tab store starts with an empty question.
    return [];
  }
}

export function writeAskTray(items: readonly ButlerBoardItem[]): void {
  try {
    if (items.length) window.sessionStorage.setItem(ASK_TRAY_KEY, JSON.stringify(items));
    else window.sessionStorage.removeItem(ASK_TRAY_KEY);
  } catch {
    // diagnostic-expected: storage can be full or blocked; the tray still works for this page.
  }
}

/**
 * Where "Ask Butler about this" sends its question: into the open thread when
 * that thread works in the chat's project (a reply queues while Butler
 * answers), otherwise into a new thread there, since a thread acts only inside
 * its own project.
 */
export function askAboutTarget(openThread: Pick<ButlerThread, "project"> | undefined, item: Pick<ButlerBoardItem, "project">): "reply" | "new" {
  return openThread && openThread.project.id === item.project.id ? "reply" : "new";
}

/**
 * The project thread picker's groups: projects with chats that need the
 * operator or are working come first, labelled with their counts; the rest
 * are quiet. Archived projects are left out.
 */
export function projectPickerGroups<T extends { id: string; status?: string }>(
  projects: readonly T[],
  items: readonly Pick<ButlerBoardItem, "state" | "project">[],
): { active: { project: T; label: string }[]; quiet: T[] } {
  const counts = new Map<string, { waiting: number; working: number }>();
  for (const item of items) {
    const entry = counts.get(item.project.id) ?? { waiting: 0, working: 0 };
    if (item.state === "waiting") entry.waiting += 1;
    if (item.state === "working") entry.working += 1;
    counts.set(item.project.id, entry);
  }
  const active: { project: T; label: string }[] = [];
  const quiet: T[] = [];
  for (const project of projects) {
    if (project.status === "archived") continue;
    const entry = counts.get(project.id);
    if (entry?.waiting) active.push({ project, label: `${entry.waiting} need you` });
    else if (entry?.working) active.push({ project, label: `${entry.working} working` });
    else quiet.push(project);
  }
  return { active, quiet };
}

/** Lower-cased words of a search; every word must match. */
function searchTerms(query: string): string[] {
  return query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
}

function matchesTerms(text: string, terms: readonly string[]): boolean {
  const haystack = text.toLocaleLowerCase();
  return terms.every((term) => haystack.includes(term));
}

export interface ProjectPickerOption<T> {
  project: T;
  group: "active" | "quiet";
  /** "2 need you" or "14 working" for an active project. */
  label?: string;
}

/**
 * The project picker's rows for a search: Active before Quiet, each keeping
 * its order, matched on every word of the project's name. Only the first
 * `limit` rows render; `total` says how many matched.
 */
export function filterProjectPicker<T extends { name: string }>(
  groups: { active: readonly { project: T; label: string }[]; quiet: readonly T[] },
  query: string,
  limit = 80,
): { options: ProjectPickerOption<T>[]; total: number } {
  const terms = searchTerms(query);
  const all: ProjectPickerOption<T>[] = [
    ...groups.active.map(({ project, label }) => ({ project, group: "active" as const, label })),
    ...groups.quiet.map((project) => ({ project, group: "quiet" as const })),
  ];
  const matches = terms.length ? all.filter((option) => matchesTerms(option.project.name, terms)) : all;
  return { options: matches.slice(0, limit), total: matches.length };
}

/**
 * The board's chats that match the search box as the operator types: every
 * word must appear in the chat title, its project's name or its model. Core's
 * search then fills in chats the board had not loaded.
 */
export function filterBoardItems<T extends Pick<ButlerBoardItem, "title" | "project" | "model">>(items: readonly T[], query: string): T[] {
  const terms = searchTerms(query);
  if (!terms.length) return [...items];
  return items.filter((item) => matchesTerms(`${item.title} ${item.project.name} ${item.model ?? ""}`, terms));
}

const EXCERPT_FENCE = '"""';
const NOTE_PREFIX = "Operator's note on this excerpt: ";

/** An excerpt the operator added to a Butler message, with their note on it. */
export interface ButlerExcerpt { label: string; text: string; truncated?: boolean; note?: string }

/**
 * Selected text added to Butler, sent ahead of the operator's words. Each
 * excerpt keeps the operator's note on it right after the excerpt.
 */
export function withButlerExcerpts(prompt: string, excerpts: readonly ButlerExcerpt[]): string {
  if (!excerpts.length) return prompt;
  const blocks = excerpts.map((item) => {
    const note = item.note?.trim();
    return `Context from ${oneLine(item.label)}${item.truncated ? " (shortened)" : ""}:\n${EXCERPT_FENCE}\n${item.text}\n${EXCERPT_FENCE}${note ? `\n${NOTE_PREFIX}${oneLine(note)}` : ""}`;
  });
  // Excerpts with notes may go without typed words.
  return prompt ? `${blocks.join("\n\n")}\n\n${prompt}` : blocks.join("\n\n");
}

const EXCERPT_BLOCK = /^Context from (.+?)( \(shortened\))?:\n"""\n([\s\S]*?)\n"""(?:\nOperator's note on this excerpt: ([^\n]*))?(?:\n\n|\n?$)/;

/** A saved Butler question split back into the excerpts sent with it and the operator's words. */
export function parseButlerExcerpts(content: string): { excerpts: ButlerExcerpt[]; prompt: string } {
  const excerpts: ButlerExcerpt[] = [];
  let rest = content;
  for (let match = EXCERPT_BLOCK.exec(rest); match; match = EXCERPT_BLOCK.exec(rest)) {
    excerpts.push({ label: match[1], text: match[3], truncated: Boolean(match[2]) || undefined, note: match[4] || undefined });
    rest = rest.slice(match[0].length);
  }
  return { excerpts, prompt: excerpts.length ? rest : content };
}

/** The thread a Butler thread or side chat belongs to. */
export function butlerRootThread(thread: Pick<ButlerThread, "sessionId" | "sideOf">): string {
  return thread.sideOf ?? thread.sessionId;
}

/**
 * The threads list in rail order: each side chat follows the thread it
 * branches from, oldest first. A side chat whose thread is not listed (archived,
 * or past the list's limit) stands on its own.
 */
export function butlerRailOrder(threads: readonly ButlerThread[]): { thread: ButlerThread; side: boolean }[] {
  const listed = new Set(threads.map((item) => item.sessionId));
  const sides = new Map<string, ButlerThread[]>();
  for (const thread of threads) {
    if (!thread.sideOf || !listed.has(thread.sideOf)) continue;
    sides.set(thread.sideOf, [...(sides.get(thread.sideOf) ?? []), thread]);
  }
  return threads.flatMap((thread) => {
    if (thread.sideOf && listed.has(thread.sideOf)) return [];
    return [{ thread, side: false }, ...byCreation(sides.get(thread.sessionId) ?? []).map((item) => ({ thread: item, side: true }))];
  });
}

/** The tabs over an open thread: the thread itself, then its side chats oldest first. Empty without side chats. */
export function butlerSideChatTabs(threads: readonly ButlerThread[], openId: string | undefined): ButlerThread[] {
  const open = threads.find((item) => item.sessionId === openId);
  if (!open) return [];
  const rootId = butlerRootThread(open);
  const root = threads.find((item) => item.sessionId === rootId);
  const sides = byCreation(threads.filter((item) => item.sideOf === rootId));
  if (!sides.length) return [];
  return root ? [root, ...sides] : sides;
}

/** Side chats keep the order they were started in, whatever answered last. */
function byCreation(items: readonly ButlerThread[]): ButlerThread[] {
  return [...items].sort((left, right) => (left.createdAt ?? "").localeCompare(right.createdAt ?? ""));
}
