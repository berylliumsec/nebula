import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

const controls = "button, a, summary, [role=button], [role=tab]";

/** One tooltip layer also covers lazy screens, dialogs and disabled icon buttons. */
export function ActionTooltips() {
  const id = useId();
  const [active, setActive] = useState<{ anchor: HTMLElement; text: string } | null>(null);
  const tip = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let anchor: HTMLElement | null = null;
    let originalTitle: string | null = null;
    let originalDescription: string | null = null;
    let temporaryLabel = false;
    let hideTimer: ReturnType<typeof setTimeout> | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let touch = false;
    // Touch-first devices get tooltips only for keyboard focus; a tap must never
    // leave a label floating over the content it just revealed.
    let keyboard = false;
    const hoverless = () => typeof window.matchMedia === "function" && window.matchMedia("(hover: none)").matches;
    const hide = () => {
      clearTimeout(timer);
      clearTimeout(hideTimer);
      if (anchor) {
        if (originalTitle !== null && !anchor.hasAttribute("title")) anchor.setAttribute("title", originalTitle);
        if (temporaryLabel && anchor.getAttribute("aria-label") === originalTitle) anchor.removeAttribute("aria-label");
        if (originalDescription === null) anchor.removeAttribute("aria-describedby");
        else anchor.setAttribute("aria-describedby", originalDescription);
      }
      anchor = null;
      setActive(null);
    };
    const show = (target: EventTarget | null, immediate = false) => {
      clearTimeout(hideTimer);
      const next = target instanceof Element ? target.closest<HTMLElement>(controls) : null;
      if (next === anchor) return;
      hide();
      if (!next) return;
      const title = next.getAttribute("title");
      // Use accessible labels as visual hints for icon-only controls. A visible
      // action label already supplies the hint unless an explicit title adds detail.
      if (!title && (next.innerText ?? next.textContent)?.trim() && !next.querySelector(".sr-only")) return;
      const text = title || next.getAttribute("aria-label") ||
        (next.getAttribute("aria-labelledby") || "").split(/\s+/).map(label => document.getElementById(label)?.textContent || "").join(" ").trim();
      if (!text) return;
      anchor = next;
      originalTitle = next.getAttribute("title");
      originalDescription = next.getAttribute("aria-describedby");
      temporaryLabel = Boolean(originalTitle && !next.hasAttribute("aria-label") && !next.hasAttribute("aria-labelledby") && !next.innerText?.trim());
      if (temporaryLabel) next.setAttribute("aria-label", text);
      // Suppress the delayed native popup while preserving title-only accessible names.
      next.removeAttribute("title");
      const reveal = () => {
        if (!next.isConnected || anchor !== next) return;
        next.setAttribute("aria-describedby", [originalDescription, id].filter(Boolean).join(" "));
        setActive({ anchor: next, text });
      };
      if (immediate) reveal();
      else timer = setTimeout(reveal, 200);
    };
    const over = (event: PointerEvent) => {
      clearTimeout(hideTimer);
      if (event.target instanceof Node && tip.current?.contains(event.target)) return;
      touch = event.pointerType === "touch" || hoverless();
      if (!touch) show(event.target);
    };
    const out = (event: PointerEvent) => {
      if (event.relatedTarget instanceof Node && (anchor?.contains(event.relatedTarget) || tip.current?.contains(event.relatedTarget))) return;
      hideTimer = setTimeout(hide, 120);
    };
    const focus = (event: FocusEvent) => { if (hoverless() ? keyboard : !touch) show(event.target, true); };
    const key = (event: KeyboardEvent) => { touch = false; keyboard = true; if (event.key === "Escape") hide(); };
    const down = () => { keyboard = false; hide(); };
    document.addEventListener("pointerover", over, true);
    document.addEventListener("pointerout", out, true);
    document.addEventListener("pointerdown", down, true);
    document.addEventListener("focusin", focus, true);
    document.addEventListener("focusout", hide, true);
    document.addEventListener("keydown", key, true);
    document.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => {
      hide();
      document.removeEventListener("pointerover", over, true);
      document.removeEventListener("pointerout", out, true);
      document.removeEventListener("pointerdown", down, true);
      document.removeEventListener("focusin", focus, true);
      document.removeEventListener("focusout", hide, true);
      document.removeEventListener("keydown", key, true);
      document.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
    };
  }, [id]);
  useLayoutEffect(() => {
    if (!active || !tip.current) return;
    const box = active.anchor.getBoundingClientRect();
    const label = tip.current.getBoundingClientRect();
    tip.current.style.left = `${Math.max(8, Math.min(innerWidth - label.width - 8, box.left + (box.width - label.width) / 2))}px`;
    const top = box.top >= label.height + 16 ? box.top - label.height - 8 : box.bottom + 8;
    tip.current.style.top = `${Math.max(8, Math.min(innerHeight - label.height - 8, top))}px`;
  }, [active]);
  return active ? createPortal(<div ref={tip} id={id} role="tooltip" className="action-tooltip">{active.text}</div>, active.anchor.closest("dialog[open]") ?? document.body) : null;
}
