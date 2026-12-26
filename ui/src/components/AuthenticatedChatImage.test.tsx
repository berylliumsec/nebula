import { render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { startingProject } from "../test/projectRuntimeStarting";
import { AuthenticatedChatImage } from "./AuthenticatedChatImage";

it("shows a saved image once its starting project answers, instead of calling it unavailable", async () => {
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:shot", revokeObjectURL: () => undefined }));
  const { projectRuntime, unavailable } = startingProject();
  const fetchChatImagePreview = vi.fn()
    .mockImplementationOnce(async () => { throw unavailable("chat/images/img-1/preview"); })
    .mockResolvedValueOnce(new Blob(["x"], { type: "image/png" }));
  render(<AuthenticatedChatImage api={{ projectRuntime, fetchChatImagePreview } as unknown as ApiClient} block={{ type: "image", artifactId: "img-1", mediaType: "image/png", alt: "shot.png" }} />);

  await waitFor(() => expect(fetchChatImagePreview).toHaveBeenCalledTimes(1));
  expect(screen.queryByText(/Image preview unavailable/)).toBeNull();
  expect(await screen.findByAltText("shot.png", undefined, { timeout: 3_000 })).toBeVisible();
});
