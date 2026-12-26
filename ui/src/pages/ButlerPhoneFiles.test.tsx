import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../api/client";
import { ButlerPhoneFiles } from "./ButlerPhoneFiles";

const api = {
  listWorkspace: vi.fn(),
  previewWorkspaceFile: vi.fn(),
  request: vi.fn(),
  requestIfChanged: vi.fn(),
};

function files(props: Partial<Parameters<typeof ButlerPhoneFiles>[0]> = {}) {
  const handlers = { onOpenPath: vi.fn(), onOpenBrief: vi.fn(), onAskAbout: vi.fn() };
  render(<ButlerPhoneFiles api={api as unknown as ApiClient} projectId="bounty" projectPicker={<span>picker</span>} {...handlers} {...props} />);
  return handlers;
}

beforeEach(() => {
  vi.clearAllMocks();
  api.listWorkspace.mockImplementation(async (_project: string, path: string) => ({
    engagementId: "bounty", path, offset: 0, total: 2,
    entries: path === "" ? [
      { path: "build", name: "build", kind: "directory", size: 0, modifiedAt: "" },
      { path: "notes.md", name: "notes.md", kind: "file", size: 12, modifiedAt: "" },
    ] : [{ path: "build/repro.sh", name: "repro.sh", kind: "file", size: 20, modifiedAt: "" }],
  }));
  api.previewWorkspaceFile.mockResolvedValue({ engagementId: "bounty", path: "build/repro.sh", text: "#!/bin/sh\nset -eu\n", bytesReturned: 18, truncated: false, previewSha256: "x" });
  api.requestIfChanged.mockResolvedValue({ value: { files: [{ path: "notes.md", session_id: "goal-1", session_title: "Reproduce goal", changed_at: new Date().toISOString(), state: "working" }] }, etag: "1" });
  api.request.mockResolvedValue({ events: [{ session_id: "goal-1", session_title: "Reproduce goal", kind: "modified", at: new Date().toISOString() }] });
});

describe("Code & files in the iPhone app", () => {
  it("browses folders and opens a file by path", async () => {
    const { onOpenPath } = files();
    await userEvent.click(await screen.findByRole("button", { name: /build/ }));
    expect(api.listWorkspace).toHaveBeenLastCalledWith("bounty", "build", 0, expect.any(AbortSignal));
    await userEvent.click(await screen.findByRole("button", { name: /repro\.sh/ }));
    expect(onOpenPath).toHaveBeenCalledWith("build/repro.sh");
  });

  it("reads a file with line numbers, offers no editing, and asks Butler about it", async () => {
    const { onOpenPath, onAskAbout, onOpenBrief } = files({ openPath: "build/repro.sh" });
    const contents = await screen.findByRole("region", { name: "build/repro.sh contents" });
    // The final newline ends line 2; it is not a third line.
    expect(contents.querySelectorAll("li")).toHaveLength(2);
    expect(contents).toHaveTextContent("set -eu");
    expect(screen.getByText(/· 2 lines/)).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByText(/Who changed this file/)).toHaveTextContent("Reproduce goal"));
    await userEvent.click(screen.getAllByRole("button", { name: "Open brief" }).at(-1)!);
    expect(onOpenBrief).toHaveBeenCalledWith("goal-1");
    await userEvent.click(screen.getByRole("button", { name: "Ask Butler" }));
    expect(onAskAbout).toHaveBeenCalledWith("build/repro.sh");
    await userEvent.click(screen.getByRole("button", { name: "Back to folder" }));
    expect(onOpenPath).toHaveBeenCalledWith(undefined);
  });

  it("says when Core cannot list a folder", async () => {
    api.listWorkspace.mockRejectedValueOnce(new Error("Project worker is starting."));
    files();
    expect(await screen.findByRole("alert")).toHaveTextContent("Project worker is starting.");
  });

  const file = (path: string, kind = "file") => ({ path, name: path, kind, size: 0, modifiedAt: "" });
  function pagedFiles() {
    let resolve!: (value: unknown) => void;
    let reject!: (error: Error) => void;
    const more = new Promise((done, failed) => { resolve = done; reject = failed; });
    api.listWorkspace.mockImplementation((project: string, path: string, offset: number) => offset ? more
      : Promise.resolve(path ? { entries: [file("inner")] } : { entries: [file(`${project}-root`), file("sub", "directory")], nextOffset: project === "a" ? 2 : undefined }));
    return { resolve, reject };
  }

  it("does not add one project's files to another project's folder", async () => {
    const { resolve } = pagedFiles();
    const page = (projectId: string) => <ButlerPhoneFiles api={api as unknown as ApiClient} projectId={projectId} projectPicker={null} onOpenPath={vi.fn()} onOpenBrief={vi.fn()} onAskAbout={vi.fn()} />;
    const view = render(page("a"));
    await userEvent.click(await screen.findByRole("button", { name: "Show more files" }));
    view.rerender(page("b"));
    await screen.findByText("b-root");
    await act(async () => resolve({ entries: [file("a-only")] }));
    expect(screen.queryByText("a-only")).not.toBeInTheDocument();
  });

  it("does not report a failed page in the folder opened since", async () => {
    const { reject } = pagedFiles();
    files({ projectId: "a" });
    await userEvent.click(await screen.findByRole("button", { name: "Show more files" }));
    await userEvent.click(screen.getByRole("button", { name: "sub" }));
    await screen.findByText("inner");
    await act(async () => reject(new Error("Page failed")));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
