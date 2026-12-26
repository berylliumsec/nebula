import { useEffect, useState } from "react";

/** Browser chrome alone never takes this much height; a software keyboard does. */
const KEYBOARD_MIN_PX = 150;

export interface PhoneKeyboard { top: number; height: number }

/**
 * The part of the page left above an open software keyboard. iOS lays a fixed
 * page out behind the keyboard and pans it, which hides the header and the
 * newest messages; sizing the page to this area keeps both in view.
 */
export function usePhoneKeyboard(enabled: boolean): PhoneKeyboard | undefined {
  const [keyboard, setKeyboard] = useState<PhoneKeyboard>();
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!enabled || !viewport) { setKeyboard(undefined); return; }
    const measure = () => {
      const focused = document.activeElement;
      const typing = focused instanceof HTMLElement && focused.matches("input, textarea, [contenteditable=true]");
      // A pinch zoom also shrinks the visual viewport; only an unzoomed one is a keyboard.
      const open = typing && viewport.scale < 1.05 && window.innerHeight - viewport.height > KEYBOARD_MIN_PX;
      const next = open ? { top: Math.round(viewport.offsetTop), height: Math.round(viewport.height) } : undefined;
      setKeyboard((current) => current?.top === next?.top && current?.height === next?.height ? current : next);
    };
    measure();
    viewport.addEventListener("resize", measure);
    viewport.addEventListener("scroll", measure);
    return () => { viewport.removeEventListener("resize", measure); viewport.removeEventListener("scroll", measure); };
  }, [enabled]);
  return keyboard;
}
