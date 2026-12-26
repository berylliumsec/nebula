import { afterEach, expect, it, vi } from "vitest";
import { queuedDraftPlaceholder } from "./composerShortcuts";

afterEach(() => { vi.unstubAllGlobals(); });

it("names the send-now keys only where there is a keyboard to press them", () => {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: false, media: query }));
  expect(queuedDraftPlaceholder("follow-up")).toMatch(/^Queue a follow-up, or (⌘↵|Ctrl\+↵) to send it now…$/);
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(pointer: coarse)", media: query }));
  expect(queuedDraftPlaceholder("follow-up")).toBe("Queue a follow-up…");
});
