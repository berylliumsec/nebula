import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useChatImageDrafts, type PendingChatImage } from "./useChatImageDrafts";

const image = (filename: string): PendingChatImage => ({ filename, previewUrl: `blob:${filename}`, block: { type: "image", artifactId: filename } });
const revoke = vi.fn();
beforeEach(() => { revoke.mockClear(); vi.stubGlobal("URL", Object.assign(URL, { revokeObjectURL: revoke })); });
afterEach(() => vi.unstubAllGlobals());

it("finishes an upload into its own chat after that chat is re-keyed and another is opened", () => {
  const view = renderHook(({ key }) => useChatImageDrafts(key), { initialProps: { key: "new" } });
  let upload!: symbol;
  act(() => { upload = view.result.current.beginUpload("new"); });
  expect(view.result.current.uploading).toBe(true);
  act(() => view.result.current.move("new", "created"));
  view.rerender({ key: "other" });
  expect(view.result.current.uploading).toBe(false);
  act(() => view.result.current.finishUpload(upload, [image("a.png")]));
  expect(view.result.current.images).toEqual([]);
  view.rerender({ key: "created" });
  expect(view.result.current.images.map((item) => item.filename)).toEqual(["a.png"]);
  view.rerender({ key: "new" });
  expect(view.result.current.images).toEqual([]);
});

it("a chat with no images never clears the images of the key it moves to", () => {
  const view = renderHook(() => useChatImageDrafts("new"));
  act(() => view.result.current.update("new", () => [image("returned.png")]));
  act(() => view.result.current.move("abandoned", "new"));
  expect(view.result.current.images).toHaveLength(1);
});

it("drops an image whose chat was deleted while it uploaded", () => {
  const view = renderHook(() => useChatImageDrafts("chat"));
  let upload!: symbol;
  act(() => { upload = view.result.current.beginUpload("chat"); });
  act(() => view.result.current.discard("chat"));
  act(() => view.result.current.finishUpload(upload, [image("late.png")]));
  expect(view.result.current.images).toEqual([]);
  expect(revoke).toHaveBeenCalledWith("blob:late.png");
});
