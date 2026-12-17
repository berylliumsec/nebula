import { Check, Copy, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { copySelectionText } from "./selection/selectionActions";

/** Icon button that copies one message's exact text and confirms in place. */
export function CopyMessageButton({ text, className = "icon-button subtle" }: { text: string; className?: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  const timer = useRef<number>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const copy = async () => {
    try {
      await copySelectionText(text);
      setState("copied");
    } catch {
      // diagnostic-expected: copySelectionText already tried the clipboard API and legacy copy; the icon shows the failure.
      setState("failed");
    }
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setState("idle"), 1_500);
  };
  const label = state === "copied" ? "Copied" : state === "failed" ? "Copy unavailable" : "Copy message";
  const Icon = state === "copied" ? Check : state === "failed" ? X : Copy;
  return <button type="button" className={className} aria-label="Copy message" title={label} onClick={() => void copy()}>
    <Icon size={14} aria-hidden="true" />
    <span className="sr-only" role="status">{state === "idle" ? "" : label}</span>
  </button>;
}
