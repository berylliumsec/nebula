import { memo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import styles from "./ButlerMarkdown.module.css";

// Keep wide code and tables scrollable with the keyboard inside the reply.
const components: Components = {
  pre: ({ node: _node, ...properties }) => <pre {...properties} tabIndex={0} />,
  table: ({ node: _node, children, ...properties }) => <div className={styles.tableScroll} role="region" aria-label="Butler response table" tabIndex={0}>
    <table {...properties}>{children}</table>
  </div>,
};

const sentenceSegmenter = typeof Intl.Segmenter === "function"
  ? new Intl.Segmenter(undefined, { granularity: "sentence" })
  : undefined;

function legacyParagraphs(text: string): string[] {
  if (!sentenceSegmenter || text.length < 320 || /[\r\n]/u.test(text)) return [text];
  const paragraphs: string[] = [];
  let start = 0;
  for (const { index } of sentenceSegmenter.segment(text)) {
    if (index - start < 240 || text.length - index < 100) continue;
    paragraphs.push(text.slice(start, index));
    start = index;
  }
  return [...paragraphs, text.slice(start)];
}

function objectiveHeading(level: number): Components["h1"] {
  const Heading = level === 4 ? "h4" : level === 5 ? "h5" : "h6";
  return ({ node: _node, ...properties }) => <Heading {...properties} aria-level={level} data-objective-heading={level} />;
}

const objectiveComponents: Components = {
  ...components,
  h1: objectiveHeading(4),
  h2: objectiveHeading(5),
  h3: objectiveHeading(6),
  h4: objectiveHeading(7),
  h5: objectiveHeading(8),
  h6: objectiveHeading(9),
  // Goal text is read in the Board without requesting embedded remote images.
  img: ({ alt }) => alt ?? null,
  table: ({ node: _node, children, ...properties }) => <div className={styles.tableScroll} role="region" aria-label="Goal instructions table" tabIndex={0}>
    <table {...properties}>{children}</table>
  </div>,
};

/** GitHub-flavoured Markdown for Butler replies and goal instructions. */
export const ButlerMarkdown = memo(function ButlerMarkdown({ content, objective = false }: { content: string; objective?: boolean }) {
  // Group sentences only when the renderer found one literal paragraph.
  const renderers: Components = objective ? {
    ...objectiveComponents,
    p: ({ node: _node, children, ...properties }) => children === content
      ? legacyParagraphs(content).map((paragraph, index) => <p key={index}>{paragraph}</p>)
      : <p {...properties}>{children}</p>,
  } : components;
  return <div className={styles.markdown}>
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={renderers}>{content}</ReactMarkdown>
  </div>;
});
