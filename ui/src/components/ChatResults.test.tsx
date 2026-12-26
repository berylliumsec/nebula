import { render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { DialogProvider } from "./DialogSystem";
import { ChatResults } from "./ChatResults";
vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));
const items = [
  {id: "a", message_id: "msg-A", kind: "tool", label: "Scan A", tool_call_id: "call-a"},
  {id: "b", message_id: "msg-B", kind: "tool", label: "Scan B", tool_call_id: "call-b"},
];
it("keeps late artifacts off another selected result", async () => {
  const user = userEvent.setup();
  let doneA: (v: unknown) => void = () => {};
  const api = {
    request: vi.fn(async () => ({items, next_offset: null})),
    listToolCallArtifacts: vi.fn((id: string) => id === "call-a" ? new Promise(r => {doneA = r;}) : Promise.resolve([{artifactId: "art-b", filename: "B.txt", kind: "stdout", searchable: true}])),
    readToolOutput: vi.fn(async (id: string) => ({lines: [{text: `text of ${id}`}]})),
  };
  const onAttach = vi.fn();
  render(<DialogProvider><ChatResults api={api as never} sessionId="s" onMessage={() => {}} onAttach={onAttach} /></DialogProvider>);
  await user.click(await screen.findByRole("button", {name: /Scan A/}));
  await user.click(screen.getByRole("button", {name: /Scan B/}));
  await screen.findByText("B.txt");
  await act(async () => doneA([{artifactId: "art-a", filename: "A.txt", kind: "stdout", searchable: true}]));
  expect(screen.getByText("B.txt")).toBeInTheDocument();
  expect(screen.queryByText("A.txt")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", {name: "Read bounded excerpt"}));
  await user.click(await screen.findByRole("button", {name: /Add selection/}));
  expect(onAttach).toHaveBeenCalledWith(expect.objectContaining({text: "text of art-b", sourceId: "msg-B"}));
});
it("keeps a late excerpt off another selected result", async () => {
  const user = userEvent.setup();
  let done: (v: unknown) => void = () => {};
  const api = {
    request: vi.fn(async () => ({items, next_offset: null})),
    listToolCallArtifacts: vi.fn(async (id: string) => [{artifactId: id, filename: id, kind: "stdout", searchable: true}]),
    readToolOutput: vi.fn(() => new Promise(r => {done = r;})),
  };
  const onAttach = vi.fn();
  render(<DialogProvider><ChatResults api={api as never} sessionId="s" onMessage={() => {}} onAttach={onAttach} /></DialogProvider>);
  await user.click(await screen.findByRole("button", {name: /Scan A/}));
  await user.click(await screen.findByRole("button", {name: "Read bounded excerpt"}));
  await user.click(screen.getByRole("button", {name: /Scan B/}));
  await act(async () => done({lines: [{text: "secret output of A"}]}));
  expect(screen.queryByText("secret output of A")).not.toBeInTheDocument();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  // The same excerpt still opens for the result it belongs to.
  await user.click(await screen.findByRole("button", {name: "Read bounded excerpt"}));
  await act(async () => done({lines: [{text: "output of B"}]}));
  await user.click(await screen.findByRole("button", {name: /Add selection/}));
  expect(onAttach).toHaveBeenCalledWith(expect.objectContaining({text: "output of B", sourceId: "msg-B"}));
});
