import { render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { getFileHistory } from "../api/fileAttribution";
import { ButlerCodeSection } from "./ButlerCodeSection";

vi.mock("../diagnostics", () => ({ logCaughtDiagnostic: vi.fn() }));
vi.mock("../state/WorkspaceContext", () => ({ useWorkspace: () => ({ engagements: [], providers: [], harnesses: [] }) }));
vi.mock("../api/visiblePoll", () => ({ startVisiblePoll: vi.fn() }));
vi.mock("../components/WorkspacePanel", () => ({ WorkspacePanel: () => null }));
vi.mock("../api/fileAttribution", () => ({ fileMarks: () => undefined, getFileAttributionIfChanged: vi.fn(), getFileHistory: vi.fn() }));
vi.mock("../components/CodeEditorPanel", async () => {
  const { useEffect } = await import("react");
  return { CodeEditorPanel: ({ changeMarks, onActiveFileChange }: { changeMarks?: Record<string, { title: string }[]>; onActiveFileChange: (path: string) => void }) => {
    useEffect(() => onActiveFileChange("README.md"), [onActiveFileChange]);
    return <output>{changeMarks?.["README.md"]?.map((mark) => mark.title).join() ?? "no marks"}</output>;
  } };
});

it("does not carry one project's change marks to the same path in another", async () => {
  vi.mocked(getFileHistory).mockImplementation(async (_api, projectId) => {
    if (projectId === "b") throw new Error("503");
    return [{ kind: "changed", sessionTitle: "Chat in A", hunks: [{ start: 1, lines: 2, kind: "added" }] }] as never;
  });
  const { rerender } = render(<ButlerCodeSection api={{} as never} projectId="a" />);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Added by Chat in A"));
  rerender(<ButlerCodeSection api={{} as never} projectId="b" />);
  await waitFor(() => expect(getFileHistory).toHaveBeenCalledWith(expect.anything(), "b", "README.md", expect.anything()));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("no marks"));
});
