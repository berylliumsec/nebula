import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { FormEvent } from "react";
import type { ApiClient } from "../api/client";
import { DialogProvider } from "./DialogSystem";
import { HostFolderPicker } from "./HostFolderPicker";

describe("HostFolderPicker", () => {
  it("creates a child folder, enters it, and returns the selected host path", async () => {
    const api = {
      listHostWorkspaceFolders: vi.fn(async () => ({
        path: "/srv/projects",
        parent: "/srv",
        directories: [],
        truncated: false,
      })),
      createHostWorkspaceFolder: vi.fn(async () => ({
        path: "/srv/projects/acme-review",
        parent: "/srv/projects",
        directories: [],
        truncated: false,
      })),
    } as unknown as ApiClient;
    const onSelect = vi.fn();
    const onParentSubmit = vi.fn((event: FormEvent) => event.preventDefault());
    const user = userEvent.setup();

    render(<DialogProvider><form onSubmit={onParentSubmit}><HostFolderPicker api={api} onSelect={onSelect} /></form></DialogProvider>);
    const browse = screen.getByRole("button", { name: "Browse folders" });
    await user.click(browse);
    const dialog = await screen.findByRole("dialog", { name: "Choose project folder" });
    await user.click(screen.getByRole("button", { name: "New folder" }));
    await user.type(screen.getByRole("textbox", { name: "New folder name" }), "acme-review");
    await user.click(screen.getByRole("button", { name: "Create folder" }));

    await waitFor(() => expect(api.createHostWorkspaceFolder).toHaveBeenCalledWith("/srv/projects", "acme-review"));
    expect(onParentSubmit).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent("/srv/projects/acme-review");
    await waitFor(() => expect(screen.getByRole("button", { name: "Select folder" })).toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Select folder" }));
    expect(onSelect).toHaveBeenCalledWith("/srv/projects/acme-review");
    expect(screen.queryByRole("dialog", { name: "Choose project folder" })).not.toBeInTheDocument();
    expect(browse).toHaveFocus();
  });

  it("keeps the folder form usable when creation fails and permits a corrected retry", async () => {
    const createHostWorkspaceFolder = vi.fn()
      .mockRejectedValueOnce(new Error("folder already exists"))
      .mockResolvedValueOnce({ path: "/srv/projects/acme-review-2", parent: "/srv/projects", directories: [], truncated: false });
    const api = {
      listHostWorkspaceFolders: vi.fn(async () => ({ path: "/srv/projects", parent: "/srv", directories: [], truncated: false })),
      createHostWorkspaceFolder,
    } as unknown as ApiClient;
    const user = userEvent.setup();

    render(<DialogProvider><HostFolderPicker api={api} onSelect={vi.fn()} /></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    await user.click(await screen.findByRole("button", { name: "New folder" }));
    const name = screen.getByRole("textbox", { name: "New folder name" });
    await user.type(name, "acme-review");
    await user.click(screen.getByRole("button", { name: "Create folder" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("folder already exists");
    expect(name).toHaveValue("acme-review");
    await waitFor(() => expect(name).toHaveFocus());
    await user.clear(name);
    await user.type(name, "acme-review-2");
    await user.click(screen.getByRole("button", { name: "Create folder" }));
    await waitFor(() => expect(createHostWorkspaceFolder).toHaveBeenLastCalledWith("/srv/projects", "acme-review-2"));
    expect(screen.getByRole("dialog", { name: "Choose project folder" })).toHaveTextContent("/srv/projects/acme-review-2");
  });

  it("loads every page without duplicates and keeps a failed continuation retryable", async () => {
    const firstPage = Array.from({ length: 40 }, (_, index) => ({
      name: `project-${index.toString().padStart(3, "0")}`,
      path: `/projects/project-${index.toString().padStart(3, "0")}`,
    }));
    const listHostWorkspaceFolders = vi.fn()
      .mockResolvedValueOnce({ path: "/projects", parent: "/", directories: firstPage, truncated: true, nextOffset: firstPage.length })
      .mockRejectedValueOnce(new Error("folder page could not be listed"))
      .mockResolvedValueOnce({
        path: "/projects",
        parent: "/",
        directories: [firstPage[39], { name: "project-040", path: "/projects/project-040" }],
        truncated: false,
      });
    const api = { listHostWorkspaceFolders } as unknown as ApiClient;
    const user = userEvent.setup();
    render(<HostFolderPicker api={api} value="/projects" onSelect={vi.fn()} />);

    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    const dialog = await screen.findByRole("dialog", { name: "Choose project folder" });
    const loadMore = within(dialog).getByRole("button", { name: "Load more folders" });
    expect(within(dialog).getByText("40 folders shown.")).toBeVisible();

    await user.click(loadMore);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("folder page could not be listed");
    expect(within(dialog).getByRole("button", { name: "Try loading more again" })).toHaveFocus();

    await user.click(within(dialog).getByRole("button", { name: "Try loading more again" }));
    expect(await within(dialog).findByRole("button", { name: "project-040" })).toBeVisible();
    expect(within(dialog).getAllByRole("button", { name: "project-039" })).toHaveLength(1);
    expect(within(dialog).queryByRole("button", { name: "Load more folders" })).not.toBeInTheDocument();
    expect(listHostWorkspaceFolders).toHaveBeenNthCalledWith(1, "/projects");
    expect(listHostWorkspaceFolders).toHaveBeenNthCalledWith(2, "/projects", 40);
    expect(listHostWorkspaceFolders).toHaveBeenNthCalledWith(3, "/projects", 40);
  }, 10_000);

  it("filters folder names across the host directory and clears the filter", async () => {
    const listHostWorkspaceFolders = vi.fn(async (_path?: string, _offset?: number, filter?: string) => ({
      path: "/projects",
      parent: "/",
      directories: filter === "TARGET"
        ? [{ name: "Target-Research", path: "/projects/Target-Research" }]
        : [{ name: "alpha", path: "/projects/alpha" }, { name: "Target-Research", path: "/projects/Target-Research" }],
      truncated: false,
    }));
    const api = { listHostWorkspaceFolders } as unknown as ApiClient;
    const user = userEvent.setup();
    render(<HostFolderPicker api={api} value="/projects" onSelect={vi.fn()} />);

    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    const filter = await screen.findByRole("searchbox", { name: "Filter folders" });
    await user.type(filter, "TARGET");
    await waitFor(() => expect(listHostWorkspaceFolders).toHaveBeenLastCalledWith("/projects", 0, "TARGET"));
    expect(screen.getByRole("button", { name: "Target-Research" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "alpha" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear folder filter" }));
    await waitFor(() => expect(listHostWorkspaceFolders).toHaveBeenLastCalledWith("/projects"));
    expect(filter).toHaveValue("");
    expect(await screen.findByRole("button", { name: "alpha" })).toBeVisible();
  });

  const folders = (names: string[], more = false) => ({
    path: "/srv", parent: "/", directories: names.map((name) => ({ name, path: `/srv/${name}` })),
    truncated: more, nextOffset: more ? names.length : undefined,
  });

  it("keeps typing in the filter while an earlier filter is still being read", async () => {
    let finish!: () => void;
    const list = vi.fn((_path?: string, _offset?: number, filter?: string) => filter === "ne"
      ? new Promise((resolve) => { finish = () => resolve(folders(["nebula", "network"])); })
      : Promise.resolve(folders(["nebula"])));
    const user = userEvent.setup();
    render(<DialogProvider><HostFolderPicker api={{ listHostWorkspaceFolders: list } as unknown as ApiClient} onSelect={vi.fn()} /></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    await screen.findByRole("button", { name: "nebula" });
    const filter = screen.getByRole("searchbox", { name: "Filter folders" });
    await user.type(filter, "ne");
    await waitFor(() => expect(list).toHaveBeenLastCalledWith("/srv", 0, "ne"));
    await user.keyboard("bula");
    expect(filter).toHaveValue("nebula");
    expect(filter).toHaveFocus();
    await waitFor(() => expect(list).toHaveBeenLastCalledWith("/srv", 0, "nebula"));
    await act(async () => finish());
    expect(screen.queryByRole("button", { name: "network" })).not.toBeInTheDocument();
  });

  it("does not add an older page to the results of a newer filter", async () => {
    let finish!: () => void;
    const list = vi.fn((_path?: string, offset?: number, filter?: string) => offset
      ? new Promise((resolve) => { finish = () => resolve(folders(["unrelated"])); })
      : Promise.resolve(filter ? folders(["match"]) : folders(["first"], true)));
    const user = userEvent.setup();
    render(<DialogProvider><HostFolderPicker api={{ listHostWorkspaceFolders: list } as unknown as ApiClient} onSelect={vi.fn()} /></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    await user.click(await screen.findByRole("button", { name: "Load more folders" }));
    await user.type(screen.getByRole("searchbox", { name: "Filter folders" }), "m");
    await screen.findByRole("button", { name: "match" });
    await act(async () => finish());
    expect(screen.queryByRole("button", { name: "unrelated" })).not.toBeInTheDocument();
  });

  it("can be opened again after closing it during a read", async () => {
    const list = vi.fn(() => new Promise(() => {}));
    const user = userEvent.setup();
    render(<DialogProvider><HostFolderPicker api={{ listHostWorkspaceFolders: list } as unknown as ApiClient} onSelect={vi.fn()} /></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    await user.click(screen.getByRole("button", { name: "Close folder browser" }));
    expect(screen.getByRole("button", { name: "Browse folders" })).toBeEnabled();
  });

  it("leaves focus in the filter when its read fails, and on the retry button when nobody is typing", async () => {
    const list = vi.fn((path?: string, _offset?: number, filter?: string) => filter || path === "/srv/nebula"
      ? Promise.reject(new Error("Folder is busy")) : Promise.resolve(folders(["nebula"])));
    const user = userEvent.setup();
    render(<DialogProvider><HostFolderPicker api={{ listHostWorkspaceFolders: list } as unknown as ApiClient} onSelect={vi.fn()} /></DialogProvider>);
    await user.click(screen.getByRole("button", { name: "Browse folders" }));
    await screen.findByRole("button", { name: "nebula" });
    const filter = screen.getByRole("searchbox", { name: "Filter folders" });
    await user.type(filter, "ne");
    await screen.findByText(/Folder is busy/);
    await act(async () => { await new Promise((resolve) => requestAnimationFrame(resolve)); });
    await user.keyboard("b");
    expect(filter).toHaveValue("neb");
    expect(filter).toHaveFocus();

    await user.clear(filter);
    await user.click(await screen.findByRole("button", { name: "nebula" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Try again" })).toHaveFocus());
  });
});
