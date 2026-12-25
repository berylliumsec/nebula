import { useCallback, useReducer, useRef } from "react";
import type { ChatContentBlock } from "../api/types";

export interface PendingChatImage {
  filename: string;
  previewUrl: string;
  block: ChatContentBlock;
}

interface ImageDraft {
  images: PendingChatImage[];
  /** Uploads still running for this chat; each finishes into the chat that holds it. */
  uploads: symbol[];
}

const EMPTY: PendingChatImage[] = [];

function release(images: PendingChatImage[]) {
  images.forEach((image) => URL.revokeObjectURL(image.previewUrl));
}

/**
 * Unsent image attachments, kept with the chat they were attached in.
 *
 * Keys are the composer's text-draft keys, so an image follows its chat
 * exactly as the text does. They live as long as this page: the preview is an
 * object URL that no other page load can read.
 */
export function useChatImageDrafts(activeKey: string) {
  const drafts = useRef(new Map<string, ImageDraft>());
  const [, render] = useReducer((count: number) => count + 1, 0);

  const put = useCallback((key: string, draft: ImageDraft) => {
    if (draft.images.length || draft.uploads.length) drafts.current.set(key, draft);
    else drafts.current.delete(key);
    render();
  }, []);

  const update = useCallback((key: string, change: (current: PendingChatImage[]) => PendingChatImage[]) => {
    const draft = drafts.current.get(key) ?? { images: EMPTY, uploads: [] };
    put(key, { ...draft, images: change(draft.images) });
  }, [put]);

  const beginUpload = useCallback((key: string): symbol => {
    const upload = Symbol("chat-image-upload");
    const draft = drafts.current.get(key) ?? { images: EMPTY, uploads: [] };
    put(key, { ...draft, uploads: [...draft.uploads, upload] });
    return upload;
  }, [put]);

  /** Attach what an upload produced to its chat, wherever that chat's key moved meanwhile. */
  const finishUpload = useCallback((upload: symbol, images: PendingChatImage[] = EMPTY) => {
    for (const [key, draft] of drafts.current) {
      if (!draft.uploads.includes(upload)) continue;
      put(key, { images: [...draft.images, ...images], uploads: draft.uploads.filter((item) => item !== upload) });
      return;
    }
    // The chat was deleted while its image uploaded.
    release(images);
  }, [put]);

  /** The same chat's composer took a new key: its first send named it, or its storage scope resolved. */
  const move = useCallback((from: string, to: string) => {
    const draft = drafts.current.get(from);
    if (!draft || from === to) return;
    drafts.current.delete(from);
    put(to, draft);
  }, [put]);

  const discard = useCallback((key: string) => {
    const draft = drafts.current.get(key);
    if (!draft) return;
    release(draft.images);
    drafts.current.delete(key);
    render();
  }, []);

  const active = drafts.current.get(activeKey);
  return { images: active?.images ?? EMPTY, uploading: Boolean(active?.uploads.length), update, beginUpload, finishUpload, move, discard };
}
