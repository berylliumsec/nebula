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

/** A Butler answer rendered as GitHub-flavoured Markdown with readable tables, code and lists. */
export const ButlerMarkdown = memo(function ButlerMarkdown({ content }: { content: string }) {
  return <div className={styles.markdown}>
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>{content}</ReactMarkdown>
  </div>;
});
