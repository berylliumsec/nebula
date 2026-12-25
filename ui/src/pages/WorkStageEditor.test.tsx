import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { EngagementSummary } from "../api/types";
import { WorkStageEditor } from "./WorkStageEditor";

it("keeps a kind on its new stage and parent when those are renamed before saving", async () => {
  const user = userEvent.setup();
  const save = vi.fn().mockResolvedValue(undefined);
  render(<WorkStageEditor project={{ id: "p", name: "Docs", revision: 3 } as EngagementSummary} itemCounts={{}} save={save} close={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "Add stage" }));
  await user.type(screen.getByRole("textbox", { name: "Stage 1 name" }), "Scan");
  await user.click(screen.getByRole("button", { name: "Add kind" }));
  await user.type(screen.getByRole("textbox", { name: "Kind 1 name" }), "Lead");
  await user.click(screen.getByRole("button", { name: "Add kind" }));
  await user.type(screen.getByRole("textbox", { name: "Kind 2 name" }), "Test");
  await user.selectOptions(screen.getByRole("combobox", { name: "Test parent kind" }), "Under Lead");
  await user.selectOptions(screen.getAllByRole("combobox", { name: "From" })[1], "Scan");
  await user.type(screen.getByRole("textbox", { name: "Stage 1 name" }), "ning");
  await user.type(screen.getByRole("textbox", { name: "Kind 1 name" }), "s");
  expect(screen.queryByRole("alert")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Save stages" }));
  expect(save).toHaveBeenCalledWith([expect.objectContaining({ key: "scanning" })], 3,
    [expect.objectContaining({ key: "leads" }), expect.objectContaining({ key: "test", parentKind: "leads", firstStage: "scanning" })], []);
});
