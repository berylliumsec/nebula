import { ApiError } from "../api/client";
import { RequestNotSentError } from "../api/durableRequests";
import type { SelectionActionDraft } from "../components/selection";
import type { ReconciledConversationMessage } from "./chatMessageReconciliation";
import { ToolResultSharingDeclinedError } from "./chatToolResultConsent";
import type { PendingChatImage } from "./useChatImageDrafts";

/** Everything the composer gave up for one send, so it can take it back. */
export interface UnsentMessage {
  text: string;
  images: PendingChatImage[];
  contexts: SelectionActionDraft[];
  skillPath: string;
}

/**
 * A message whose send ended before Core said it had it. Only the chat's saved
 * history settles it: Core has the message, or the composer gets it back. It
 * is never sent again without the operator.
 */
export interface UnsettledSend extends UnsentMessage {
  /** Its unsaved bubble in the transcript. */
  userId: string;
  /** The message text as it was sent. */
  content: string;
  /** Saved messages known before the send; the sent one is newer than these. */
  knownIds: ReadonlySet<string>;
  afterSequence: number;
  notice: string;
  /** The composer has it back; it is still taken out if Core turns out to have it. */
  returned?: boolean;
}

/** Kept by composer draft key for as long as the page is loaded, across chats and pages. */
const sends = new Map<string, UnsettledSend[]>();

export function rememberUnsettledSend(key: string, send: UnsettledSend): UnsettledSend {
  sends.set(key, [...(sends.get(key) ?? []), send]);
  return send;
}

export function unsettledSends(key: string): readonly UnsettledSend[] {
  return sends.get(key) ?? [];
}

export function forgetUnsettledSends(key: string, settled: (send: UnsettledSend) => boolean): void {
  const left = (sends.get(key) ?? []).filter((send) => !settled(send));
  if (left.length) sends.set(key, left);
  else sends.delete(key);
}

type HistoryMessage = Pick<ReconciledConversationMessage, "id" | "role" | "content" | "durable" | "sequence">;

export function newestSequence(messages: readonly Pick<HistoryMessage, "sequence">[]): number {
  return messages.reduce((newest, message) => Math.max(newest, message.sequence ?? 0), 0);
}

/** Whether the chat's saved history holds this message. */
export function historyHasSend(send: UnsettledSend, messages: readonly HistoryMessage[]): boolean {
  return messages.some((message) => message.durable && message.role === "user"
    && !send.knownIds.has(message.id)
    && (message.sequence === undefined || message.sequence > send.afterSequence)
    && message.content.trim() === send.content.trim());
}

const OUTCOME_UNKNOWN_CODES = new Set(["runtime.request.saved_turn", "runtime.request.outcome_unknown"]);

/** Whether this failure says Core did not take the message, rather than leaving that open. */
export function sendWasRefused(error: unknown): boolean {
  if (error instanceof ToolResultSharingDeclinedError || error instanceof RequestNotSentError) return true;
  return error instanceof ApiError && error.status >= 400 && error.status < 500
    && ![408, 429].includes(error.status) && !OUTCOME_UNKNOWN_CODES.has(error.code ?? "");
}

export function unconfirmedSendMessage(error: unknown): string {
  return `Not confirmed as sent; your message is kept. ${error instanceof ApiError
    ? error.message
    : "This chat has no saved copy yet. Reload the conversation to check again before resending."}`;
}

/** Put unsent text back above anything typed since, keeping both. */
export function withUnsentText(unsent: string, current: string): string {
  if (!current.trim()) return unsent;
  if (!unsent.trim() || current.trim() === unsent.trim()) return current;
  return `${unsent.trimEnd()}\n\n${current}`;
}

/** Undo withUnsentText, unless the operator has edited the returned text. */
export function withoutUnsentText(unsent: string, current: string): string {
  if (!unsent.trim()) return current;
  if (current.trim() === unsent.trim()) return "";
  const returned = `${unsent.trimEnd()}\n\n`;
  return current.startsWith(returned) ? current.slice(returned.length) : current;
}
