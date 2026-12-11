import { useEffect } from "react";
import type { ButlerThread } from "../api/butlerBoard";
import type { PersistedChatMessage } from "../api/types";
import { startVisiblePoll } from "../api/visiblePoll";
import { ButlerMarkdown } from "../components/ButlerMarkdown";
import { butlerAnswerText } from "../components/ButlerWork";
import { parseButlerQuestion, type ButlerSiblingThread, type ParsedButlerQuestion } from "./butlerThreads";
import styles from "./ButlerModePage.module.css";

export function ButlerQuestionGoals({ goals, onOpenGoal }: {
  goals: ParsedButlerQuestion["goals"];
  onOpenGoal: (sessionId: string) => void;
}) {
  if (!goals.length) return null;
  return <span className={styles.questionGoals} role="group" aria-label="Asked about">
    {goals.map((goal) => <button key={goal.sessionId} type="button" className={styles.questionGoal}
      title="Open this chat's brief" onClick={() => onOpenGoal(goal.sessionId)}>{goal.title}</button>)}
  </span>;
}

function firstExchange(messages: readonly PersistedChatMessage[] = []) {
  const first = messages.findIndex((message) => message.role === "user");
  if (first < 0) return undefined;
  const next = messages.findIndex((message, index) => index > first && message.role === "user");
  return {
    question: parseButlerQuestion(messages[first].content),
    replies: messages.slice(first + 1, next < 0 ? undefined : next).filter((message) => message.role === "assistant"),
  };
}

export interface ButlerCombinedProject extends ButlerSiblingThread {
  messages?: readonly PersistedChatMessage[];
  state?: ButlerThread["state"];
  updatedAt?: string;
  live?: { batchQuestion?: string; text: string; error?: string; browserAction?: boolean };
  readError?: string;
}

type ReadMessages = (threadId: string, signal?: AbortSignal) => Promise<PersistedChatMessage[] | undefined>;

export function ButlerCombinedAnswer({ projects, anchorId, prompt, readMessages, onOpenThread, onOpenGoal }: {
  projects: ButlerCombinedProject[];
  anchorId: string;
  prompt: string;
  readMessages?: ReadMessages;
  onOpenThread: (threadId: string) => void;
  onOpenGoal: (sessionId: string) => void;
}) {
  return <section className={styles.combinedAnswer} aria-label="Combined answer">
    <h3>Combined answer</h3>
    {projects.map((project) => <ProjectReply key={project.threadId} project={project} anchorId={anchorId}
      prompt={prompt} readMessages={readMessages} onOpenThread={onOpenThread} onOpenGoal={onOpenGoal} />)}
  </section>;
}

function ProjectReply({ project, anchorId, prompt, readMessages, onOpenThread, onOpenGoal }: {
  project: ButlerCombinedProject;
  anchorId: string;
  prompt: string;
  readMessages?: ReadMessages;
  onOpenThread: (threadId: string) => void;
  onOpenGoal: (sessionId: string) => void;
}) {
  const { threadId, state, updatedAt, live, readError } = project;
  const exchange = firstExchange(project.messages);
  const isOriginal = threadId === anchorId || Boolean(exchange?.question.siblings.some((sibling) => sibling.threadId === anchorId));
  const question = exchange?.question ?? (live?.batchQuestion ? parseButlerQuestion(live.batchQuestion) : undefined);
  const changed = Boolean(exchange && (!isOriginal || exchange.question.prompt !== prompt));
  const streaming = Boolean(live?.batchQuestion && !live.error);

  // Read saved replies even if these threads have aged out of the thread rail.
  // While this device owns a stream, its normal transcript reader already
  // refreshes the saved messages. Checking again when Core reports a change picks up edits.
  useEffect(() => {
    if (!readMessages || streaming) return;
    const controller = new AbortController();
    startVisiblePoll({
      intervalMs: 3000,
      maxIntervalMs: 15_000,
      signal: controller.signal,
      read: async (signal) => {
        const saved = firstExchange(await readMessages(threadId, signal));
        return saved?.replies.length ? "stop" : "idle";
      },
    });
    return () => controller.abort();
  }, [threadId, state, updatedAt, streaming, readMessages]);

  const replies = changed ? [] : exchange?.replies ?? [];
  const liveText = !changed && streaming && !replies.length ? live?.text : undefined;
  return <section className={styles.combinedProject} aria-label={project.projectName}>
    <div className={styles.combinedProjectHead}>
      <h4>{project.projectName}</h4>
      <button type="button" className={styles.link} aria-label={`Open ${project.projectName} thread`}
        onClick={() => onOpenThread(threadId)}>Open thread</button>
    </div>
    {!changed && question && <ButlerQuestionGoals goals={question.goals} onOpenGoal={onOpenGoal} />}
    {replies.map((message) => <ButlerMarkdown key={message.id} content={butlerAnswerText(message)} />)}
    {liveText && <ButlerMarkdown content={liveText} />}
    {readError ? <p className={styles.error} role="alert">Could not load this reply. {readMessages &&
      <button type="button" className={styles.link} onClick={() => void readMessages(threadId)}>Retry</button>}</p>
      : changed ? <p className={styles.note}>This thread’s question changed. Open the thread to see its current reply.</p>
      : live?.batchQuestion && live.error ? <p className={styles.error} role="alert">{live.error}</p>
      : !replies.length && (state === "waiting" || live?.browserAction) ? <p className={styles.note}>Butler is waiting for your input in this thread.</p>
      : !replies.length && !liveText && <p className={styles.working} role="status">
        {state === "idle" && exchange && !streaming ? "No answer has been saved for this project." : "Waiting for Butler’s reply…"}
      </p>}
  </section>;
}
