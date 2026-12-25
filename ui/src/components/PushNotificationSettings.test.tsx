import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import { DialogProvider } from "./DialogSystem";
import { PushNotificationSettings } from "./PushNotificationSettings";

it.each([
  ["removes the new key when Core refused it", new ApiError("revision conflict", 409), [["vault:new"]]],
  ["keeps the new key when Core's reply was lost", new TypeError("Failed to fetch"), []],
])("%s", async (_case, failure, deleted) => {
  const deleteCredential = vi.fn().mockResolvedValue(undefined);
  const api = {
    createCredential: vi.fn().mockResolvedValue({ reference: "vault:new" }),
    deleteCredential,
    request: vi.fn(async (_path: string, init?: RequestInit) => {
      if (init?.method === "PUT") throw failure;
      return { configured: false, key_id: "ABC123DEFG", team_id: "TEAM123456", revision: 1 };
    }),
  } as unknown as ApiClient;
  const user = userEvent.setup();
  render(<DialogProvider><PushNotificationSettings api={api} disabled={false} /></DialogProvider>);
  await screen.findByText(/^Needs/);
  const key = "-----BEGIN PRIVATE KEY-----\nc3ludGhldGlj\n-----END PRIVATE KEY-----";
  await user.upload(screen.getByLabelText(/APNs key/), new File([key], "AuthKey_ABC123DEFG.p8", { type: "text/plain" }));
  await screen.findByText(/ready to save/);
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(failure.message);
  expect(deleteCredential.mock.calls).toEqual(deleted);
});
