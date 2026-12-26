import { afterEach, expect, it, vi } from "vitest";
import { shortcutHint, shortcutLabel } from "./shortcutLabel";

afterEach(() => { vi.unstubAllGlobals(); });

it("names a stored shortcut by this computer's keys, and gives no hint on a touch screen", () => {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: false, media: query }));
  vi.stubGlobal("navigator", { platform: "Linux x86_64" });
  expect(["Mod+P", "Mod+Shift+F", "Alt+Shift+F", "F5"].map(shortcutHint)).toEqual(["Ctrl+P", "Ctrl+Shift+F", "Alt+Shift+F", "F5"]);
  vi.stubGlobal("navigator", { platform: "MacIntel" });
  expect(["Mod+P", "Mod+Shift+F", "Alt+Shift+F", "F5"].map(shortcutHint)).toEqual(["⌘P", "⇧⌘F", "⌥⇧F", "F5"]);
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(pointer: coarse)", media: query }));
  expect(shortcutHint("Mod+P")).toBeUndefined();
  expect(shortcutLabel("Mod+P")).toBe("⌘P");
});
