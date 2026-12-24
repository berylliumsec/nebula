import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "../api/client";
import { BlockReason } from "./BlockReason";

const RECORDED = "Waiting on operator action operator-action:7c21: host is down.";

it("shows the operator's wording first, keeps a refused draft, and restores the original", async () => {
  const editChatGoalBlockReason = vi.fn()
    .mockRejectedValueOnce(new ApiError("the goal is now blocked for another reason", 409))
    .mockResolvedValueOnce({ operatorBlockReason: { text: "Restarting it tonight", author: "operator" } })
    .mockResolvedValueOnce({ operatorBlockReason: undefined });
  const api = { editChatGoalBlockReason } as unknown as ApiClient;
  render(<BlockReason api={api} sessionId="session" recorded={RECORDED} editable />);

  fireEvent.click(screen.getByRole("button", { name: "Edit blocked reason" }));
  const field = screen.getByLabelText("Blocked reason");
  expect(field).toHaveValue(RECORDED);
  expect(screen.queryByRole("button", { name: "Use original" })).toBeNull();
  fireEvent.change(field, { target: { value: " Restarting it tonight " } });
  fireEvent.click(screen.getByRole("button", { name: "Save reason" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("another reason");
  expect(field).toHaveValue(" Restarting it tonight ");
  fireEvent.click(screen.getByRole("button", { name: "Save reason" }));
  // Shown from Core's answer, before the parent reads the goal again.
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Restarting it tonight"));
  expect(editChatGoalBlockReason).toHaveBeenLastCalledWith("session", RECORDED, "Restarting it tonight");
  expect(screen.getByText("Original reason")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Edit blocked reason" })).toHaveFocus();

  fireEvent.click(screen.getByRole("button", { name: "Edit blocked reason" }));
  fireEvent.click(screen.getByRole("button", { name: "Use original" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(RECORDED));
  expect(editChatGoalBlockReason).toHaveBeenLastCalledWith("session", RECORDED, null);
});
