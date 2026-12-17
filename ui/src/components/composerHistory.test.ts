import { describe, expect, it } from "vitest";
import { stepComposerHistory } from "./composerHistory";

const entries = ["first", "second\nline two", "third"];
const at = (draft: string, index: number, key: string, caret = draft.length) =>
  stepComposerHistory({ key, entries, index, draft, selectionStart: caret, selectionEnd: caret });

describe("stepComposerHistory", () => {
  it("walks back through earlier messages and forward to an empty composer", () => {
    expect(at("", -1, "ArrowUp")).toEqual({ index: 2, draft: "third" });
    expect(at("third", 2, "ArrowUp")).toEqual({ index: 1, draft: "second\nline two" });
    expect(at("second\nline two", 1, "ArrowUp", 0)).toEqual({ index: 0, draft: "first" });
    expect(at("first", 0, "ArrowUp")).toEqual({ index: 0, draft: "first" });
    expect(at("first", 0, "ArrowDown")).toEqual({ index: 1, draft: "second\nline two" });
    expect(at("second\nline two", 1, "ArrowDown")).toEqual({ index: 2, draft: "third" });
    expect(at("third", 2, "ArrowDown")).toEqual({ index: -1, draft: "" });
  });

  it("leaves the caret keys alone inside a multi-line message and in a typed draft", () => {
    expect(at("second\nline two", 1, "ArrowUp")).toBeUndefined();
    expect(at("second\nline two", 1, "ArrowDown", 0)).toBeUndefined();
    expect(at("my own words", -1, "ArrowUp")).toBeUndefined();
    expect(at("third edited", 2, "ArrowUp")).toBeUndefined();
    expect(at("", -1, "ArrowDown")).toBeUndefined();
  });
});
