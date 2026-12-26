import { applePlatform } from "./composerShortcuts";

/** A stored shortcut such as "Mod+Shift+P" by the names on this computer's keys. */
export function shortcutLabel(shortcut: string): string {
  if (!applePlatform()) return shortcut.replace("Mod+", "Ctrl+");
  const keys = shortcut.split("+");
  const modifiers = ([["Alt", "⌥"], ["Shift", "⇧"], ["Mod", "⌘"]] as const).filter(([name]) => keys.includes(name)).map(([, symbol]) => symbol);
  return `${modifiers.join("")}${keys.at(-1)}`;
}

/** The label beside a control, or nothing on a touch screen, which has no keys to press. */
export function shortcutHint(shortcut?: string): string | undefined {
  if (!shortcut || (typeof globalThis.matchMedia === "function" && globalThis.matchMedia("(pointer: coarse)").matches)) return undefined;
  return shortcutLabel(shortcut);
}
